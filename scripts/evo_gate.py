#!/usr/bin/env python3
"""evo_gate.py - Lean Tools gene bank validator (enhancement layer, opt-in).

Single file, Python 3 standard library only. Read-only: never writes back,
never accesses the network, never reads environment variables, never collects
or uploads data. Output is deterministic: identical input bytes produce
identical output and exit code.

Usage:
    python3 evo_gate.py <gene-bank.csv>           text report
    python3 evo_gate.py <gene-bank.csv> --json    JSON report
    python3 evo_gate.py --self-test               in-memory fixture check

Exit codes:
    0  parse and validation passed (KEEP_DRAFT is a valid verdict)
    1  format or consistency error
    2  usage error or file not readable

Gene line format (8 fields, 7 pipes):
    ID|type|scenario|strategy|signal|replay/success|confidence|level
"""

import argparse
import json
import re
import sys
from pathlib import Path

# Promotion gate constants (module level, no config file, no CLI override).
MIN_REPLAY = 5
MIN_SUCCESS_RATE = 0.80
MIN_SCENARIO_CATEGORIES = 2

# Field 2 type tokens. ASCII '-' and U+2212 are both normalized to U+2212.
TYPE_POS = "+"
TYPE_NEG = "\u2212"
TYPE_TOKENS = ("+", "-", "\u2212")

# Valid levels.
LEVELS = ("draft", "Core", "Negative")

# Optional header line (first non-comment line may equal this).
HEADER = ["ID", "\u7c7b\u578b", "\u89e6\u53d1\u573a\u666f", "\u7b56\u7565/\u5de5\u5177",
          "\u9a8c\u8bc1\u4fe1\u53f7", "\u56de\u653e/\u6210\u529f", "\u7f6e\u4fe1\u5ea6", "\u5c42\u7ea7"]

RE_ID = re.compile(r"^G[0-9]{3,}$")
RE_COUNT = re.compile(r"^(\d+)/(\d+)$")
RE_CONF = re.compile(r"^(\d+)%(\?)?$")

# Error messages use ASCII quotes only; non-ASCII words are plain text.
MSG = {
    "E-FIELD-COUNT": "field count is not 8 (expected exactly 7 pipes)",
    "E-ESCAPE": "invalid backslash escape, only \\| and \\\\ are allowed",
    "E-ID": "ID must match ^G[0-9]{3,}$",
    "E-DUP-ID": "duplicate ID",
    "E-TYPE": "type must be +, - or U+2212",
    "E-COUNT": "field 6 must be <replay>/<success> with success <= replay",
    "E-CONFIDENCE": "field 7 must be <n>% or <n>%? within 1 point of success/replay",
    "E-LEVEL": "level must be draft, Core or Negative",
    "E-LEVEL-TYPE": "level and type are inconsistent",
    "E-FORGED-PROMOTION": "declared Core but gate not passed, or estimated line declared Core; fix: add category prefix to field 3, or set level to draft (and remove '?' estimate)",
}


class ReportError(Exception):
    """Usage or file level error (exit code 2)."""


def make_issue(lineno, code, message):
    return {"line": lineno, "code": code, "message": message}


def split_fields(line, lineno):
    """Split on unescaped pipes. \\| is a literal pipe, \\\\ is a literal backslash.

    Any other backslash sequence is an E-ESCAPE. Return list of 8 stripped
    fields, or raise a list of issues via GeneLineError.
    """
    fields = []
    buf = []
    pipes = 0
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":
            if i + 1 >= n:
                raise GeneLineError([make_issue(lineno, "E-ESCAPE",
                                                MSG["E-ESCAPE"] + " (trailing backslash)")])
            nxt = line[i + 1]
            if nxt in ("|", "\\"):
                buf.append(nxt)
                i += 2
                continue
            raise GeneLineError([make_issue(lineno, "E-ESCAPE",
                                            MSG["E-ESCAPE"] + " (\\" + nxt + ")")])
        if ch == "|":
            fields.append("".join(buf))
            buf = []
            pipes += 1
            i += 1
            continue
        buf.append(ch)
        i += 1
    fields.append("".join(buf))
    if pipes != 7:
        raise GeneLineError([make_issue(lineno, "E-FIELD-COUNT",
                                        MSG["E-FIELD-COUNT"] + " (found " + str(pipes) + ")")])
    return [f.strip() for f in fields]


class GeneLineError(Exception):
    """Carries a list of issues found while parsing one line."""

    def __init__(self, issues):
        self.issues = issues
        super().__init__("; ".join(x["code"] for x in issues))


def parse_categories(scenario):
    """Return (categories, has_prefix). Category prefix is <c1>,<c2>:<scenario>.

    Categories are comma separated and non-empty. No valid prefix means an
    empty category set and has_prefix=False.
    """
    if ":" not in scenario:
        return [], False
    prefix = scenario.split(":", 1)[0]
    parts = [c.strip() for c in prefix.split(",")]
    if not parts or any(not c for c in parts):
        return [], False
    # Preserve order, remove duplicates.
    seen = set()
    out = []
    for c in parts:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out, True


def blank_record(lineno):
    return {
        "line": lineno,
        "id": "",
        "type": "",
        "scenario": "",
        "strategy": "",
        "signal": "",
        "replay": 0,
        "success": 0,
        "confidence": 0,
        "estimated": False,
        "level": "",
        "categories": [],
        "c1": None,
        "c2": None,
        "c3": None,
        "gate": False,
        "verdict": "ERROR",
        "reasons": [],
        "errors": [],
        "warnings": [],
    }


def validate_record(line, lineno):
    """Validate one gene line. Always return a record dict (never raises)."""
    rec = blank_record(lineno)
    try:
        f = split_fields(line, lineno)
    except GeneLineError as exc:
        rec["errors"].extend(exc.issues)
        return rec

    fid, ftype, fscen, fstrat, fsig, fcount, fconf, flevel = f
    rec["scenario"] = fscen
    rec["strategy"] = fstrat
    rec["signal"] = fsig

    # Field 1: ID.
    if not RE_ID.match(fid):
        rec["errors"].append(make_issue(lineno, "E-ID", MSG["E-ID"] + " (got " + fid + ")"))
    rec["id"] = fid

    # Field 2: type.
    if ftype in TYPE_TOKENS:
        rec["type"] = TYPE_POS if ftype == TYPE_POS else TYPE_NEG
    else:
        rec["errors"].append(make_issue(lineno, "E-TYPE", MSG["E-TYPE"] + " (got " + ftype + ")"))
        rec["type"] = ftype

    # Field 3: category prefix.
    cats, has_prefix = parse_categories(fscen)
    rec["categories"] = cats
    if not has_prefix:
        rec["warnings"].append(make_issue(
            lineno, "W-CATEGORY-UNVERIFIED",
            "no category prefix; condition 3 is UNVERIFIED and this line never promotes"))

    # Fields 4 and 5: non-empty text.
    if not fstrat:
        rec["errors"].append(make_issue(lineno, "E-FIELD-COUNT",
                                        "field 4 (strategy) is empty"))
    if not fsig:
        rec["errors"].append(make_issue(lineno, "E-FIELD-COUNT",
                                        "field 5 (signal) is empty"))

    # Field 6: count. Track its error so field 7 skips the consistency
    # comparison when the replay/success base is unusable (avoid cascade noise).
    count_error = False
    m = RE_COUNT.match(fcount)
    if not m:
        count_error = True
        rec["errors"].append(make_issue(lineno, "E-COUNT", MSG["E-COUNT"] + " (got " + fcount + ")"))
    else:
        replay, success = int(m.group(1)), int(m.group(2))
        if success > replay:
            count_error = True
            rec["errors"].append(make_issue(
                lineno, "E-COUNT", MSG["E-COUNT"] + " (success > replay)"))
        else:
            rec["replay"] = replay
            rec["success"] = success

    # Field 7: confidence. Format check always runs; consistency comparison
    # only runs when field 6 parsed cleanly.
    m = RE_CONF.match(fconf)
    if not m:
        rec["errors"].append(make_issue(lineno, "E-CONFIDENCE",
                                        MSG["E-CONFIDENCE"] + " (got " + fconf + ")"))
    elif count_error:
        conf = int(m.group(1))
        rec["confidence"] = conf
        rec["estimated"] = bool(m.group(2))
    else:
        conf = int(m.group(1))
        estimated = bool(m.group(2))
        expected = round(rec["success"] / rec["replay"] * 100) if rec["replay"] > 0 else 0
        if abs(conf - expected) > 1:
            rec["errors"].append(make_issue(
                lineno, "E-CONFIDENCE",
                MSG["E-CONFIDENCE"] + " (got " + str(conf) + "%, expected " + str(expected) + "%)"))
        else:
            rec["confidence"] = conf
            rec["estimated"] = estimated

    # Field 8: level and type consistency.
    if flevel not in LEVELS:
        rec["errors"].append(make_issue(lineno, "E-LEVEL", MSG["E-LEVEL"] + " (got " + flevel + ")"))
    else:
        rec["level"] = flevel
        if rec["type"] == TYPE_NEG and flevel != "Negative":
            rec["errors"].append(make_issue(lineno, "E-LEVEL-TYPE",
                                            MSG["E-LEVEL-TYPE"] + " (negative type requires Negative)"))
        if rec["type"] == TYPE_POS and flevel == "Negative":
            rec["errors"].append(make_issue(lineno, "E-LEVEL-TYPE",
                                            MSG["E-LEVEL-TYPE"] + " (positive type cannot be Negative)"))

    # Promotion gate only for records with no errors so far.
    if not rec["errors"]:
        if rec["type"] == TYPE_POS:
            rec["c1"] = rec["replay"] >= MIN_REPLAY
            rec["c2"] = rec["replay"] > 0 and (rec["success"] / rec["replay"]) >= MIN_SUCCESS_RATE
            if not rec["categories"]:
                rec["c3"] = "UNVERIFIED"
            else:
                rec["c3"] = len(rec["categories"]) >= MIN_SCENARIO_CATEGORIES
            gate = bool(rec["c1"]) and bool(rec["c2"]) and (rec["c3"] is True)
            rec["gate"] = gate

            if rec["level"] == "Core" and not gate:
                rec["errors"].append(make_issue(lineno, "E-FORGED-PROMOTION",
                                                MSG["E-FORGED-PROMOTION"] + " (gate not passed)"))
            if rec["estimated"] and rec["level"] == "Core":
                rec["errors"].append(make_issue(lineno, "E-FORGED-PROMOTION",
                                                MSG["E-FORGED-PROMOTION"] + " (estimated line)"))

            if rec["errors"]:
                rec["verdict"] = "ERROR"
            elif gate:
                rec["verdict"] = "CONFIRMED" if rec["level"] == "Core" else "PROMOTE"
            else:
                rec["verdict"] = "KEEP_DRAFT"

            if not rec["c1"]:
                rec["reasons"].append("replay < " + str(MIN_REPLAY))
            if not rec["c2"]:
                rec["reasons"].append("success rate < 80%")
            if rec["c3"] is not True:
                if rec["c3"] == "UNVERIFIED":
                    rec["reasons"].append("categories UNVERIFIED (no prefix)")
                else:
                    rec["reasons"].append("categories < " + str(MIN_SCENARIO_CATEGORIES))
        else:
            rec["verdict"] = "NEGATIVE"
            rec["reasons"].append("negative gene: no promotion gate")
    else:
        rec["verdict"] = "ERROR"

    return rec


def build_report(text):
    """Parse full file text and build the report dict. Pure function."""
    records = []
    seen_ids = {}
    first_content = True

    for lineno, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if first_content:
            first_content = False
            if [p.strip() for p in raw.split("|")] == HEADER:
                continue
        rec = validate_record(raw, lineno)
        if rec["id"] and RE_ID.match(rec["id"]):
            if rec["id"] in seen_ids:
                rec["errors"].append(make_issue(
                    lineno, "E-DUP-ID",
                    MSG["E-DUP-ID"] + " (first seen at line " + str(seen_ids[rec["id"]]) + ")"))
                rec["verdict"] = "ERROR"
            else:
                seen_ids[rec["id"]] = lineno
        records.append(rec)

    all_errors = []
    all_warnings = []
    for rec in records:
        all_errors.extend(rec["errors"])
        all_warnings.extend(rec["warnings"])

    summary = {
        "total": len(records),
        "positive": sum(1 for r in records if r["type"] == TYPE_POS),
        "negative": sum(1 for r in records if r["type"] == TYPE_NEG),
        "promote": sum(1 for r in records if r["verdict"] == "PROMOTE"),
        "keep_draft": sum(1 for r in records if r["verdict"] == "KEEP_DRAFT"),
        "confirmed": sum(1 for r in records if r["verdict"] == "CONFIRMED"),
        "negative_ok": sum(1 for r in records if r["verdict"] == "NEGATIVE"),
        "error_records": sum(1 for r in records if r["verdict"] == "ERROR"),
        "warnings": len(all_warnings),
        "errors": len(all_errors),
    }

    return {
        "ok": not all_errors,
        "constants": {
            "MIN_REPLAY": MIN_REPLAY,
            "MIN_SUCCESS_RATE": MIN_SUCCESS_RATE,
            "MIN_SCENARIO_CATEGORIES": MIN_SCENARIO_CATEGORIES,
        },
        "summary": summary,
        "genes": records,
        "errors": all_errors,
        "warnings": all_warnings,
    }


def cond_text(value):
    """Render a gate condition: None -> N/A, UNVERIFIED -> UNVERIFIED, else bool."""
    if value is None:
        return "N/A"
    if value == "UNVERIFIED":
        return "UNVERIFIED"
    return "True" if value else "False"


def render_text(report):
    """Render the report as deterministic human readable text."""
    c = report["constants"]
    s = report["summary"]
    lines = []
    lines.append("Lean Tools evo_gate report")
    lines.append("=" * 30)
    lines.append("constants: MIN_REPLAY=" + str(c["MIN_REPLAY"])
                 + " MIN_SUCCESS_RATE=" + str(c["MIN_SUCCESS_RATE"])
                 + " MIN_SCENARIO_CATEGORIES=" + str(c["MIN_SCENARIO_CATEGORIES"]))
    lines.append("")
    lines.append("summary:")
    lines.append("  total=" + str(s["total"]) + " positive=" + str(s["positive"])
                 + " negative=" + str(s["negative"]))
    lines.append("  PROMOTE=" + str(s["promote"]) + " KEEP_DRAFT=" + str(s["keep_draft"])
                 + " CONFIRMED=" + str(s["confirmed"]) + " NEGATIVE=" + str(s["negative_ok"]))
    lines.append("  warnings=" + str(s["warnings"]) + " errors=" + str(s["errors"]))
    lines.append("")
    lines.append("genes:")
    for g in report["genes"]:
        rate = round(g["success"] / g["replay"] * 100) if g["replay"] > 0 else 0
        cats = "{" + ",".join(g["categories"]) + "}"
        conf = str(g["confidence"]) + "%" + ("?" if g["estimated"] else "")
        head = "  line " + str(g["line"]) + " [" + (g["id"] or "?") + "] type=" + (g["type"] or "?")
        head += " replay=" + str(g["replay"]) + " success=" + str(g["success"])
        head += " rate=" + str(rate) + "% confidence=" + conf
        lines.append(head)
        lines.append("    categories=" + cats + " c1=" + cond_text(g["c1"])
                     + " c2=" + cond_text(g["c2"]) + " c3=" + cond_text(g["c3"])
                     + " gate=" + str(g["gate"]))
        lines.append("    verdict=" + g["verdict"])
        if g["reasons"]:
            lines.append("    reasons: " + "; ".join(g["reasons"]))
        for w in g["warnings"]:
            lines.append("    warning " + w["code"] + " (line " + str(w["line"]) + ")")
        for e in g["errors"]:
            lines.append("    error " + e["code"] + " (line " + str(e["line"]) + "): " + e["message"])
    lines.append("")
    if report["errors"]:
        lines.append("errors:")
        for e in report["errors"]:
            lines.append("  line " + str(e["line"]) + ": " + e["code"] + ": " + e["message"])
        lines.append("")
        lines.append("result: FAILED (" + str(len(report["errors"])) + " error(s))")
    else:
        lines.append("result: PASSED")
    return "\n".join(lines)


def run_self_test():
    """In-memory fixtures. No external file. Verify gate logic and idempotency."""
    fixture = "\n".join([
        "G001 | + | \u5b9e\u65f6\u6570\u636e,\u8d22\u7ecf\u67e5\u8be2,\u4f53\u80b2\u8d5b\u4e8b:\u7528\u6237\u95ee\u5929\u6c14/\u6307\u6570/\u6bd4\u5206 | web_search | \u7528\u6237\u786e\u8ba4\u4fe1\u606f\u51c6\u786e | 6/5 | 83% | Core",
        "G004 | + | \u7cbe\u786e\u8ba1\u7b97:\u9700\u8981\u8dd1\u4ee3\u7801\u6216\u7cbe\u786e\u7b97\u6570 | code_run | \u6d4b\u8bd5\u8f93\u51fa\u901a\u8fc7 | 4/4 | 100%? | draft",
        "G003 | \u2212 | \u6293\u53d6\u6307\u5b9a\u7f51\u9875\u5168\u6587 | \u5e76\u884c\u8c03\u7528 web_search+crawl_page | \u7528\u6237\u7ea0\u6b63\uff1a\u7ed3\u679c\u51b2\u7a81 | 3/0 | 0% | Negative",
    ])
    forged = "G010 | + | \u7c7b\u522b\u7532,\u7c7b\u522b\u4e59:\u573a\u666f\u63cf\u8ff0 | \u67d0\u5de5\u5177 | \u7528\u6237\u786e\u8ba4 | 2/2 | 100% | Core"
    estimated_forged = "G011 | + | \u7c7b\u522b\u7532,\u7c7b\u522b\u4e59:\u573a\u666f\u63cf\u8ff0 | \u67d0\u5de5\u5177 | \u7528\u6237\u786e\u8ba4 | 6/5 | 83%? | Core"

    checks = []

    r = build_report(fixture)
    verdicts = {g["id"]: g["verdict"] for g in r["genes"]}
    checks.append(("fixture has no errors", not r["errors"]))
    checks.append(("G001 CONFIRMED", verdicts.get("G001") == "CONFIRMED"))
    checks.append(("G004 KEEP_DRAFT", verdicts.get("G004") == "KEEP_DRAFT"))
    checks.append(("G003 NEGATIVE", verdicts.get("G003") == "NEGATIVE"))
    checks.append(("G001 gate passed", r["genes"][0]["gate"] is True))
    checks.append(("G004 gate not passed", r["genes"][1]["gate"] is False))

    r2 = build_report(fixture)
    checks.append(("text idempotent", render_text(r) == render_text(r2)))
    checks.append(("json idempotent", json.dumps(r, ensure_ascii=False, sort_keys=True)
                   == json.dumps(r2, ensure_ascii=False, sort_keys=True)))

    rf = build_report(forged)
    forge_codes = [e["code"] for e in rf["errors"]]
    checks.append(("forged promotion blocked", "E-FORGED-PROMOTION" in forge_codes))

    re_f = build_report(estimated_forged)
    est_codes = [e["code"] for e in re_f["errors"]]
    checks.append(("estimated Core blocked", "E-FORGED-PROMOTION" in est_codes))

    ok = all(flag for _, flag in checks)
    for label, flag in checks:
        print(("PASS " if flag else "FAIL ") + label)
    print("self-test: " + ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1


def main(argv=None):
    argv = list(sys.argv[1:]) if argv is None else list(argv)
    parser = argparse.ArgumentParser(
        prog="evo_gate.py",
        description="Lean Tools gene bank validator (read-only, standard library only).",
        epilog="exit codes: 0 pass / 1 validation error / 2 usage or file error")
    parser.add_argument("gene_bank", nargs="?", help="path to a UTF-8 gene bank file")
    parser.add_argument("--json", action="store_true", help="emit JSON report")
    parser.add_argument("--self-test", action="store_true",
                        help="run in-memory fixtures, no external file")
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    if not args.gene_bank:
        sys.stderr.write("usage: evo_gate.py <gene-bank.csv> [--json] | --self-test\n")
        return 2

    path = Path(args.gene_bank)
    if not path.is_file():
        sys.stderr.write("file not found or not readable: " + args.gene_bank + "\n")
        return 2
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        sys.stderr.write("file read failed: " + str(exc) + "\n")
        return 2

    report = build_report(text)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

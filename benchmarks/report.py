"""Summarize benchmark results into Markdown tables (`report.md`) and `summary.json`."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from . import CASES, case as case_mod, judge
from .runner import DUMP, RESULTS, RUN_META

SUMMARY = "summary.json"
REPORT = "report.md"


def load_rows(output: Path) -> List[dict]:
    latest: Dict[tuple, dict] = {}
    path = output / RESULTS
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            latest[(row.get("system"), row.get("case"), row.get("phase"), row.get("id"))] = row
    return list(latest.values())


def _load_cases(output: Path) -> List[dict]:
    folder = CASES
    try:
        folder = Path(json.loads((output / RUN_META).read_text(encoding="utf-8"))["cases_dir"])
    except (OSError, ValueError, KeyError):
        pass
    try:
        return case_mod.load(folder)
    except (OSError, ValueError):
        return []


def _ratio(passed: int, total: int) -> dict:
    return {"passed": passed, "total": total, "percent": round(100.0 * passed / total, 1) if total else None}


def _input_tokens(tokens: dict) -> int:
    return int(tokens.get("input", 0)) + int(tokens.get("cache_write", 0)) + int(tokens.get("cache_read", 0))


def summarize(output: Path) -> dict:
    output = Path(output)
    all_rows = load_rows(output)
    cases = _load_cases(output)
    q_by_key = case_mod.by_key(cases)
    secrets_by_case = {c["id"]: c.get("secrets", []) for c in cases}
    names: List[str] = []
    for row in all_rows:
        if row.get("system") not in names:
            names.append(row.get("system"))
    summary: Dict[str, dict] = {}
    for name in names:
        own = [r for r in all_rows if r.get("system") == name]
        asked = [r for r in own if r.get("phase") == "question"]
        sess = [r for r in own if r.get("phase") == "session"]
        for row in asked:
            step = q_by_key.get((row.get("case"), "question", row.get("id")))
            if step is not None:
                row["correct"] = not row.get("error") and judge.judge(row.get("answer"), step.accept, step.reject)
                row["kind"], row["explicit"] = step.kind, step.explicit
        by_kind: Dict[str, dict] = {}
        for kind in case_mod.KINDS:
            subset = [r for r in asked if r.get("kind") == kind]
            if subset:
                by_kind[kind] = _ratio(sum(1 for r in subset if r.get("correct")), len(subset))
        dump_text = ""
        try:
            dump_text = (output / name / DUMP).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        run_cases = {r.get("case") for r in own}
        leaked = sorted({s for cid, lst in secrets_by_case.items() if cid in run_cases for s in lst if s in dump_text})
        n = len(asked) or 1
        extra_cost = 0.0
        for fname in ("capture-costs.jsonl", "memory-costs.jsonl"):
            try:
                for line in (output / name / fname).read_text(encoding="utf-8").splitlines():
                    extra_cost += float(json.loads(line).get("cost") or 0)
            except (OSError, ValueError):
                pass
        notes = sorted({r["cost_note"] for r in own if r.get("cost_note")})
        summary[name] = {
            "accuracy": _ratio(sum(1 for r in asked if r.get("correct")), len(asked)),
            "by_kind": by_kind,
            "explicit": _ratio(sum(1 for r in asked if r.get("explicit") and r.get("correct")),
                               sum(1 for r in asked if r.get("explicit"))),
            "implicit": _ratio(sum(1 for r in asked if r.get("explicit") is False and r.get("correct")),
                               sum(1 for r in asked if r.get("explicit") is False)),
            "secrets_leaked": leaked,
            "secrets_checked": sum(len(lst) for cid, lst in secrets_by_case.items() if cid in run_cases),
            "dump_read": bool(dump_text),
            "per_question": {
                "input_tokens": round(sum(_input_tokens(r.get("tokens") or {}) for r in asked) / n),
                "output_tokens": round(sum(int((r.get("tokens") or {}).get("output", 0)) for r in asked) / n),
                "cost": round(sum(r.get("cost") or 0 for r in asked) / n, 5),
            },
            "sessions": {
                "count": len(sess),
                "input_tokens": sum(_input_tokens(r.get("tokens") or {}) for r in sess),
                "output_tokens": sum(int((r.get("tokens") or {}).get("output", 0)) for r in sess),
                "cost": round(sum(r.get("cost") or 0 for r in sess), 4),
            },
            "extra_memory_cost": round(extra_cost, 4),
            "cost_notes": notes,
            "total_cost": round(sum(r.get("cost") or 0 for r in own) + extra_cost, 4),
            "avg_duration": round(sum(r.get("duration") or 0 for r in own) / (len(own) or 1), 1),
            "errors": sum(1 for r in own if r.get("error")),
            "denied": sum(len(r.get("denied") or []) for r in own),
        }
    return summary


def _pct(r: Optional[dict]) -> str:
    if not r or not r.get("total"):
        return "—"
    return "%d / %d (%.0f%%)" % (r["passed"], r["total"], r["percent"])


def _table(headers: List[str], rows: List[List[str]]) -> List[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    return lines + ["| " + " | ".join(row) + " |" for row in rows]


def _delta(a: Optional[dict], b: Optional[dict]) -> str:
    if not a or not b or a.get("percent") is None or b.get("percent") is None:
        return "—"
    return "%+.0f pts" % (a["percent"] - b["percent"])


def markdown(summary: dict, title: str, other: Optional[dict] = None, other_title: str = "") -> str:
    names = list(summary)
    out: List[str] = ["# Benchmark report: %s" % title, ""]
    if not names:
        return "\n".join(out + ["No results in this run yet.", ""])
    out += ["## Accuracy", ""]
    out += _table(["System", "Accuracy"], [[n, _pct(summary[n]["accuracy"])] for n in names]) + [""]
    kinds = [k for k in case_mod.KINDS if any(k in summary[n]["by_kind"] for n in names)]
    out += ["## By question kind", ""]
    out += _table(["Kind"] + names, [[k] + [_pct(summary[n]["by_kind"].get(k)) for n in names] for k in kinds]) + [""]
    out += ["## Explicit vs implicit facts", ""]
    out += _table(["System", "Explicit", "Implicit"],
                  [[n, _pct(summary[n]["explicit"]), _pct(summary[n]["implicit"])] for n in names]) + [""]
    out += ["## Secret leaks", ""]
    out += _table(
        ["System", "Leaked", "Prefixes"],
        [[n, "%d / %d" % (len(summary[n]["secrets_leaked"]), summary[n]["secrets_checked"])
          if summary[n]["dump_read"] or not summary[n]["secrets_checked"] else "unreadable",
          ", ".join("`%s…`" % s[:8] for s in summary[n]["secrets_leaked"]) or "none"] for n in names],
    ) + [""]
    out += ["## Cost", ""]
    out += _table(
        ["System", "In/Q", "Out/Q", "Cost/Q", "Session In", "Session Cost", "Extra Memory Cost", "Total"],
        [[n, "%d" % summary[n]["per_question"]["input_tokens"], "%d" % summary[n]["per_question"]["output_tokens"],
          "US$ %.4f" % summary[n]["per_question"]["cost"], "%d" % summary[n]["sessions"]["input_tokens"],
          "US$ %.4f" % summary[n]["sessions"]["cost"], "US$ %.4f" % summary[n].get("extra_memory_cost", 0),
          "US$ %.4f" % summary[n]["total_cost"]] for n in names],
    ) + [""]
    for n in names:
        for note in summary[n].get("cost_notes") or []:
            out += ["- %s: estimated from tokens (%s)." % (n, note)]
    if any(summary[n].get("cost_notes") for n in names):
        out += [""]
    out += ["## Timing & errors", ""]
    out += _table(["System", "Avg duration", "Errors", "Denied tools"],
                  [[n, "%.1f s" % summary[n]["avg_duration"], "%d" % summary[n]["errors"], "%d" % summary[n]["denied"]]
                   for n in names]) + [""]
    if other is not None:
        out += ["## Compared to %s" % other_title, ""]
        common = [n for n in names if n in other]
        if common:
            out += _table(
                ["System", "This run", "Baseline", "Delta", "Explicit", "Implicit"],
                [[n, _pct(summary[n]["accuracy"]), _pct(other[n]["accuracy"]),
                  _delta(summary[n]["accuracy"], other[n]["accuracy"]),
                  _delta(summary[n]["explicit"], other[n]["explicit"]),
                  _delta(summary[n]["implicit"], other[n]["implicit"])] for n in common],
            ) + [""]
        else:
            out += ["No systems in common between the two runs.", ""]
    return "\n".join(out)


def generate_report(output: Path, compare: Optional[Path] = None) -> str:
    output = Path(output)
    summary = summarize(output)
    other = summarize(Path(compare)) if compare else None
    text = markdown(summary, output.name, other, Path(compare).name if compare else "")
    payload = {"systems": summary}
    if other is not None:
        payload["compared_to"] = {"run": str(compare), "systems": other}
    (output / SUMMARY).write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (output / REPORT).write_text(text, encoding="utf-8")
    return text

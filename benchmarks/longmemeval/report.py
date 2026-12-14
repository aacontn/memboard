"""Markdown and JSON report generator for LongMemEval runs."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

from ..report import _pct, _ratio, _table
from .data import TYPES
from .runner import INGEST_COSTS, QUESTION_COSTS, RESULTS, RUN_META, sum_costs

SUMMARY = "summary.json"
REPORT = "report.md"
ABSTENTION_LABEL = "abstention"


def load_rows(output: Path) -> Dict[tuple, dict]:
    latest: Dict[tuple, dict] = {}
    path = Path(output) / RESULTS
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            latest[(row.get("system"), row.get("question"), row.get("phase"))] = row
    return latest


def _in_tokens(tokens: dict) -> int:
    return sum(int(tokens.get(k) or 0) for k in ("input", "cache_write", "cache_read"))


def summarize(output: Path) -> dict:
    output = Path(output)
    latest = load_rows(output)
    names: List[str] = []
    for (name, _, _) in latest:
        if name not in names:
            names.append(name)
    summary: Dict[str, dict] = {}
    for name in names:
        judges = [r for (n, _, ph), r in latest.items() if n == name and ph == "judge" and not r.get("error")]
        questions = [r for (n, _, ph), r in latest.items() if n == name and ph == "question"]
        ingests = [r for (n, _, ph), r in latest.items() if n == name and ph == "ingest"]
        by_type: Dict[str, dict] = {}
        for qtype in TYPES:
            subset = [r for r in judges if r.get("type") == qtype]
            if subset:
                by_type[qtype] = _ratio(sum(1 for r in subset if r.get("correct")), len(subset))
        abs_rows = [r for r in judges if r.get("abstention")]
        if abs_rows:
            by_type[ABSTENTION_LABEL] = _ratio(sum(1 for r in abs_rows if r.get("correct")), len(abs_rows))
        ingest_totals = {"cost": 0.0, "input": 0, "output": 0, "calls": 0, "errors": 0}
        mem_q_cost = 0.0
        sys_dir = output / name
        if sys_dir.is_dir():
            for qdir in sorted(p for p in sys_dir.iterdir() if p.is_dir() and p.name != "raw"):
                tot = sum_costs(qdir, INGEST_COSTS)
                for k in ingest_totals:
                    ingest_totals[k] += tot[k]
                mem_q_cost += sum_costs(qdir, (QUESTION_COSTS,))["cost"]
        answered = [r for r in questions if not r.get("error")]
        n = len(answered) or 1
        q_cost = sum(float(r.get("cost") or 0) for r in questions) + mem_q_cost
        j_cost = sum(float(r.get("cost") or 0) for r in judges)
        ing_ok = [r for r in ingests if not r.get("error")]
        summary[name] = {
            "accuracy": _ratio(sum(1 for r in judges if r.get("correct")), len(judges)),
            "by_type": by_type,
            "ingest": {
                "questions": len(ing_ok),
                "cost": round(ingest_totals["cost"], 4),
                "input_tokens": ingest_totals["input"],
                "output_tokens": ingest_totals["output"],
                "calls": ingest_totals["calls"],
                "error_calls": ingest_totals["errors"],
                "failed_sessions": sum(int(r.get("failed") or 0) for r in ingests),
                "avg_duration": round(sum(float(r.get("duration") or 0) for r in ing_ok) / (len(ing_ok) or 1), 1),
            },
            "questions": {
                "count": len(answered),
                "cost": round(q_cost, 4),
                "memory_cost": round(mem_q_cost, 4),
                "input_tokens_per_q": round(sum(_in_tokens(r.get("tokens") or {}) for r in answered) / n),
                "output_tokens_per_q": round(sum(int((r.get("tokens") or {}).get("output") or 0) for r in answered) / n),
                "cost_per_q": round(q_cost / n, 5),
                "avg_duration": round(sum(float(r.get("duration") or 0) for r in answered) / n, 1),
            },
            "judge_cost": round(j_cost, 4),
            "total_cost": round(ingest_totals["cost"] + q_cost + j_cost, 4),
            "errors": sum(1 for (n_, _, _), r in latest.items() if n_ == name and r.get("error")),
        }
    return summary


def markdown(summary: dict, title: str, version: Optional[str] = None) -> str:
    names = list(summary)
    out: List[str] = ["# LongMemEval: %s" % title, ""]
    if version:
        out += ["Memboard checkout: `%s`." % version, ""]
    if not names:
        return "\n".join(out + ["No results yet.", ""])
    out += ["## Accuracy", ""]
    out += _table(["System", "Accuracy"], [[n, _pct(summary[n]["accuracy"])] for n in names]) + [""]
    qtypes = [t for t in list(TYPES) + [ABSTENTION_LABEL] if any(t in summary[n]["by_type"] for n in names)]
    out += ["## By question type", ""]
    out += _table(["Type"] + names, [[t] + [_pct(summary[n]["by_type"].get(t)) for n in names] for t in qtypes]) + [""]
    out += ["## Cost", ""]
    out += _table(
        ["System", "Ingest", "Ingest Tokens (in/out)", "Questions", "Tokens/Q (in/out)", "Cost/Q", "Judge", "Total"],
        [[n, "US$ %.4f" % summary[n]["ingest"]["cost"],
          "%d / %d" % (summary[n]["ingest"]["input_tokens"], summary[n]["ingest"]["output_tokens"]),
          "US$ %.4f" % summary[n]["questions"]["cost"],
          "%d / %d" % (summary[n]["questions"]["input_tokens_per_q"], summary[n]["questions"]["output_tokens_per_q"]),
          "US$ %.4f" % summary[n]["questions"]["cost_per_q"],
          "US$ %.4f" % summary[n]["judge_cost"],
          "US$ %.4f" % summary[n]["total_cost"]] for n in names],
    ) + [""]
    return "\n".join(out)


def generate_report(output: Path) -> str:
    output = Path(output)
    summary = summarize(output)
    version = None
    try:
        version = json.loads((output / RUN_META).read_text(encoding="utf-8")).get("memboard_version")
    except (OSError, ValueError):
        pass
    text = markdown(summary, output.name, Path(version).name if version else None)
    (output / SUMMARY).write_text(json.dumps({"systems": summary}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (output / REPORT).write_text(text, encoding="utf-8")
    return text

"""CLI entry point for benchmarks: `python3 -m benchmarks <run|report|longmemeval|validate>`."""
from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path
from typing import List, Optional

from . import CASES, case as case_mod
from .report import generate_report
from .runner import Options, Runner


def _csv(text: str) -> List[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m benchmarks", description="Agent memory benchmark harness.")
    sub = parser.add_subparsers(dest="cmd")

    run_p = sub.add_parser("run", help="Run synthetic cases across selected memory systems.")
    run_p.add_argument("--output", required=True, help="Output folder outside your home directory and this repo.")
    run_p.add_argument("--systems", required=True, type=_csv,
                       help="Comma-separated: no-memory, single-file, native, memboard, memboard-capture, graphiti, mem0, letta.")
    run_p.add_argument("--memboard-version", action="append", default=[], metavar="DIR",
                       help="Memboard checkout directory (repeatable).")
    run_p.add_argument("--model", default="claude-sonnet-5-5")
    run_p.add_argument("--capture-model", default="claude-haiku-5-5")
    run_p.add_argument("--cases", type=_csv, help="Subset of case IDs (comma-separated).")
    run_p.add_argument("--cases-dir", default=str(CASES))
    run_p.add_argument("--parallel", type=int, default=4)
    run_p.add_argument("--claude", default="claude")
    run_p.add_argument("--timeout", type=float, default=300)
    run_p.add_argument("--max-usd", type=float)
    run_p.add_argument("--key-cmd", type=shlex.split, metavar="CMD",
                       help="Wrapper command injecting ANTHROPIC_API_KEY for competitor servers.")

    rep_p = sub.add_parser("report", help="Generate Markdown and JSON reports for a completed run.")
    rep_p.add_argument("output")
    rep_p.add_argument("--compare", metavar="OTHER")

    lme = sub.add_parser("longmemeval", help="Run the stratified LongMemEval subset.")
    lme.add_argument("--output", required=True)
    lme.add_argument("--systems", type=_csv, default=[])
    lme.add_argument("--questions", type=int)
    lme.add_argument("--ids", type=_csv)
    lme.add_argument("--parallel", type=int, default=6)
    lme.add_argument("--data")
    lme.add_argument("--memboard-version", metavar="DIR")
    lme.add_argument("--model", default="claude-sonnet-5-5")
    lme.add_argument("--capture-model", default="claude-haiku-5-5")
    lme.add_argument("--file-model", default="claude-haiku-5-5")
    lme.add_argument("--judge-model", default="claude-sonnet-5-5")
    lme.add_argument("--claude", default="claude")
    lme.add_argument("--timeout", type=float, default=900)
    lme.add_argument("--key-cmd", type=shlex.split, metavar="CMD")
    lme.add_argument("--report", action="store_true")
    lme.add_argument("--build-subset", action="store_true")

    val_p = sub.add_parser("validate", help="Validate benchmark cases without executing anything.")
    val_p.add_argument("--cases-dir", default=str(CASES))

    args = parser.parse_args(argv)
    if args.cmd == "run":
        try:
            return Runner(Options(
                output=Path(args.output), systems=args.systems,
                versions=[Path(v) for v in args.memboard_version], model=args.model,
                cases=args.cases, cases_dir=Path(args.cases_dir), parallel=args.parallel,
                claude=args.claude, timeout=args.timeout, max_usd=args.max_usd,
                capture_model=args.capture_model, key_cmd=args.key_cmd,
            )).run()
        except ValueError as exc:
            print(exc)
            return 2
    if args.cmd == "report":
        out_dir = Path(args.output)
        if not out_dir.is_dir():
            print("Run directory '%s' does not exist." % out_dir)
            return 2
        print(generate_report(out_dir, Path(args.compare) if args.compare else None))
        return 0
    if args.cmd == "longmemeval":
        return _run_longmemeval(args)
    if args.cmd == "validate":
        cases = case_mod.load(Path(args.cases_dir))
        errors = case_mod.validate(cases)
        for err in errors:
            print("- " + err)
        if not errors:
            print("%d cases and %d questions validated cleanly." % (len(cases), sum(len(c.get("questions", [])) for c in cases)))
        return 1 if errors else 0
    parser.print_help()
    return 2


def _run_longmemeval(args) -> int:
    from .longmemeval import data as data_mod, report as lme_report
    from .longmemeval.runner import DEFAULT_DATA, LMEOptions, LMERunner
    out_dir = Path(args.output)
    data_file = Path(args.data) if args.data else DEFAULT_DATA
    if args.build_subset:
        questions = data_mod.load(data_file)
        ids = data_mod.build_subset(questions)
        data_mod.save_subset(ids, questions)
        print("%d questions saved to subset." % len(ids))
        return 0
    if args.report:
        if not out_dir.is_dir():
            print("Run directory '%s' does not exist." % out_dir)
            return 2
        print(lme_report.generate_report(out_dir))
        return 0
    if not args.systems:
        print("Missing `--systems`: memboard,graphiti,mem0,single-file,full-context")
        return 2
    try:
        code = LMERunner(LMEOptions(
            output=out_dir, systems=args.systems, data=data_file, questions=args.questions, ids=args.ids,
            parallel=args.parallel, version=Path(args.memboard_version) if args.memboard_version else None,
            model=args.model, capture_model=args.capture_model, file_model=args.file_model,
            judge_model=args.judge_model, claude=args.claude, timeout=args.timeout, key_cmd=args.key_cmd,
        )).run()
    except ValueError as exc:
        print(exc)
        return 2
    if code == 0:
        print(lme_report.generate_report(out_dir))
    return code


if __name__ == "__main__":
    sys.exit(main())

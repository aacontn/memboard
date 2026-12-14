"""Benchmark harness for comparing memory systems on multi-session coding-agent tasks.

Runs the same isolated agent (`claude -p`) with different memory systems against identical synthetic
sessions and follow-up questions, then scores accuracy, secret leaks, token usage, and cost.
Run via `python3 -m benchmarks`.
"""
from pathlib import Path

CASES = Path(__file__).resolve().parent / "cases"
TODAY = "2026-12-07"

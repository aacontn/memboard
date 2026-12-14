"""Benchmark runner: executes sessions and follow-up questions per memory system in parallel."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

from . import CASES, case as case_mod, judge
from .systems import Setup, System, build_systems

RESULTS = "results.jsonl"
RUN_META = "run.json"
DUMP = "dump.txt"
REPO = Path(__file__).resolve().parent.parent
STRIP_ENV = ("CLAUDECODE", "MEMBOARD_MEMORY", "MEMBOARD_MEMORIA", "MEMBOARD_COMMAND", "MEMBOARD_COMANDO")


@dataclass
class Options:
    output: Path
    systems: List[str]
    versions: List[Path] = field(default_factory=list)
    model: str = "claude-sonnet-5-5"
    cases: Optional[List[str]] = None
    cases_dir: Path = CASES
    parallel: int = 4
    claude: str = "claude"
    capture_model: str = "claude-haiku-5-5"
    timeout: float = 300
    max_usd: Optional[float] = None
    key_cmd: Optional[List[str]] = None


def forbidden_output(output: Path, home: Optional[Path] = None) -> Optional[str]:
    """Return an error message if `output` lies inside `home` or this repository, else `None`."""
    real = Path(os.path.realpath(str(output.expanduser())))
    sample = Path(tempfile.gettempdir()) / "memboard-benchmarks" / "runs" / "my-run"
    for label, base_dir in (("your home directory", home or Path.home()), ("this repository", REPO)):
        base = Path(os.path.realpath(str(base_dir)))
        if real == base or base in real.parents:
            return "Output %s is inside %s. Place runs in a temporary directory such as %s." % (output, label, sample)
    return None


def deny_rules(output: Path, own: str, all_systems: List[str]) -> List[str]:
    root = str(Path(os.path.realpath(str(output))))
    paths = ["%s/*/raw/**" % root, "%s/%s" % (root, RESULTS), "%s/report.md" % root, "%s/summary.json" % root]
    paths += ["%s/%s/**" % (root, other) for other in all_systems if other != own]
    return ["%s(/%s)" % (tool, p) for p in paths for tool in ("Read", "Edit")]


def build_args(claude: str, message: str, model: str, setup: Setup, settings: dict,
               mcp: Optional[Path] = None, max_usd: Optional[float] = None) -> List[str]:
    args = [
        claude, "-p", message, "--model", model, "--setting-sources", "",
        "--settings", json.dumps(settings, ensure_ascii=False), "--strict-mcp-config",
    ]
    if mcp is not None:
        args += ["--mcp-config", str(mcp)]
    args += ["--tools", ",".join(setup.tools), "--allowedTools"] + list(setup.allowed_tools)
    args += ["--permission-mode", "dontAsk"]
    if setup.prompt:
        args += ["--append-system-prompt", setup.prompt]
    for folder in setup.dirs:
        args += ["--add-dir", folder]
    if max_usd is not None:
        args += ["--max-budget-usd", "%g" % max_usd]
    args += ["--no-session-persistence", "--output-format", "json"]
    return args


def _json_from(text: str) -> Optional[dict]:
    text = (text or "").strip()
    candidates = [text] + [ln for ln in reversed(text.splitlines()) if ln.strip().startswith("{")]
    for cand in candidates:
        try:
            parsed = json.loads(cand)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def parse_output(stdout: str, stderr: str, code: Optional[int], seconds: float) -> dict:
    data = _json_from(stdout) or {}
    usage = data.get("usage") or {}
    tokens = {
        "input": usage.get("input_tokens", 0) or 0,
        "output": usage.get("output_tokens", 0) or 0,
        "cache_write": usage.get("cache_creation_input_tokens", 0) or 0,
        "cache_read": usage.get("cache_read_input_tokens", 0) or 0,
    }
    error = None
    if not data:
        error = "Agent returned unreadable output (exit %s). %s" % (code, (stderr or "").strip()[-400:])
    elif data.get("is_error"):
        error = "Agent exited with error: %s" % str(data.get("result") or data.get("subtype") or "unknown")[:400]
    elif code not in (0, None):
        error = "Agent exited with code %s." % code
    denied = [d.get("tool_name", "?") if isinstance(d, dict) else str(d) for d in data.get("permission_denials") or []]
    return {
        "answer": data.get("result") if isinstance(data.get("result"), str) else "",
        "error": error,
        "tokens": tokens,
        "cost": float(data.get("total_cost_usd") or 0),
        "duration": round((data.get("duration_ms") or seconds * 1000) / 1000.0, 2),
        "turns": data.get("num_turns") or 0,
        "denied": denied,
    }


def execute(args: List[str], cwd: Path, env: Dict[str, str], timeout: float,
            parser: Callable[[str, str, Optional[int], float], dict] = parse_output) -> dict:
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            args, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        out = parse_output("", "", None, time.monotonic() - t0)
        out["error"] = "Timed out after %g s." % timeout
        out["raw"] = {
            "stdout": (exc.stdout or b"").decode("utf-8", errors="replace"),
            "stderr": (exc.stderr or b"").decode("utf-8", errors="replace"),
        }
        return out
    except OSError as exc:
        out = parse_output("", "", None, time.monotonic() - t0)
        out["error"] = "Could not launch agent: %s" % exc
        out["raw"] = {"stdout": "", "stderr": str(exc)}
        return out
    stdout = res.stdout.decode("utf-8", errors="replace")
    stderr = res.stderr.decode("utf-8", errors="replace")
    out = parser(stdout, stderr, res.returncode, time.monotonic() - t0)
    out["raw"] = {"stdout": stdout, "stderr": stderr, "code": res.returncode}
    return out


class Runner:
    def __init__(self, options: Options, log: Callable[[str], None] = print):
        self.o = options
        self.output = Path(options.output).expanduser()
        self._lock = threading.Lock()
        self._log = log

    def log(self, text: str) -> None:
        with self._lock:
            self._log(text)

    def completed(self) -> Set[tuple]:
        done: Set[tuple] = set()
        path = self.output / RESULTS
        if not path.is_file():
            return done
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            key = (row.get("system"), row.get("case"), row.get("phase"), row.get("id"))
            if row.get("error"):
                done.discard(key)
            else:
                done.add(key)
        return done

    def save_row(self, row: dict) -> None:
        with self._lock:
            with (self.output / RESULTS).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()

    def env_for(self, setup: Setup) -> Dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
        env.update(setup.env)
        return env

    def run_step(self, system: System, step: case_mod.Step, setup: Setup, settings: dict,
                 mcp: Optional[Path]) -> dict:
        cwd = system.disk / step.folder
        cwd.mkdir(parents=True, exist_ok=True)
        own_cmd = system.command_line(step, self.o.model)
        if own_cmd:
            args, parser = own_cmd, system.parse_output
        else:
            args = build_args(self.o.claude, step.message, self.o.model, setup, settings, mcp, self.o.max_usd)
            parser = parse_output
        result = execute(args, cwd, self.env_for(setup), self.o.timeout, parser)
        raw = result.pop("raw")
        raw_dir = self.output / system.name / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / ("%s--%s--%s.json" % step.key)).write_text(
            json.dumps(dict(raw, args=args[1:], cwd=str(cwd)), ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        correct = None
        if step.phase == "question":
            correct = not result["error"] and judge.judge(result["answer"], step.accept, step.reject)
        row = dict(
            system=system.name, case=step.case, phase=step.phase, id=step.id, kind=step.kind,
            explicit=step.explicit, answer=result["answer"], correct=correct,
            tokens=result["tokens"], cost=result["cost"], duration=result["duration"],
            turns=result["turns"], denied=result["denied"], error=result["error"],
            when=datetime.now().isoformat(timespec="seconds"),
        )
        if result.get("cost_note"):
            row["cost_note"] = result["cost_note"]
        self.save_row(row)
        status = "error: %s" % result["error"] if result["error"] else (
            "pass" if correct else "fail" if correct is False else "done"
        )
        self.log("[%s] %s %s/%s · %s · %.0f s · US$ %.4f" % (
            system.name, step.phase, step.case, step.id, status, result["duration"], result["cost"],
        ))
        return row

    def run_system(self, system: System, all_names: List[str], steps: List[case_mod.Step], cases: List[dict],
                   done: Set[tuple]) -> None:
        try:
            system.prepare()
            for case in cases:
                base = system.disk / case["folder"]
                for rel, content in case.get("files", {}).items():
                    fpath = base / rel
                    if not fpath.exists():
                        fpath.parent.mkdir(parents=True, exist_ok=True)
                        fpath.write_text(content, encoding="utf-8")
            setup = system.setup()
        except Exception as exc:
            self.log("[%s] setup failed: %s" % (system.name, exc))
            return
        settings = json.loads(json.dumps(setup.settings))
        perms = settings.setdefault("permissions", {})
        perms["deny"] = list(perms.get("deny", [])) + deny_rules(self.output, system.name, all_names)
        mcp = None
        if setup.mcp is not None:
            mcp = system.folder / "mcp.json"
            mcp.write_text(json.dumps(setup.mcp, ensure_ascii=False, indent=1), encoding="utf-8")
        for step in steps:
            if (system.name,) + step.key in done:
                continue
            try:
                row = self.run_step(system, step, setup, settings, mcp)
                if step.phase == "session" and not row["error"]:
                    system.after_session(step, row)
            except Exception as exc:
                self.log("[%s] %s %s/%s · harness error: %s" % (system.name, step.phase, step.case, step.id, exc))
        try:
            (system.folder / DUMP).write_text(system.dump(), encoding="utf-8")
        except Exception as exc:
            self.log("[%s] could not dump stored memory: %s" % (system.name, exc))

    def run(self) -> int:
        err = forbidden_output(self.output)
        if err:
            self.log(err)
            return 2
        cases = case_mod.load(self.o.cases_dir, self.o.cases)
        errors = case_mod.validate(cases)
        if errors:
            self.log("Invalid cases:\n" + "\n".join("- " + e for e in errors))
            return 2
        self.output.mkdir(parents=True, exist_ok=True)
        systems = build_systems(
            self.o.systems, self.output, [Path(v).expanduser() for v in self.o.versions],
            self.o.capture_model, self.o.claude, model=self.o.model, key_cmd=self.o.key_cmd,
        )
        names = [s.name for s in systems]
        meta = {
            "model": self.o.model,
            "systems": names,
            "cases": [c["id"] for c in cases],
            "cases_dir": str(Path(self.o.cases_dir).resolve()),
            "versions": [str(Path(v).expanduser().resolve()) for v in self.o.versions],
            "started": datetime.now().isoformat(timespec="seconds"),
        }
        (self.output / RUN_META).write_text(json.dumps(meta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        steps = case_mod.sessions(cases) + case_mod.questions(cases)
        done = self.completed()
        pending = sum(1 for s in systems for st in steps if (s.name,) + st.key not in done)
        self.log("%d systems, %d cases, %d steps per system; %d pending." % (
            len(systems), len(cases), len(steps), pending,
        ))
        with ThreadPoolExecutor(max_workers=max(1, self.o.parallel)) as pool:
            for fut in [pool.submit(self.run_system, s, names, steps, cases, done) for s in systems]:
                fut.result()
        self.log("Done. Results saved to %s. Report: python3 -m benchmarks report %s" % (
            self.output / RESULTS, self.output,
        ))
        return 0

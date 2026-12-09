"""LongMemEval runner: per-question ingestion, QA querying, and official QA judge scoring."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from .. import systems as sys_mod
from ..runner import REPO, STRIP_ENV, build_args, deny_rules, forbidden_output, parse_output
from . import SUBSET, data as data_mod, judge

SYSTEM_NAMES = ("memboard", "graphiti", "mem0", "single-file", "full-context")
RESULTS = "results.jsonl"
RUN_META = "run.json"
QUESTIONS_FILE = "questions.json"
DEFAULT_DATA = sys_mod.COMPETITORS_DIR.parent / "data" / "longmemeval" / data_mod.DATASET_FILE
VERSIONS_DIR = sys_mod.COMPETITORS_DIR.parent / "versions"
INGESTED = "ingested.txt"
INGEST_COSTS = ("capture-costs.jsonl", "memory-costs.jsonl")
QUESTION_COSTS = "memory-costs-questions.jsonl"

FILE_PROMPT = (
    "You are reading a conversation a user had with an AI assistant on {date}. Extract durable facts worth "
    "remembering about the user for future conversations as concise `- ` bullets. If nothing is worth remembering, "
    "reply exactly: NONE.\n\n<conversation>\n{conversation}\n</conversation>"
)


@dataclass
class LMEOptions:
    output: Path
    systems: List[str]
    data: Path = DEFAULT_DATA
    questions: Optional[int] = None
    ids: Optional[List[str]] = None
    parallel: int = 6
    version: Optional[Path] = None
    model: str = "claude-sonnet-5-5"
    capture_model: str = "claude-haiku-5-5"
    file_model: str = "claude-haiku-5-5"
    judge_model: str = "claude-sonnet-5-5"
    claude: str = "claude"
    timeout: float = 900
    key_cmd: Optional[List[str]] = None
    competitors: Optional[Path] = None
    subset: Path = SUBSET


class Notes(sys_mod.SingleFile):
    @property
    def file(self) -> Path:
        return self.memory / "NOTES.md"

    def prepare(self) -> None:
        sys_mod.System.prepare(self)
        self.memory.mkdir(parents=True, exist_ok=True)
        if not self.file.exists():
            self.file.write_text("# Notes\n", encoding="utf-8")


class _SeparateQueryCosts:
    @property
    def costs_file(self) -> Path:
        return self.folder / QUESTION_COSTS


class GraphitiLME(_SeparateQueryCosts, sys_mod.Graphiti):
    pass


class Mem0LME(_SeparateQueryCosts, sys_mod.Mem0):
    pass


class FullContext(sys_mod.NoMemory):
    name = "full-context"


def memboard_snapshot(base: Path = VERSIONS_DIR, repo: Path = REPO) -> Path:
    res = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%h", "--", "memboard", "bin"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
    )
    commit = res.stdout.strip()
    if res.returncode != 0 or not commit:
        raise RuntimeError("Could not determine Memboard commit: %s" % res.stderr.strip())
    dest = Path(base) / commit
    if (dest / "memboard" / "__init__.py").is_file():
        return dest
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tar_path = Path(tmp) / "snapshot.tar"
        subprocess.run(
            ["git", "-C", str(repo), "archive", "--format=tar", "-o", str(tar_path), commit, "memboard", "bin"],
            check=True,
        )
        with tarfile.open(str(tar_path)) as tar:
            tar.extractall(str(dest))
    return dest


def build_system(name: str, folder: Path, opts: LMEOptions, checkout: Optional[Path]) -> sys_mod.System:
    if name == "memboard":
        assert checkout is not None
        return sys_mod.MemboardWithCapture(folder, checkout, opts.capture_model, opts.claude)
    if name == "graphiti":
        return GraphitiLME(folder, opts.key_cmd, opts.competitors)
    if name == "mem0":
        return Mem0LME(folder, opts.key_cmd, opts.competitors)
    if name == "single-file":
        return Notes(folder)
    if name == "full-context":
        return FullContext(folder)
    raise ValueError("Unknown system %r. Available: %s." % (name, ", ".join(SYSTEM_NAMES)))


def run_process(args: List[str], cwd: Path, env: Dict[str, str], timeout: float,
                stdin_text: Optional[str] = None) -> dict:
    t0 = time.monotonic()
    try:
        res = subprocess.run(
            args, cwd=str(cwd), env=env,
            input=stdin_text.encode("utf-8") if stdin_text is not None else None,
            stdin=subprocess.DEVNULL if stdin_text is None else None,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        out = parse_output("", "", None, time.monotonic() - t0)
        out["error"] = "Timed out after %g s." % timeout
        out["raw"] = {"stdout": "", "stderr": ""}
        return out
    except OSError as exc:
        out = parse_output("", "", None, time.monotonic() - t0)
        out["error"] = "Could not launch agent: %s" % exc
        out["raw"] = {"stdout": "", "stderr": str(exc)}
        return out
    stdout = res.stdout.decode("utf-8", errors="replace")
    stderr = res.stderr.decode("utf-8", errors="replace")
    out = parse_output(stdout, stderr, res.returncode, time.monotonic() - t0)
    out["raw"] = {"stdout": stdout, "stderr": stderr, "code": res.returncode}
    return out


def sum_costs(folder: Path, filenames=INGEST_COSTS) -> dict:
    total = {"cost": 0.0, "input": 0, "output": 0, "calls": 0, "errors": 0}
    for fname in filenames:
        path = Path(folder) / fname
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            total["cost"] += float(row.get("cost") or 0)
            total["input"] += int(row.get("input") or 0)
            total["output"] += int(row.get("output") or 0)
            total["calls"] += 1
            total["errors"] += 1 if row.get("error") else 0
    total["cost"] = round(total["cost"], 6)
    return total


class LMERunner:
    def __init__(self, opts: LMEOptions, log: Callable[[str], None] = print,
                 caller: Callable[..., dict] = judge.call_api):
        self.o = opts
        self.output = Path(opts.output).expanduser()
        self._lock = threading.Lock()
        self._log = log
        self.caller = caller
        self.checkout: Optional[Path] = None
        self.questions: Dict[str, dict] = {}
        self.latest: Dict[Tuple[str, str, str], dict] = {}

    def log(self, text: str) -> None:
        with self._lock:
            self._log(text)

    def save_row(self, row: dict) -> None:
        row = dict(row, when=datetime.now().isoformat(timespec="seconds"))
        with self._lock:
            with (self.output / RESULTS).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            self.latest[(row["system"], row["question"], row["phase"])] = row

    def load_done(self) -> None:
        path = self.output / RESULTS
        if not path.is_file():
            return
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            self.latest[(row.get("system"), row.get("question"), row.get("phase"))] = row

    def is_done(self, name: str, qid: str, phase: str) -> bool:
        row = self.latest.get((name, qid, phase))
        return bool(row) and not row.get("error")

    def selected_ids(self) -> List[str]:
        ids = list(self.o.ids) if self.o.ids else data_mod.read_subset(self.o.subset)
        if self.o.questions:
            ids = ids[:self.o.questions]
        return ids

    def load_questions(self, ids: List[str]) -> None:
        path = self.output / QUESTIONS_FILE
        cached: Dict[str, dict] = {}
        if path.is_file():
            cached = {q["question_id"]: q for q in json.loads(path.read_text(encoding="utf-8"))}
        missing = [i for i in ids if i not in cached]
        if missing:
            all_q = {q["question_id"]: q for q in data_mod.load(self.o.data)}
            unknown = [i for i in missing if i not in all_q]
            if unknown:
                raise ValueError("Missing in %s: %s" % (self.o.data, ", ".join(unknown)))
            for i in missing:
                cached[i] = all_q[i]
            path.write_text(json.dumps(list(cached.values()), ensure_ascii=False) + "\n", encoding="utf-8")
        self.questions = {i: cached[i] for i in ids}

    @staticmethod
    def _ingested(folder: Path) -> Set[str]:
        p = folder / INGESTED
        return set(p.read_text(encoding="utf-8").split()) if p.is_file() else set()

    @staticmethod
    def _mark_ingested(folder: Path, sid: str) -> None:
        with (folder / INGESTED).open("a", encoding="utf-8") as fh:
            fh.write(sid + "\n")

    def ingest(self, name: str, system: sys_mod.System, question: dict) -> dict:
        qid = question["question_id"]
        convs = data_mod.sessions(question)
        t0 = time.monotonic()
        failed = 0
        if name == "memboard":
            failed = self._ingest_memboard(system, convs)
        elif name in ("graphiti", "mem0"):
            failed = self._ingest_library(system, convs)
        elif name == "single-file":
            failed = self._ingest_file(system, convs)
        costs = sum_costs(system.folder)
        return {
            "system": name, "question": qid, "phase": "ingest", "type": question["question_type"],
            "sessions": len(convs), "failed": failed, "cost": costs["cost"],
            "tokens": {"input": costs["input"], "output": costs["output"]}, "calls": costs["calls"],
            "duration": round(time.monotonic() - t0, 1), "error": None,
        }

    def _ingest_memboard(self, system: sys_mod.MemboardWithCapture, convs: List[dict]) -> int:
        done = self._ingested(system.folder)
        conv_dir = system.folder / "conversations"
        conv_dir.mkdir(parents=True, exist_ok=True)
        failed = 0
        for conv in convs:
            if conv["id"] in done:
                continue
            path = conv_dir / ("%s.jsonl" % conv["id"])
            path.write_text(data_mod.claude_jsonl(conv, str(system.disk)), encoding="utf-8")
            res = subprocess.run(
                [str(system.launcher), "capture", "--session", str(path), "--author", "capture"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, timeout=900,
            )
            with (system.folder / "capture.log").open("a", encoding="utf-8") as fh:
                fh.write("%s · %s\n" % (conv["id"], " ".join(res.stdout.split())[:500]))
            if res.returncode != 0:
                failed += 1
                continue
            self._mark_ingested(system.folder, conv["id"])
        return failed

    def _ingest_library(self, system: sys_mod.WithMCP, convs: List[dict]) -> int:
        path = system.folder / "sessions.json"
        path.write_text(json.dumps(convs, ensure_ascii=False), encoding="utf-8")
        cmd = system.key_cmd + system._server_args(
            "--models", str(system.competitors / "models"),
            "--costs", str(system.folder / "memory-costs.jsonl"),
            "--ingest", str(path),
        )
        env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
        env["SEMAPHORE_LIMIT"] = "4"
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             universal_newlines=True, env=env, timeout=6 * 3600)
        (system.folder / "ingest.log").write_text(res.stderr[-20000:], encoding="utf-8")
        if res.returncode != 0:
            raise RuntimeError("Ingest exited with code %s: %s" % (res.returncode, res.stderr.strip()[-400:]))
        summary = {}
        for line in reversed(res.stdout.splitlines()):
            try:
                summary = json.loads(line)
                break
            except ValueError:
                continue
        return int(summary.get("failed") or 0)

    def _ingest_file(self, system: Notes, convs: List[dict]) -> int:
        done = self._ingested(system.folder)
        failed = 0
        for conv in convs:
            if conv["id"] in done:
                continue
            prompt_txt = FILE_PROMPT.format(date=conv["date_text"], conversation=data_mod.session_text(conv))
            t0 = time.monotonic()
            try:
                res = self.caller(self.o.file_model, prompt_txt, max_tokens=1500)
            except Exception as exc:
                failed += 1
                self.log("[single-file] session %s failed: %s" % (conv["id"], exc))
                continue
            with (system.folder / "memory-costs.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "source": "single-file", "model": self.o.file_model, "cost": res["cost"],
                    "seconds": round(time.monotonic() - t0, 1),
                    "input": res["tokens"]["input"] + res["tokens"]["cache_write"] + res["tokens"]["cache_read"],
                    "output": res["tokens"]["output"], "error": False,
                }) + "\n")
            notes = (res["text"] or "").strip()
            if notes and notes.upper().strip(" .") != "NONE":
                with system.file.open("a", encoding="utf-8") as fh:
                    fh.write("\n## Conversation on %s\n\n%s\n" % (conv["date_text"], notes))
            self._mark_ingested(system.folder, conv["id"])
        return failed

    def deny_for(self, name: str, qid: str) -> List[str]:
        root = str(Path(os.path.realpath(str(self.output))))
        rules = deny_rules(self.output, name, list(self.o.systems))
        paths = ["%s/%s/%s/**" % (root, name, other) for other in self.questions if other != qid]
        paths += ["%s/%s" % (root, QUESTIONS_FILE), "%s/**" % os.path.realpath(str(Path(self.o.data).parent))]
        return rules + ["%s(/%s)" % (tool, p) for p in paths for tool in ("Read", "Edit")]

    def ask(self, name: str, system: sys_mod.System, question: dict) -> dict:
        qid = question["question_id"]
        setup = system.setup()
        settings = json.loads(json.dumps(setup.settings))
        perms = settings.setdefault("permissions", {})
        perms["deny"] = list(perms.get("deny", [])) + self.deny_for(name, qid)
        mcp = None
        if setup.mcp is not None:
            mcp = system.folder / "mcp.json"
            mcp.write_text(json.dumps(setup.mcp, ensure_ascii=False, indent=1), encoding="utf-8")
        system.disk.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
        env.update(setup.env)
        msg = data_mod.prompt_message(question)
        if name == "full-context":
            env["DISABLE_PROMPT_CACHING"] = "1"
            args = [
                self.o.claude, "-p", "--model", self.o.model, "--setting-sources", "",
                "--settings", json.dumps(settings, ensure_ascii=False), "--strict-mcp-config", "--tools", "",
                "--no-session-persistence", "--output-format", "json",
            ]
            res = run_process(args, system.disk, env, self.o.timeout, data_mod.haystack(question) + "\n\n" + msg)
        else:
            args = build_args(self.o.claude, msg, self.o.model, setup, settings, mcp)
            res = run_process(args, system.disk, env, self.o.timeout)
        raw = res.pop("raw")
        raw_dir = self.output / name / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        (raw_dir / ("%s.json" % qid)).write_text(json.dumps(dict(raw, args=args[1:]), ensure_ascii=False, indent=1),
                                                 encoding="utf-8")
        return {
            "system": name, "question": qid, "phase": "question", "type": question["question_type"],
            "abstention": data_mod.is_abstention(qid), "answer": res["answer"],
            "tokens": res["tokens"], "cost": res["cost"], "duration": res["duration"],
            "turns": res["turns"], "denied": res["denied"], "error": res["error"],
            "memory": sum_costs(system.folder, (QUESTION_COSTS,))["cost"],
        }

    def score(self, name: str, question: dict, answer: str) -> dict:
        qid = question["question_id"]
        row = {"system": name, "question": qid, "phase": "judge", "type": question["question_type"],
               "abstention": data_mod.is_abstention(qid), "error": None}
        try:
            verdict = judge.judge(
                question["question_type"], question["question"], str(question["answer"]),
                answer, data_mod.is_abstention(qid), self.o.judge_model, self.caller,
            )
        except Exception as exc:
            return dict(row, error="Judge failed: %s" % exc)
        return dict(row, **verdict)

    def run_unit(self, name: str, qid: str) -> None:
        question = self.questions[qid]
        try:
            system = build_system(name, self.output / name / qid, self.o, self.checkout)
            system.prepare()
            if not self.is_done(name, qid, "ingest"):
                try:
                    row = self.ingest(name, system, question)
                except Exception as exc:
                    row = {"system": name, "question": qid, "phase": "ingest", "type": question["question_type"],
                           "error": "Ingest failed: %s" % exc}
                self.save_row(row)
                if row["error"]:
                    return
            if not self.is_done(name, qid, "question"):
                row = self.ask(name, system, question)
                self.save_row(row)
                if row["error"]:
                    return
            if not self.is_done(name, qid, "judge"):
                ans = self.latest[(name, qid, "question")].get("answer") or ""
                row = self.score(name, question, ans)
                self.save_row(row)
        except Exception as exc:
            self.log("[%s] %s · harness error: %s" % (name, qid, exc))

    def run(self) -> int:
        err = forbidden_output(self.output)
        if err:
            self.log(err)
            return 2
        unknown = [n for n in self.o.systems if n not in SYSTEM_NAMES]
        if unknown:
            self.log("Unknown systems: %s. Available: %s." % (", ".join(unknown), ", ".join(SYSTEM_NAMES)))
            return 2
        if not os.environ.get("ANTHROPIC_API_KEY"):
            self.log("Missing ANTHROPIC_API_KEY in environment.")
            return 2
        if any(n in ("graphiti", "mem0") for n in self.o.systems) and self.o.key_cmd is None:
            self.o.key_cmd = shlex.split(os.environ.get("MEMBOARD_BENCH_KEY_CMD", "")) or ["env"]
        self.output.mkdir(parents=True, exist_ok=True)
        if "memboard" in self.o.systems:
            self.checkout = Path(self.o.version).expanduser().resolve() if self.o.version else memboard_snapshot()
        ids = self.selected_ids()
        self.load_questions(ids)
        self.load_done()
        (self.output / RUN_META).write_text(json.dumps({
            "systems": list(self.o.systems), "questions": ids, "model": self.o.model,
            "capture_model": self.o.capture_model, "file_model": self.o.file_model,
            "judge_model": self.o.judge_model, "memboard_version": str(self.checkout) if self.checkout else None,
            "data": str(self.o.data), "started": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        units = [(n, i) for i in ids for n in self.o.systems]
        pending = [u for u in units if not self.is_done(u[0], u[1], "judge")]
        with ThreadPoolExecutor(max_workers=max(1, self.o.parallel)) as pool:
            for fut in [pool.submit(self.run_unit, n, i) for n, i in pending]:
                fut.result()
        return 0

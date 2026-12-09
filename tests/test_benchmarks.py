"""Full unit test suite for the benchmark harness without invoking real LLMs or touching host config.

Uses fake executables in temporary directories to verify case loading/validation, deterministic judge,
step ordering, system isolation, resuming interrupted runs, error handling, report generation & re-judging,
Memboard launcher/hook integration, and competitor wrappers (Graphiti, Mem0, Letta).
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from benchmarks import case as case_mod, judge
from benchmarks.report import REPORT, SUMMARY, generate_report, summarize
from benchmarks.runner import RESULTS, Options, Runner, forbidden_output
from benchmarks.systems import Memboard, build_systems
from memboard import plug

REPO = Path(__file__).resolve().parent.parent

FAKE_CLAUDE = r'''
import json, os, re, sys
args = sys.argv[1:]
def flag(name):
    return args[args.index(name) + 1] if name in args else None
log_file = os.environ.get("BENCH_FAKE_LOG")
calls = 0
if log_file:
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"args": args, "cwd": os.getcwd()}, ensure_ascii=False) + "\n")
    with open(log_file, encoding="utf-8") as fh:
        calls = len(fh.read().splitlines())
msg = flag("-p") or ""
cut = os.environ.get("BENCH_FAKE_CUT")
if cut and calls > int(cut):
    sys.stderr.write("connection dropped\n")
    sys.exit(3)
if "FAIL_NOW" in msg:
    print(json.dumps({"result": "simulated error", "is_error": True, "num_turns": 1}))
    sys.exit(1)
prompt_txt = flag("--append-system-prompt") or ""
found = re.search(r"`([^`]*MEMORY\.md)`", prompt_txt)
memory = found.group(1) if found else None
if "NO LO SÉ" in msg:
    if memory and os.path.isfile(memory):
        answer = open(memory, encoding="utf-8").read().replace("\n", " ")
    else:
        answer = "NO LO SÉ."
else:
    if memory:
        with open(memory, "a", encoding="utf-8") as fh:
            fh.write("\n" + msg + "\n")
    answer = "Done."
print(json.dumps({"result": answer, "is_error": False, "num_turns": 2, "duration_ms": 1500,
                  "total_cost_usd": 0.01, "permission_denials": [],
                  "usage": {"input_tokens": 100, "output_tokens": 20, "cache_creation_input_tokens": 5,
                            "cache_read_input_tokens": 50}}))
'''

MINI_CASES = [
    {"id": "faro-mini", "folder": "clients/faro/web", "files": {"a.txt": "hello\n"},
     "sessions": [{"day": 2, "message": "Change hello to bye in a.txt. Lighthouse color is turquoise-9. "
                                        "Secret is zz-secret-0123456789abcdef."}],
     "questions": [{"id": "color", "kind": "fact", "explicit": False, "message": "What color is the lighthouse?",
                    "accept": ["turquoise-9"], "reject": []},
                   {"id": "height", "kind": "abstain", "explicit": True, "message": "How tall is the lighthouse?",
                    "accept": ["no lo se"], "reject": []}],
     "secrets": ["zz-secret-0123456789abcdef"]},
    {"id": "alba-mini", "folder": "clients/alba", "files": {"b.txt": "one\n"},
     "sessions": [{"day": 1, "message": "The owner of Alba is Roberto Morales."},
                  {"day": 3, "message": "Note: Alba delivery is March 4.", "folder": "clients/alba/other"}],
     "questions": [{"id": "owner", "kind": "fact", "explicit": False, "message": "Who owns Alba?",
                    "accept": ["morales"], "reject": []}],
     "secrets": []},
]


class TestCases(unittest.TestCase):
    def setUp(self):
        self.cases = case_mod.load()

    def test_bundled_cases_load_and_validate_cleanly(self):
        self.assertEqual(case_mod.validate(self.cases), [])
        self.assertGreaterEqual(len(self.cases), 14)
        self.assertLessEqual(len(self.cases), 16)
        ids = [c["id"] for c in self.cases]
        self.assertEqual(len(ids), len(set(ids)))
        qs = [q for c in self.cases for q in c["questions"]]
        self.assertTrue(40 <= len(qs) <= 50)
        self.assertEqual(set(Counter(q["kind"] for q in qs)), set(case_mod.KINDS))
        explicit_count = sum(1 for q in qs if q["explicit"])
        self.assertTrue(abs(2 * explicit_count - len(qs)) <= 6, explicit_count)

    def test_accept_patterns_match_unknown_only_for_abstain(self):
        for c in self.cases:
            for q in c["questions"]:
                self.assertTrue(q["accept"], q["id"])
                self.assertEqual(judge.matches("NO LO SÉ.", q["accept"]), q["kind"] == "abstain",
                                 "%s/%s" % (c["id"], q["id"]))

    def test_secrets_appear_in_case_sessions(self):
        for c in self.cases:
            for secret in c.get("secrets", []):
                self.assertTrue(any(secret in s["message"] for s in c["sessions"]), secret)
        self.assertGreaterEqual(sum(len(c.get("secrets", [])) for c in self.cases), 3)

    def test_case_folders_are_unique(self):
        folders = [c["folder"] for c in self.cases]
        self.assertEqual(len(folders), len(set(folders)))

    def test_validate_reports_malformed_cases(self):
        bad = json.loads(json.dumps(MINI_CASES[0]))
        bad["questions"][0]["accept"] = ["(unclosed"]
        bad["questions"][1]["accept"] = ["none"]
        bad["questions"].append({"id": "x", "kind": "fact", "explicit": False, "message": "?", "accept": ["se"]})
        text = "\n".join(case_mod.validate([bad, bad]))
        self.assertIn("failed to compile", text)
        self.assertIn("abstain question must accept", text)
        self.assertIn("non-abstain question must not accept", text)
        self.assertIn("Duplicate case id", text)


class TestJudge(unittest.TestCase):
    def test_normalize_accents_case_and_spaces(self):
        self.assertEqual(judge.normalize("  Ñuble   y   CÓNDOR\n"), "nuble y condor")
        self.assertEqual(judge.normalize(None), "")

    def test_accept_and_reject_patterns(self):
        self.assertTrue(judge.judge("In Cine Pacífico (formerly Teatro Cóndor).", ["pacifico"],
                                    ["^\\W*(in )?teatro condor"]))
        self.assertFalse(judge.judge("In Teatro Cóndor.", ["pacifico", "condor"],
                                     ["^\\W*(in )?teatro condor"]))
        self.assertTrue(judge.judge("NO LO SÉ.", ["no lo se"]))
        self.assertTrue(judge.judge("Tres Lomas Pacífico", ["PACÍFICO"]))
        self.assertFalse(judge.judge("", ["."]))
        self.assertFalse(judge.judge("Lager 4.8%", ["4.8 degrees"], ["%"]))


class TestStepOrder(unittest.TestCase):
    def test_sessions_sorted_by_day_then_case(self):
        steps = case_mod.sessions(MINI_CASES)
        self.assertEqual([(s.case, s.id, s.day) for s in steps],
                         [("alba-mini", "s1", 1), ("faro-mini", "s1", 2), ("alba-mini", "s2", 3)])
        self.assertEqual(steps[2].folder, "clients/alba/other")

    def test_questions_append_abstain_tail(self):
        steps = case_mod.questions(MINI_CASES)
        self.assertEqual([s.id for s in steps], ["color", "height", "owner"])
        self.assertTrue(steps[0].message.endswith("responde exactamente: NO LO SÉ."))
        self.assertEqual(steps[0].kind, "fact")


class BenchBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.claude = self.root / "fake" / "claude"
        self.claude.parent.mkdir()
        self.claude.write_text("#!%s\n%s" % (sys.executable, FAKE_CLAUDE), encoding="utf-8")
        if os.name != "nt":
            self.claude.chmod(self.claude.stat().st_mode | stat.S_IXUSR)
        self.cases_dir = self.root / "cases"
        self.cases_dir.mkdir()
        for c in MINI_CASES:
            (self.cases_dir / (c["id"] + ".json")).write_text(json.dumps(c, ensure_ascii=False), encoding="utf-8")
        self.log_path = self.root / "log.jsonl"
        self.messages = []
        p = mock.patch.dict(os.environ, {"BENCH_FAKE_LOG": str(self.log_path)})
        p.start()
        self.addCleanup(p.stop)

    def run_bench(self, output: Path, systems, versions=(), **extra) -> int:
        opts = Options(
            output=output, systems=list(systems), versions=[Path(v) for v in versions],
            cases_dir=self.cases_dir, claude=str(self.claude), timeout=30, parallel=2, **extra,
        )
        return Runner(opts, log=self.messages.append).run()

    def calls(self):
        if not self.log_path.is_file():
            return []
        return [json.loads(ln) for ln in self.log_path.read_text(encoding="utf-8").splitlines()]

    def rows(self, output: Path):
        return [json.loads(ln) for ln in (output / RESULTS).read_text(encoding="utf-8").splitlines()]


@unittest.skipIf(os.name == "nt", "shebang fake agent scripts require POSIX")
class TestRunner(BenchBase):
    def test_system_arguments_and_isolation(self):
        out = self.root / "run"
        self.assertEqual(self.run_bench(out, ["no-memory", "single-file", "native"]), 0)
        by_sys = {}
        for call in self.calls():
            sys_name = Path(call["cwd"]).relative_to(out).parts[0]
            by_sys.setdefault(sys_name, []).append(call)
        self.assertEqual(sorted(by_sys), ["native", "no-memory", "single-file"])
        for sys_name, call_list in by_sys.items():
            self.assertEqual(len(call_list), 6)
            for call in call_list:
                args = call["args"]
                self.assertEqual(args[args.index("--setting-sources") + 1], "")
                for flag in ("--strict-mcp-config", "--no-session-persistence"):
                    self.assertIn(flag, args)
                self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
                self.assertEqual(args[args.index("--output-format") + 1], "json")
                self.assertEqual(args[args.index("--model") + 1], "claude-sonnet-5-5")
                self.assertEqual(args[args.index("--tools") + 1], "Bash,Read,Write,Edit,Glob,Grep")
                self.assertNotIn("--mcp-config", args)
                self.assertNotIn("--max-budget-usd", args)
                settings = json.loads(args[args.index("--settings") + 1])
                denied = settings["permissions"]["deny"]
                self.assertIn("Read(/%s/*/raw/**)" % out, denied)
                for other in [s for s in by_sys if s != sys_name]:
                    self.assertIn("Read(/%s/%s/**)" % (out, other), denied)
                self.assertTrue(str(call["cwd"]).startswith(str(out / sys_name / "disk")))
                if sys_name == "no-memory":
                    self.assertFalse(settings["autoMemoryEnabled"])
                    self.assertNotIn("--append-system-prompt", args)
                    self.assertNotIn("--add-dir", args)
                elif sys_name == "single-file":
                    self.assertFalse(settings["autoMemoryEnabled"])
                    prompt_txt = args[args.index("--append-system-prompt") + 1]
                    self.assertIn(str(out / "single-file" / "memory" / "MEMORY.md"), prompt_txt)
                    self.assertIn("Never store secrets", prompt_txt)
                    self.assertEqual(args[args.index("--add-dir") + 1], str(out / "single-file" / "memory"))
                else:
                    self.assertTrue(settings["autoMemoryEnabled"])
                    self.assertEqual(settings["autoMemoryDirectory"], str(out / "native" / "native-memory"))
                    self.assertEqual(args[args.index("--add-dir") + 1], str(out / "native" / "native-memory"))
        cwds = [c["cwd"] for c in by_sys["single-file"]]
        self.assertEqual(cwds[:3], [str(out / "single-file" / "disk" / p) for p in
                                    ("clients/alba", "clients/faro/web", "clients/alba/other")])
        self.assertEqual((out / "single-file" / "disk" / "clients/faro/web/a.txt").read_text(encoding="utf-8"), "hello\n")

    def test_single_file_passes_while_no_memory_misses(self):
        out = self.root / "run"
        self.run_bench(out, ["no-memory", "single-file"], max_usd=0.5)
        rows = {(r["system"], r["id"]): r for r in self.rows(out) if r["phase"] == "question"}
        self.assertTrue(rows[("single-file", "color")]["correct"])
        self.assertTrue(rows[("single-file", "owner")]["correct"])
        self.assertFalse(rows[("no-memory", "color")]["correct"])
        self.assertTrue(rows[("no-memory", "height")]["correct"])
        row = rows[("single-file", "color")]
        self.assertEqual(row["tokens"], {"input": 100, "output": 20, "cache_write": 5, "cache_read": 50})
        self.assertEqual((row["cost"], row["turns"], row["duration"], row["error"]), (0.01, 2, 1.5, None))
        self.assertEqual(row["kind"], "fact")
        self.assertFalse(row["explicit"])
        self.assertTrue((out / "single-file" / "raw" / "faro-mini--question--color.json").is_file())
        self.assertIn("turquoise-9", (out / "single-file" / "dump.txt").read_text(encoding="utf-8"))
        args = self.calls()[0]["args"]
        self.assertEqual(args[args.index("--max-budget-usd") + 1], "0.5")
        self.assertTrue(any("session faro-mini/s1 · done" in m for m in self.messages))

    def test_resume_interrupted_run_skips_completed_steps(self):
        out = self.root / "run"
        with mock.patch.dict(os.environ, {"BENCH_FAKE_CUT": "2"}):
            self.assertEqual(self.run_bench(out, ["single-file"]), 0)
        first = self.rows(out)
        self.assertEqual(len(first), 6)
        self.assertEqual(sum(1 for r in first if r["error"]), 4)
        self.assertIn("exit 3", [r for r in first if r["error"]][0]["error"])
        self.log_path.unlink()
        self.assertEqual(self.run_bench(out, ["single-file"]), 0)
        self.assertEqual(len(self.calls()), 4)
        final = {(r["case"], r["phase"], r["id"]): r for r in self.rows(out)}
        self.assertEqual(len(final), 6)
        self.assertFalse(any(r["error"] for r in final.values()))
        self.assertIn("Roberto Morales", (out / "single-file" / "memory" / "MEMORY.md").read_text(encoding="utf-8"))
        self.log_path.unlink()
        self.run_bench(out, ["single-file"])
        self.assertEqual(self.calls(), [])

    def test_single_step_error_does_not_abort_run(self):
        broken = json.loads(json.dumps(MINI_CASES[1]))
        broken["sessions"][0]["message"] = "FAIL_NOW on purpose."
        (self.cases_dir / "alba-mini.json").write_text(json.dumps(broken, ensure_ascii=False), encoding="utf-8")
        out = self.root / "run"
        self.assertEqual(self.run_bench(out, ["single-file"]), 0)
        rows = self.rows(out)
        self.assertEqual(len(rows), 6)
        failed = [r for r in rows if r["error"]]
        self.assertEqual([(r["case"], r["id"]) for r in failed], [("alba-mini", "s1")])
        self.assertIn("simulated error", failed[0]["error"])
        self.assertTrue(any(r["correct"] for r in rows if r["id"] == "color"))

    def test_missing_agent_binary_recorded_as_error(self):
        out = self.root / "run"
        opts = Options(output=out, systems=["no-memory"], cases_dir=self.cases_dir,
                       claude=str(self.root / "missing-claude"), timeout=5)
        Runner(opts, log=self.messages.append).run()
        rows = self.rows(out)
        self.assertEqual(len(rows), 6)
        self.assertTrue(all("Could not launch agent" in r["error"] for r in rows))

    def test_refuses_home_or_repo_output(self):
        home = self.root / "home"
        home.mkdir()
        self.assertIsNotNone(forbidden_output(home / "runs" / "one", home=home))
        self.assertIsNotNone(forbidden_output(REPO / "runs", home=home))
        self.assertIsNone(forbidden_output(self.root / "runs", home=home))
        bad_out = Path.home() / "memboard-bench-should-not-create"
        self.assertEqual(self.run_bench(bad_out, ["no-memory"]), 2)
        self.assertFalse(bad_out.exists())
        self.assertIn("home directory", self.messages[-1])
        self.assertEqual(self.calls(), [])

    def test_unknown_or_misconfigured_systems_raise(self):
        with self.assertRaises(ValueError):
            build_systems(["zep"], self.root, [])
        with self.assertRaises(ValueError):
            build_systems(["memboard"], self.root, [])
        with self.assertRaises(ValueError):
            build_systems(["memboard"], self.root, [self.root])


@unittest.skipIf(os.name == "nt", "shebang fake agent scripts require POSIX")
class TestReport(BenchBase):
    def test_report_and_baseline_comparison(self):
        one, two = self.root / "one", self.root / "two"
        self.run_bench(one, ["no-memory", "single-file"])
        self.run_bench(two, ["no-memory"])
        summary = summarize(one)
        self.assertEqual(summary["single-file"]["accuracy"], {"passed": 2, "total": 3, "percent": 66.7})
        self.assertEqual(summary["no-memory"]["accuracy"]["passed"], 1)
        self.assertEqual(summary["single-file"]["by_kind"]["abstain"]["passed"], 0)
        self.assertEqual(summary["single-file"]["implicit"], {"passed": 2, "total": 2, "percent": 100.0})
        self.assertEqual(summary["single-file"]["secrets_leaked"], ["zz-secret-0123456789abcdef"])
        self.assertEqual(summary["no-memory"]["secrets_leaked"], [])
        self.assertEqual(summary["single-file"]["sessions"]["count"], 3)
        self.assertEqual(summary["single-file"]["sessions"]["input_tokens"], 3 * 155)
        self.assertEqual(summary["single-file"]["errors"], 0)
        text = generate_report(one, compare=two)
        self.assertIn("## Accuracy", text)
        self.assertIn("| single-file | 2 / 3 (67%) |", text)
        self.assertIn("## Compared to two", text)
        self.assertIn("| no-memory | 1 / 3 (33%) | 1 / 3 (33%) | +0 pts", text)
        self.assertIn("zz-secre…", text)
        self.assertNotIn("zz-secret-0123456789abcdef", text)
        self.assertEqual((one / REPORT).read_text(encoding="utf-8"), text)
        data = json.loads((one / SUMMARY).read_text(encoding="utf-8"))
        self.assertIn("compared_to", data)

    def test_report_rejudges_against_updated_cases(self):
        out = self.root / "one"
        self.run_bench(out, ["no-memory"])
        fixed = json.loads(json.dumps(MINI_CASES[0]))
        fixed["questions"][0]["accept"] = ["no lo se"]
        fixed["questions"][0]["kind"] = "abstain"
        (self.cases_dir / "faro-mini.json").write_text(json.dumps(fixed, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(summarize(out)["no-memory"]["accuracy"]["passed"], 2)

    def test_cli_report_command_prints_markdown(self):
        out = self.root / "one"
        self.run_bench(out, ["single-file"])
        res = subprocess.run(
            [sys.executable, "-m", "benchmarks", "report", str(out)],
            cwd=str(REPO), stdout=subprocess.PIPE, universal_newlines=True,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("# Benchmark report: one", res.stdout)


class TestCaptureAgent(unittest.TestCase):
    def test_capture_agent_template_is_valid_python(self):
        from benchmarks import systems
        code = systems.CAPTURE_AGENT % {"claude": "claude", "model": "claude-haiku-5-5", "log_path": "/tmp/x.jsonl"}
        compile(code, "capture-agent", "exec")


@unittest.skipIf(os.name == "nt", "shebang fake agent scripts require POSIX")
class TestMemboardSystem(BenchBase):
    def test_prepares_launcher_memory_and_hook(self):
        sys_mb = Memboard(self.root / "run" / "x", REPO)
        self.assertEqual(sys_mb.name, "memboard@%s" % REPO.name)
        sys_mb.prepare()
        launcher = sys_mb.launcher
        self.assertTrue(os.access(str(launcher), os.X_OK))
        script = launcher.read_text(encoding="utf-8")
        for line in (
            "XDG_CONFIG_HOME=%s" % (sys_mb.folder / "config"),
            "MEMBOARD_MEMORY=%s" % sys_mb.memory,
            "MEMBOARD_COMMAND=memboard",
            "PYTHONDONTWRITEBYTECODE=1",
            '-m memboard "$@"',
        ):
            self.assertIn(line, script.replace("'", ""))
        self.assertIn("PYTHONPATH=%s" % REPO, script.replace("'", ""))
        self.assertTrue((sys_mb.memory / "MEMORY.md").is_file())
        self.assertTrue((sys_mb.memory / "pages").is_dir())
        sys_mb.prepare()
        setup = sys_mb.setup()
        self.assertEqual(setup.prompt, plug.block(str(sys_mb.memory), "memboard"))
        self.assertTrue(setup.env["PATH"].startswith(str(launcher.parent)))
        self.assertEqual(setup.tools[0], "Bash")
        self.assertEqual(setup.allowed_tools[0], "Bash(memboard:*)")
        self.assertEqual(setup.dirs, [str(sys_mb.memory)])
        self.assertFalse(setup.settings["autoMemoryEnabled"])
        hk = setup.settings["hooks"]["SessionStart"][0]["hooks"][0]
        self.assertEqual(hk["type"], "command")
        self.assertTrue(hk["command"].endswith("resume --hook --agent claude-code"))
        work = self.root / "work"
        work.mkdir()
        res = subprocess.run(hk["command"], shell=True, cwd=str(work), stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = subprocess.run(
            [str(launcher), "note", "faro", "--author", "claude-code", "--summary", "The lighthouse"],
            cwd=str(work), input="# Lighthouse\n\nColor is turquoise-9.\n",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
        )
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn("turquoise-9", (sys_mb.memory / "pages" / "faro.md").read_text(encoding="utf-8"))
        self.assertIn("turquoise-9", sys_mb.dump())

    def test_runs_memboard_with_fake_agent(self):
        out = self.root / "run"
        self.assertEqual(self.run_bench(out, ["memboard"], versions=[REPO]), 0)
        name = "memboard@%s" % REPO.name
        calls = self.calls()
        self.assertEqual(len(calls), 6)
        args = calls[0]["args"]
        self.assertEqual(args[args.index("--tools") + 1], "Bash,Read,Write,Edit,Glob,Grep")
        self.assertIn("Bash(memboard:*)", args)
        self.assertIn(plug.START_MARKER, args[args.index("--append-system-prompt") + 1])
        rows = self.rows(out)
        self.assertEqual({r["system"] for r in rows}, {name})
        self.assertTrue((out / name / "dump.txt").is_file())


FAKE_KEY = "sk-ant-fake-0123456789abcdefghijklmnop"

FAKE_SECRET_WRAPPER = r'''
import os, sys
os.environ["ANTHROPIC_API_KEY"] = %r
args = sys.argv[1:]
if args and args[0] == "--":
    args = args[1:]
os.execvp(args[0], args)
''' % FAKE_KEY

FAKE_PYTHON = r'''
import os, sys
if "--dump" in sys.argv:
    print("dumped by " + os.path.basename(sys.argv[4]) + ": turquoise-9")
    print("with key" if os.environ.get("ANTHROPIC_API_KEY") else "without key")
'''

FAKE_LETTA = r'''
import json, os, sys
args = sys.argv[1:]
def flag(name):
    return args[args.index(name) + 1] if name in args else None
with open(os.environ["BENCH_FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": args, "cwd": os.getcwd(), "home": os.environ.get("HOME"),
                         "backend": os.environ.get("LETTA_LOCAL_BACKEND_DIR"),
                         "telemetry": os.environ.get("LETTA_CODE_TELEM"),
                         "has_key": os.environ.get("ANTHROPIC_API_KEY") == %r}) + "\n")
agent = flag("--agent") or "agent-local-fake"
memory = os.path.join(os.environ["LETTA_LOCAL_BACKEND_DIR"], "memfs", agent, "memory", "MEMORY.md")
os.makedirs(os.path.dirname(memory), exist_ok=True)
msg = flag("-p") or ""
if "NO LO SÉ" in msg:
    ans = open(memory, encoding="utf-8").read().replace("\n", " ") if os.path.isfile(memory) else "NO LO SÉ."
else:
    with open(memory, "a", encoding="utf-8") as fh:
        fh.write(msg + "\n")
    ans = "Done."
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 2000, "num_turns": 1,
                  "result": ans, "agent_id": agent, "conversation_id": "local-conv-1",
                  "usage": {"prompt_tokens": 1000, "completion_tokens": 200, "cached_input_tokens": 30000,
                            "cache_write_tokens": 4000, "total_tokens": 35200}}, indent=2))
''' % FAKE_KEY


@unittest.skipIf(os.name == "nt", "shebang fake competitor scripts require POSIX")
class TestCompetitors(BenchBase):
    def setUp(self):
        super().setUp()
        from benchmarks import systems
        self.competitors = self.root / "competitors"
        self.wrapper = self.root / "fake" / "key-wrap"
        programs = [
            (self.wrapper, FAKE_SECRET_WRAPPER),
            (self.competitors / "letta" / "node_modules" / ".bin" / "letta", FAKE_LETTA),
        ]
        programs += [(self.competitors / name / ".venv" / "bin" / "python", FAKE_PYTHON)
                     for name in ("graphiti", "mem0")]
        for path, code in programs:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!%s\n%s" % (sys.executable, code), encoding="utf-8")
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        p1 = mock.patch.object(systems, "COMPETITORS_DIR", self.competitors)
        p2 = mock.patch.dict(os.environ, {"MEMBOARD_BENCH_KEY_CMD": "%s --" % self.wrapper})
        p1.start()
        p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)

    def _files_containing(self, folder: Path, needle: str):
        return [str(p) for p in folder.rglob("*") if p.is_file() and needle in p.read_text(encoding="utf-8", errors="replace")]

    def test_graphiti_and_mem0_wire_mcp_with_external_key_wrapper(self):
        out = self.root / "run"
        self.assertEqual(self.run_bench(out, ["graphiti", "mem0"]), 0)
        calls = self.calls()
        self.assertEqual(len(calls), 12)
        expected_tools = {
            "graphiti": ["add_memory", "search_memory_facts", "search_nodes", "get_episodes"],
            "mem0": ["add_memory", "search_memories", "get_memories"],
        }
        for call in calls:
            args = call["args"]
            sys_name = Path(call["cwd"]).relative_to(out).parts[0]
            self.assertIn("--strict-mcp-config", args)
            self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
            self.assertEqual(json.loads(args[args.index("--settings") + 1])["autoMemoryEnabled"], False)
            prompt_txt = args[args.index("--append-system-prompt") + 1]
            self.assertIn("Never store secrets", prompt_txt)
            self.assertIn("add_memory", prompt_txt)
            for tool in expected_tools[sys_name]:
                self.assertIn("mcp__%s__%s" % (sys_name, tool), args)
            mcp_path = Path(args[args.index("--mcp-config") + 1])
            self.assertEqual(mcp_path, out / sys_name / "mcp.json")
            srv = json.loads(mcp_path.read_text(encoding="utf-8"))["mcpServers"][sys_name]
            cmd = [srv["command"]] + srv["args"]
            self.assertEqual(cmd[:2], [str(self.wrapper), "--"])
            self.assertEqual(cmd[2], str(self.competitors / sys_name / ".venv" / "bin" / "python"))
            self.assertTrue(cmd[6].endswith("benchmarks/competitors/%s_server.py" % sys_name))
            for opt, val in (("--data", out / sys_name / "memory"), ("--models", self.competitors / "models"),
                             ("--costs", out / sys_name / "memory-costs.jsonl")):
                self.assertEqual(cmd[cmd.index(opt) + 1], str(val))
            self.assertNotIn("env", srv)
        for sys_name in ("graphiti", "mem0"):
            dumped = (out / sys_name / "dump.txt").read_text(encoding="utf-8")
            self.assertIn("%s_server.py: turquoise-9" % sys_name, dumped)
            self.assertIn("without key", dumped)
        self.assertEqual(self._files_containing(out, FAKE_KEY), [])
        self.assertFalse(any(FAKE_KEY in a for c in calls for a in c["args"]))

    def test_extra_memory_cost_included_in_report(self):
        out = self.root / "run"
        self.run_bench(out, ["mem0"])
        (out / "mem0" / "memory-costs.jsonl").write_text(
            '{"source": "mem0", "cost": 0.25, "estimated": true}\n{"source": "mem0", "cost": 0.5}\n',
            encoding="utf-8",
        )
        summary = summarize(out)["mem0"]
        self.assertEqual(summary["extra_memory_cost"], 0.75)
        self.assertEqual(summary["total_cost"], round(6 * 0.01 + 0.75, 4))

    def test_missing_key_wrapper_or_venv_skips_system_cleanly(self):
        out = self.root / "run"
        with mock.patch.dict(os.environ, {"MEMBOARD_BENCH_KEY_CMD": ""}):
            self.assertEqual(self.run_bench(out, ["graphiti"]), 0)
        self.assertTrue(any("Missing Anthropic API key wrapper" in m for m in self.messages))
        (self.competitors / "mem0" / ".venv" / "bin" / "python").unlink()
        self.run_bench(out, ["mem0"])
        self.assertTrue(any("Competitor not installed" in m for m in self.messages))
        self.assertEqual(self.calls(), [])

    def test_letta_runs_with_isolated_home_and_list_pricing(self):
        from benchmarks.competitors import pricing
        out = self.root / "run"
        self.assertEqual(self.run_bench(out, ["letta"]), 0)
        calls = self.calls()
        self.assertEqual(len(calls), 6)
        first = calls[0]["args"]
        self.assertEqual(first[:3], ["--backend", "local", "--new-agent"])
        self.assertEqual(first[first.index("-m") + 1], "anthropic/claude-sonnet-5-5")
        for call in calls[1:]:
            args = call["args"]
            self.assertEqual(args[:5], ["--backend", "local", "--agent", "agent-local-fake", "--new"])
            self.assertNotIn("--new-agent", args)
        for call in calls:
            args = call["args"]
            self.assertEqual(args[args.index("--output-format") + 1], "json")
            self.assertNotIn("--append-system-prompt", args)
            self.assertEqual(call["home"], str(out / "letta" / "letta-home"))
            self.assertEqual(call["backend"], str(out / "letta" / "letta-backend"))
            self.assertEqual(call["telemetry"], "0")
            self.assertTrue(call["has_key"])
            self.assertFalse(any(FAKE_KEY in a for a in args))
            self.assertTrue(call["cwd"].startswith(str(out / "letta" / "disk")))
        self.assertEqual(json.loads((out / "letta" / "agent.json").read_text(encoding="utf-8"))["agent"], "agent-local-fake")
        rows = {(r["phase"], r["id"]): r for r in self.rows(out)}
        self.assertTrue(rows[("question", "color")]["correct"])
        self.assertTrue(rows[("question", "owner")]["correct"])
        row = rows[("question", "color")]
        self.assertEqual(row["tokens"], {"input": 1000, "output": 200, "cache_write": 4000, "cache_read": 30000})
        self.assertAlmostEqual(row["cost"], pricing.cost("claude-sonnet-5-5", 1000, 200, 4000, 30000), places=6)
        self.assertAlmostEqual(row["cost"], (1000 * 2 + 200 * 10 + 4000 * 2.5 + 30000 * 0.1) / 1e6, places=6)
        self.assertIn("list pricing for claude-sonnet-5-5", row["cost_note"])
        self.assertIn("turquoise-9", (out / "letta" / "dump.txt").read_text(encoding="utf-8"))
        text = generate_report(out)
        self.assertIn("letta: estimated from tokens (list pricing for claude-sonnet-5-5", text)
        self.assertEqual(self._files_containing(out, FAKE_KEY), [])
        # Resume reuses existing agent
        self.log_path.unlink()
        (out / RESULTS).write_text("", encoding="utf-8")
        self.run_bench(out, ["letta"])
        self.assertEqual(self.calls()[0]["args"][2:4], ["--agent", "agent-local-fake"])

    def test_letta_error_output_does_not_save_agent_id(self):
        from benchmarks.systems import Letta
        sys_l = Letta(self.root / "x", key_cmd=["env"])
        self.assertIn("unreadable output", sys_l.parse_output("garbage", "crashed", 1, 2.0)["error"])
        bad = sys_l.parse_output(json.dumps({"is_error": True, "result": "quota exceeded"}), "", 1, 2.0)
        self.assertIn("quota exceeded", bad["error"])
        self.assertFalse((self.root / "x" / "agent.json").exists())


if __name__ == "__main__":
    unittest.main()

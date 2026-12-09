"""Full unit test suite for LongMemEval modules without network calls or live models."""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benchmarks.longmemeval import SUBSET, data as data_mod, judge
from benchmarks.longmemeval.report import REPORT, generate_report, summarize
from benchmarks.longmemeval.runner import RESULTS, LMEOptions, LMERunner

REPO = Path(__file__).resolve().parent.parent

FAKE_CLAUDE = r'''
import json, os, sys
args = sys.argv[1:]
log_file = os.environ.get("LME_FAKE_LOG")
stdin_txt = "" if "-p" in args and args.index("-p") + 1 < len(args) and not args[args.index("-p") + 1].startswith("--") else sys.stdin.read()
msg = args[args.index("-p") + 1] if not stdin_txt else stdin_txt
if log_file:
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"args": args, "stdin": stdin_txt[:200], "cwd": os.getcwd()}) + "\n")
if "worth remembering" in msg.lower() or ("remember" in msg.lower() and "handoff" in msg.lower()):
    ans = json.dumps({"remember": [], "handoff": ""})
elif "Today is" in msg:
    ans = "Business Administration" if "Business" in msg or "degree" in msg else "I do not know."
else:
    ans = "ok"
print(json.dumps({"result": ans, "is_error": False, "num_turns": 1, "duration_ms": 900,
                  "total_cost_usd": 0.002, "permission_denials": [],
                  "usage": {"input_tokens": 100, "output_tokens": 10}}))
'''


def sample_question(qid, qtype, text="What degree did I graduate with?", answer="Business Administration"):
    return {
        "question_id": qid,
        "question_type": qtype,
        "question": text,
        "question_date": "2023/05/30 (Tue) 23:40",
        "answer": answer,
        "answer_session_ids": ["s2"],
        "haystack_dates": ["2023/05/21 (Sun) 09:27", "2023/05/20 (Sat) 02:21"],
        "haystack_session_ids": ["s2", "s1"],
        "haystack_sessions": [
            [{"role": "user", "content": "I graduated with a degree in Business Administration.", "has_answer": True},
             {"role": "assistant", "content": "Congratulations!"}],
            [{"role": "user", "content": "How do I bake bread?"}, {"role": "assistant", "content": "Flour."}],
        ],
    }


class TestData(unittest.TestCase):
    def test_parse_longmemeval_date(self):
        self.assertEqual(data_mod.parse_date("2023/05/20 (Sat) 02:21").isoformat(), "2023-05-20T02:21:00")
        with self.assertRaises(ValueError):
            data_mod.parse_date("yesterday")

    def test_stratified_subset_deterministic_with_abstentions(self):
        questions = []
        for qtype in data_mod.TYPES:
            for n in range(20):
                questions.append({"question_id": "%s-%02d" % (qtype, n), "question_type": qtype})
            if qtype != "single-session-preference":
                for n in range(3):
                    questions.append({"question_id": "%s-%02d_abs" % (qtype, n), "question_type": qtype})
        ids = data_mod.build_subset(questions)
        self.assertEqual(ids, data_mod.build_subset(questions))
        self.assertEqual(len(ids), 48)
        self.assertEqual(len(set(ids)), 48)
        types = {q["question_id"]: q["question_type"] for q in questions}
        for qtype in data_mod.TYPES:
            self.assertEqual(sum(1 for i in ids if types[i] == qtype), 8)
        self.assertEqual(sum(1 for i in ids if data_mod.is_abstention(i)), 6)
        self.assertEqual({types[i] for i in ids[:6]}, set(data_mod.TYPES))

    def test_repo_subset_file_matches_spec(self):
        saved = json.loads(SUBSET.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["ids"]), 48)
        self.assertEqual(len(set(saved["ids"])), 48)
        abs_count = saved.get("abstention", saved.get("abstencion"))
        by_type = saved.get("by_type", saved.get("por_tipo"))
        self.assertEqual(abs_count, 6)
        self.assertEqual(sorted(by_type.values()), [8] * 6)

    def test_sessions_sorted_and_claude_jsonl_preserves_timestamps(self):
        sess = data_mod.sessions(sample_question("q1", "single-session-user"))
        self.assertEqual([s["id"] for s in sess], ["s1", "s2"])
        self.assertNotIn("has_answer", sess[1]["messages"][0])
        lines = [json.loads(ln) for ln in data_mod.claude_jsonl(sess[1], "/tmp/disk").splitlines()]
        self.assertEqual([ln["type"] for ln in lines], ["user", "assistant"])
        self.assertEqual(lines[0]["timestamp"], "2023-05-21T09:27:00")
        self.assertEqual(lines[1]["timestamp"], "2023-05-21T09:27:20")
        self.assertEqual(lines[0]["cwd"], "/tmp/disk")
        self.assertEqual(lines[1]["message"]["content"], [{"type": "text", "text": "Congratulations!"}])

    def test_capture_reads_conversation_timestamp(self):
        from memboard import capture
        sess = data_mod.sessions(sample_question("q1", "single-session-user"))[1]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            path.write_text(data_mod.claude_jsonl(sess, tmp), encoding="utf-8")
            loaded = capture.from_file(path)
        self.assertEqual(loaded.start, "2023-05-21 09:27:00")
        self.assertIn("Business Administration", loaded.messages[0].text)

    def test_prompt_message_and_haystack_order(self):
        q = sample_question("q1", "single-session-user")
        self.assertEqual(data_mod.prompt_message(q), "What degree did I graduate with?\n\nToday is 2023/05/30 (Tue) 23:40.")
        text = data_mod.haystack(q)
        self.assertLess(text.index("2023/05/20"), text.index("2023/05/21"))
        self.assertIn("user: I graduated with a degree in Business Administration.", text)


class TestJudge(unittest.TestCase):
    def test_official_judge_prompts(self):
        self.assertIn("off-by-one", judge.prompt("temporal-reasoning", "q", "a", "r"))
        self.assertIn("Rubric: a", judge.prompt("single-session-preference", "q", "a", "r"))
        self.assertIn("updated answer", judge.prompt("knowledge-update", "q", "a", "r"))
        self.assertIn("unanswerable", judge.prompt("multi-session", "q", "a", "r", abstention=True))
        for qtype in data_mod.TYPES:
            self.assertTrue(judge.prompt(qtype, "q", "a", "r").endswith("Answer yes or no only."))

    def test_judge_with_fake_api(self):
        calls = []

        def fake_call(model, text, max_tokens=0, temperature=None):
            calls.append((model, max_tokens, temperature))
            return {"text": "Yes." if "Business" in text.split("Model Response:")[1] else "no",
                    "tokens": {"input": 50, "output": 1, "cache_write": 0, "cache_read": 0}, "cost": 0.0001}

        good = judge.judge("single-session-user", "q", "Business Administration", "Business Administration", caller=fake_call)
        bad = judge.judge("single-session-user", "q", "Business Administration", "Arts", caller=fake_call)
        self.assertTrue(good["correct"])
        self.assertFalse(bad["correct"])
        self.assertEqual(calls[0], ("claude-sonnet-5-5", 10, 0))

    def test_call_api_without_key_raises(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                judge.call_api("claude-haiku-5-5", "hello")


@unittest.skipIf(os.name == "nt", "shebang fake agent scripts require POSIX")
class TestLMERunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.claude = self.root / "fake" / "claude"
        self.claude.parent.mkdir()
        self.claude.write_text("#!%s\n%s" % (sys.executable, FAKE_CLAUDE), encoding="utf-8")
        self.claude.chmod(self.claude.stat().st_mode | stat.S_IXUSR)
        self.data_file = self.root / "data" / "lme.json"
        self.data_file.parent.mkdir()
        self.data_file.write_text(json.dumps([
            sample_question("q1", "single-session-user"),
            sample_question("q2_abs", "multi-session", "What is my cat's name?", "Not stated"),
        ]), encoding="utf-8")
        self.log_path = self.root / "log.jsonl"
        p = mock.patch.dict(os.environ, {"LME_FAKE_LOG": str(self.log_path), "ANTHROPIC_API_KEY": "fake-test-key"})
        p.start()
        self.addCleanup(p.stop)
        self.messages = []
        self.api_calls = []

    def fake_api(self, model, text, max_tokens=0, temperature=None):
        self.api_calls.append(model)
        if "Model Response:" in text:
            resp = text.split("Model Response:")[1]
            verdict = "yes" if ("Business" in resp or "I do not know" in resp) else "no"
        else:
            verdict = "- Graduated in Business Administration." if "Business" in text else "NONE"
        return {"text": verdict, "tokens": {"input": 100, "output": 5, "cache_write": 0, "cache_read": 0}, "cost": 0.001}

    def run_lme(self, out, systems, **extra):
        opts = LMEOptions(
            output=out, systems=list(systems), data=self.data_file, ids=["q1", "q2_abs"], parallel=2,
            claude=str(self.claude), timeout=60, version=REPO, **extra,
        )
        return LMERunner(opts, log=self.messages.append, caller=self.fake_api).run()

    def rows(self, out):
        return [json.loads(ln) for ln in (out / RESULTS).read_text(encoding="utf-8").splitlines()]

    def test_single_file_and_full_context_end_to_end_and_resume(self):
        out = self.root / "run"
        self.assertEqual(self.run_lme(out, ["single-file", "full-context"]), 0, self.messages)
        rows = self.rows(out)
        self.assertEqual(len([r for r in rows if r["phase"] == "judge"]), 4, self.messages)
        self.assertFalse([r for r in rows if r.get("error")], rows)
        notes = (out / "single-file" / "q1" / "memory" / "NOTES.md").read_text(encoding="utf-8")
        self.assertIn("## Conversation on 2023/05/21 (Sun) 09:27", notes)
        self.assertIn("Business Administration", notes)
        self.assertNotIn("NONE", notes)
        calls = [json.loads(ln) for ln in self.log_path.read_text(encoding="utf-8").splitlines()]
        full_ctx = [c for c in calls if c["stdin"]]
        self.assertEqual(len(full_ctx), 2)
        self.assertEqual(full_ctx[0]["args"][full_ctx[0]["args"].index("--tools") + 1], "")
        with_mem = [c for c in calls if not c["stdin"]]
        settings = json.loads(with_mem[0]["args"][with_mem[0]["args"].index("--settings") + 1])
        denied = " ".join(settings["permissions"]["deny"])
        self.assertIn("questions.json", denied)
        self.assertIn(str(self.data_file.parent), denied)
        # Re-running skips already judged units
        before = len(self.api_calls), len(calls)
        self.assertEqual(self.run_lme(out, ["single-file", "full-context"]), 0)
        self.assertEqual((len(self.api_calls), len(self.log_path.read_text(encoding="utf-8").splitlines())), before)

    def test_memboard_captures_each_conversation_with_timestamp(self):
        out = self.root / "run"
        self.assertEqual(self.run_lme(out, ["memboard"]), 0, self.messages)
        rows = self.rows(out)
        self.assertFalse([r for r in rows if r.get("error")], rows)
        ingests = [r for r in rows if r["phase"] == "ingest"]
        self.assertEqual([r["sessions"] for r in ingests], [2, 2])
        qdir = out / "memboard" / "q1"
        self.assertEqual((qdir / "ingested.txt").read_text(encoding="utf-8").split(), ["s1", "s2"])
        self.assertTrue((qdir / "memory" / "MEMORY.md").is_file())
        costs = (qdir / "capture-costs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(costs), 2)
        first = json.loads((qdir / "conversations" / "s1.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(first["timestamp"], "2023-05-20T02:21:00")

    def test_rejects_missing_key_unknown_system_and_home_output(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}):
            self.assertEqual(self.run_lme(self.root / "r1", ["single-file"]), 2)
        self.assertEqual(self.run_lme(self.root / "r2", ["zep"]), 2)
        self.assertEqual(self.run_lme(Path.home() / "memboard-lme-no-create", ["single-file"]), 2)


class TestLMEReport(unittest.TestCase):
    def test_accuracy_by_type_and_cost_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            rows = [
                {"system": "single-file", "question": "q1", "phase": "ingest", "type": "single-session-user",
                 "sessions": 2, "failed": 0, "duration": 10, "error": None},
                {"system": "single-file", "question": "q1", "phase": "question", "type": "single-session-user",
                 "cost": 0.02, "tokens": {"input": 1000, "output": 20}, "duration": 5, "error": None},
                {"system": "single-file", "question": "q1", "phase": "judge", "type": "single-session-user",
                 "correct": True, "cost": 0.001, "error": None},
                {"system": "single-file", "question": "q2_abs", "phase": "question", "type": "multi-session",
                 "cost": 0.02, "tokens": {"input": 1000, "output": 20}, "duration": 5, "error": None},
                {"system": "single-file", "question": "q2_abs", "phase": "judge", "type": "multi-session",
                 "abstention": True, "correct": False, "cost": 0.001, "error": None},
            ]
            (out / RESULTS).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            (out / "single-file" / "q1").mkdir(parents=True)
            (out / "single-file" / "q1" / "memory-costs.jsonl").write_text(
                json.dumps({"cost": 0.5, "input": 3000, "output": 100}) + "\n", encoding="utf-8",
            )
            summary = summarize(out)["single-file"]
            self.assertEqual(summary["accuracy"]["passed"], 1)
            self.assertEqual(summary["accuracy"]["total"], 2)
            self.assertEqual(summary["by_type"]["single-session-user"]["percent"], 100.0)
            self.assertEqual(summary["by_type"]["abstention"]["passed"], 0)
            self.assertEqual(summary["ingest"]["cost"], 0.5)
            self.assertEqual(summary["ingest"]["input_tokens"], 3000)
            self.assertAlmostEqual(summary["total_cost"], 0.542, places=4)
            text = generate_report(out)
            self.assertIn("| single-file | 1 / 2 (50%) |", text)
            self.assertTrue((out / REPORT).is_file())


if __name__ == "__main__":
    unittest.main()

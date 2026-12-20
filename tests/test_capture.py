"""End-to-end tests for end-of-session capture using synthetic transcripts and a mock agent."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from memboard import (
    capture,
    config,
    guard,
    handoff,
    hook,
    page,
    paths,
    proposals,
    sessions,
    start,
)

NOW = datetime(2026, 12, 7, 12, 0, 0)
SECRET = "sk_test_" + "abcdefghijklmnopqrstuvwxyz123"

MOCK_AGENT = r'''
import os, sys
stdin_text = sys.stdin.read()
folder = os.path.dirname(os.path.abspath(sys.argv[1]))
with open(os.path.join(folder, "received.txt"), "a", encoding="utf-8") as f:
    f.write(stdin_text + "\n=====END-OF-ONE=====\n")
with open(os.path.join(folder, "envflag.txt"), "w", encoding="utf-8") as f:
    f.write(os.environ.get("MEMBOARD_CAPTURING", ""))
with open(sys.argv[1], encoding="utf-8") as f:
    sys.stdout.write(f.read())
'''

SPAWNED_WORKER = r'''
import json, sys, time
time.sleep(0.5)
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump(sys.argv[2:], f)
'''


def transcript_line(kind, text, hhmmss, cwd):
    content = text if kind == "user" else [{"type": "text", "text": text}]
    return json.dumps(
        {
            "type": kind,
            "message": {"role": kind, "content": content},
            "timestamp": "2026-12-07T%s.000" % hhmmss,
            "cwd": cwd,
        },
        ensure_ascii=False,
    )


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        for patcher in (
            mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "config")}),
            mock.patch.object(Path, "home", return_value=self.home),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for var in (paths.ENV_VAR, paths.LEGACY_ENV_VAR, "MEMBOARD_COMMAND", "CLAUDE_CONFIG_DIR", capture.ENV_CAPTURING):
            os.environ.pop(var, None)
        self.memory = self.root / "memory"
        start.create_memory(self.memory)
        self.repo = self.home / "Developer" / "shop"
        (self.repo / ".git").mkdir(parents=True)
        self.garden = self.home / "Developer" / "garden"
        self.garden.mkdir(parents=True)
        when = datetime(2026, 12, 1, 9, 0, 0)
        for name, title, summary, body, section in (
            ("how-to-work", "How to work", "Tone and language", "- Short and direct.", "Always read"),
            ("shop", "Shop", "Clothing shop", "- Contact: Peter Smith.\n- Sells kids clothing.", None),
            ("garden", "Garden", "Home garden", "- Water on Tuesdays.", None),
        ):
            written = guard.note(
                self.memory, name, "owner", "# %s\n\n%s\n" % (title, body), summary=summary, section=section, now=when
            )
            self.assertTrue(written.ok, written.message)
        self.sessions_dir = self.root / "sessions"
        self.sessions_dir.mkdir()
        self.agent_dir = self.root / "agent"
        self.agent_dir.mkdir()
        (self.agent_dir / "agent.py").write_text(MOCK_AGENT, encoding="utf-8")
        self.response_file = self.agent_dir / "response.json"

    def write_session(self, name="session.jsonl", lines=None, cwd=None):
        cwd = str(cwd or self.repo)
        lines = (
            lines
            if lines is not None
            else [
                ("user", "<system-reminder>Program injected</system-reminder>Hi, the shop contact is now Ana Perez.", "10:00:00"),
                ("assistant", "Noted, updating code.", "10:00:30"),
                ("user", "Gateway secret is %s, keep it in keychain." % SECRET, "10:05:00"),
                ("assistant", "Done.", "10:05:10"),
            ]
        )
        path = self.sessions_dir / name
        with open(str(path), "a", encoding="utf-8") as fh:
            for kind, text, hhmmss in lines:
                fh.write(transcript_line(kind, text, hhmmss, cwd) + "\n")
        return path

    def load_session(self, path=None):
        found = capture.from_file(path or self.write_session())
        self.assertIsNotNone(found)
        return found

    def page_text(self, name):
        return (self.memory / "pages" / (name + ".md")).read_text(encoding="utf-8")

    def set_agent_response(self, obj):
        text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
        self.response_file.write_text(text, encoding="utf-8")
        ok, msg = config.set_value(
            self.memory, "capture.command", '"%s" "%s" "%s"' % (sys.executable, self.agent_dir / "agent.py", self.response_file)
        )
        self.assertTrue(ok, msg)

    def received_prompts(self):
        path = self.agent_dir / "received.txt"
        if not path.is_file():
            return []
        return [t for t in path.read_text(encoding="utf-8").split("\n=====END-OF-ONE=====\n") if t.strip()]

    def ingest(self, obj, mode="note", sess=None):
        return capture.receive(self.memory, json.dumps(obj, ensure_ascii=False), "capture", sess or self.load_session(), mode=mode, now=NOW)

    def test_capture_author_slug_is_accepted(self):
        self.assertIsNone(guard.check_author_slug("capture"))

    def test_from_file_cleans_and_redacts_secrets(self):
        sess = self.load_session()
        self.assertEqual((sess.agent, sess.project), ("claude-code", str(self.repo)))
        self.assertEqual((sess.start, sess.end), ("2026-12-07 10:00:00", "2026-12-07 10:05:10"))
        joined = " ".join(m.text for m in sess.messages)
        self.assertNotIn("Program injected", joined)
        self.assertNotIn(SECRET, joined)
        self.assertIn("[secret redacted]", joined)
        self.assertIsNone(capture.from_file(self.root / "missing.jsonl"))
        self.assertIsNone(capture.from_file(self.write_session("agent-only.jsonl", [("assistant", "Hi", "09:00:00")])))

    def test_utc_timestamp_converts_to_local_time(self):
        path = self.sessions_dir / "tz.jsonl"
        path.write_text(
            json.dumps({"type": "user", "message": {"content": "Hi"}, "cwd": str(self.repo), "timestamp": "2026-12-07T10:00:00.000Z"})
            + "\n",
            encoding="utf-8",
        )
        expected = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        self.assertEqual(capture.from_file(path).start, expected.strftime("%Y-%m-%d %H:%M:%S"))

    def test_prompt_includes_context_index_and_sandboxed_transcript(self):
        self.write_session("other.jsonl", [("user", "Garden: buy tomato seeds.", "08:00:00")], cwd=self.garden)
        text = capture.prompt(self.memory, self.load_session(), today=NOW.date())
        self.assertIn("ONE conversation", text)
        self.assertIn("Contact: Peter Smith.", text)
        self.assertIn("[[garden]] — Home garden", text)
        self.assertIn("[[how-to-work]] — Tone and language", text)
        self.assertNotIn("Water on Tuesdays", text)
        self.assertNotIn("tomato seeds", text)
        self.assertIn("shop contact is now Ana Perez", text)
        self.assertNotIn("Program injected", text)
        self.assertNotIn(SECRET, text)
        self.assertLess(text.index(sessions.BEGIN_MARKER), text.index("Owner: Hi, the shop contact"))
        self.assertLess(text.index("Owner: Hi, the shop contact"), text.index(sessions.END_MARKER))
        self.assertIn(capture.WARNING, text)
        self.assertIn('"remember"', text)
        self.assertIn('"handoff"', text)
        self.assertIn('{"remember": [], "handoff": ""}', text)
        self.assertIn("secrets", text.lower())

    def three_items(self):
        return {
            "remember": [
                {
                    "certain": True,
                    "title": "Ana Perez is the shop contact",
                    "why": "Owner said: 'the shop contact is now Ana Perez'.",
                    "changes": [{"page": "shop", "replace": "contact", "with": "- Contact: Ana Perez."}],
                },
                {
                    "certain": False,
                    "title": "Might also sell adult clothing",
                    "why": "Inferred from code.",
                    "changes": [{"page": "shop", "append": "- Might also sell adult clothing."}],
                },
                {
                    "certain": True,
                    "title": "Wants even shorter replies",
                    "why": "Owner said: 'shorter replies please'.",
                    "changes": [{"page": "how-to-work", "append": "- Even shorter replies."}],
                },
            ],
            "handoff": "",
        }

    def test_propose_mode_queues_everything_as_proposals(self):
        before = self.page_text("shop")
        res = self.ingest(self.three_items(), mode="propose")
        self.assertEqual((res.noted, len(res.proposed), res.discarded), ([], 3, []))
        self.assertEqual(self.page_text("shop"), before)
        self.assertIn("3 proposals", res.message)
        prop = proposals.get_proposal(self.memory, res.proposed[0])
        self.assertTrue(prop.why.startswith("From 2026-12-07 session in shop:"))
        self.assertEqual(prop.author, "capture")

    def test_default_capture_mode_is_propose(self):
        res = capture.receive(self.memory, json.dumps(self.three_items()), "capture", self.load_session(), now=NOW)
        self.assertEqual(res.noted, [])
        ok, msg = config.set_value(self.memory, "capture.mode", "note")
        self.assertTrue(ok, msg)
        self.assertFalse(config.set_value(self.memory, "capture.mode", "sometimes")[0])
        self.assertEqual(config.get(self.memory, "capture.mode"), "note")
        self.assertEqual(config.get(self.memory, "capture.min_messages"), 1)
        self.assertEqual(config.get(self.memory, "capture.command"), "")

    def test_note_mode_writes_certain_facts_and_proposes_uncertain_or_always_read(self):
        always = self.page_text("how-to-work")
        res = self.ingest(self.three_items())
        self.assertEqual(len(res.noted), 1, res)
        self.assertEqual(len(res.proposed), 2, res)
        shop = self.page_text("shop")
        self.assertIn("- (said on 2026-12-07) Contact: Ana Perez.", shop)
        self.assertIn("## Before", shop)
        self.assertIn("Peter Smith", shop.split("## Before")[1])
        self.assertNotIn("adult clothing", shop)
        self.assertEqual(self.page_text("how-to-work"), always)
        entry = guard.history(self.memory, 1)[0]
        self.assertEqual((entry["id"], entry["author"], entry["requested"]), (res.noted[0], "capture", False))
        self.assertTrue(entry["why"].startswith("From 2026-12-07 session in shop:"))
        titles = {proposals.get_proposal(self.memory, pid).title for pid in res.proposed}
        self.assertEqual(titles, {"Might also sell adult clothing", "Wants even shorter replies"})
        self.assertTrue(guard.undo(self.memory, res.noted[0], "capture").ok)
        self.assertIn("Peter Smith", self.page_text("shop"))

    def test_failed_multi_change_rolls_back_and_falls_back_to_proposal(self):
        before = self.page_text("shop")
        res = self.ingest(
            {
                "remember": [
                    {
                        "certain": True,
                        "title": "Shop has a warehouse",
                        "why": "Owner said: 'we have a warehouse'.",
                        "changes": [
                            {"page": "shop", "append": "- Has a warehouse."},
                            {"page": "warehouse", "body": "# Warehouse\n\nOut back.\n", "summary": "x" * 300},
                        ],
                    }
                ]
            }
        )
        self.assertEqual(res.noted, [])
        self.assertEqual(len(res.proposed), 1, res)
        self.assertEqual(self.page_text("shop"), before)
        self.assertFalse((self.memory / "pages" / "warehouse.md").exists())
        self.assertIn("Direct write failed", proposals.get_proposal(self.memory, res.proposed[0]).why)

    def test_certain_always_read_addition_writes_under_other_and_proposes_section_move(self):
        res = self.ingest(
            {
                "remember": [
                    {
                        "certain": True,
                        "title": "Client email rules",
                        "why": "Owner said: 'the shop contact is now Ana Perez'.",
                        "changes": [
                            {
                                "page": "client-rules",
                                "summary": "How to email clients: friendly tone, tax included",
                                "body": "# Client Rules\n\n- Keep client replies warm.\n- Prices include VAT.\n",
                                "section": "Always read",
                            }
                        ],
                    }
                ]
            }
        )
        self.assertEqual(len(res.noted), 1, res)
        self.assertEqual(len(res.proposed), 1, res)
        text = self.page_text("client-rules")
        self.assertIn("- (said on 2026-12-07) Keep client replies warm.", text)
        idx = page.read_index(self.memory)
        self.assertEqual(idx.section_of("client-rules"), "Other")
        self.assertEqual(idx.names("Always read"), ["how-to-work"])
        prop = proposals.get_proposal(self.memory, res.proposed[0])
        self.assertEqual(proposals.is_section_move(prop), "client-rules")

        long_idx = hook._index_block(self.memory, 5000, "memboard")
        short_idx = hook._index_block(self.memory, len(long_idx) - 1, "memboard")
        self.assertIn("- [[client-rules]] — How to email clients: friendly tone, tax included", short_idx)
        self.assertNotIn("— Clothing shop", short_idx)
        self.assertIn("[[shop]]", short_idx)
        self.assertIn("— Clothing shop", long_idx)

    def test_item_touching_existing_always_read_stays_entirely_in_proposal(self):
        always = self.page_text("how-to-work")
        res = self.ingest(
            {
                "remember": [
                    {
                        "certain": True,
                        "title": "New rule",
                        "why": "Owner said: 'be concise'.",
                        "changes": [
                            {"page": "client-rules", "summary": "Rules", "body": "# Rules\n\n- Warm.\n", "section": "Always read"},
                            {"page": "how-to-work", "append": "- Concise."},
                        ],
                    }
                ]
            }
        )
        self.assertEqual(res.noted, [])
        self.assertEqual(len(res.proposed), 1, res)
        self.assertEqual(self.page_text("how-to-work"), always)
        self.assertFalse((self.memory / "pages" / "client-rules.md").exists())

    def test_dates_facts_by_quoted_message_day(self):
        path = self.sessions_dir / "days.jsonl"
        with open(str(path), "w", encoding="utf-8") as fh:
            for kind, text, ts in (
                ("user", "Hey, telling you about my week.", "2023-05-20T09:00:00"),
                ("assistant", "Go ahead.", "2023-05-20T09:00:05"),
                ("user", "Yesterday I bought a red road bicycle.", "2023-05-22T18:30:00"),
                ("assistant", "Nice!", "2023-05-22T18:30:05"),
            ):
                content = text if kind == "user" else [{"type": "text", "text": text}]
                fh.write(json.dumps({"type": kind, "message": {"role": kind, "content": content}, "timestamp": ts, "cwd": str(self.garden)}, ensure_ascii=False) + "\n")
        sess = self.load_session(path)
        self.assertEqual(capture.day_for(sess, "Owner said 'bought a red road bicycle'."), "2023-05-22")
        self.assertEqual(capture.day_for(sess, "Mentioned without quote."), "2023-05-20")
        res = self.ingest(
            {
                "remember": [
                    {
                        "certain": True,
                        "title": "Bought a bicycle",
                        "why": "Owner said 'Yesterday I bought a red road bicycle'.",
                        "changes": [{"page": "garden", "append": "- Water on Tuesdays.\n- Bought a red bicycle on 2023-05-21."}],
                    },
                    {
                        "certain": True,
                        "title": "Week notes",
                        "why": "Owner said 'telling you about my week'.",
                        "changes": [
                            {
                                "page": "week",
                                "summary": "Week log",
                                "body": "# Week\n\nLots happened.\n\n```\ncode\n```\n\n| a | b |\n\n## Before\n\n- Until 2023-01-01: old thing.\n",
                            }
                        ],
                    },
                    {
                        "certain": False,
                        "title": "Maybe",
                        "why": "Guessed.",
                        "changes": [{"page": "garden", "append": "- Maybe."}],
                    },
                ]
            },
            sess=sess,
        )
        self.assertEqual(len(res.noted), 2, res)
        garden_txt = self.page_text("garden")
        self.assertIn("- (said on 2023-05-22) Bought a red bicycle on 2023-05-21.", garden_txt)
        self.assertNotIn("(said on 2023-05-22) Water", garden_txt)
        week_txt = self.page_text("week")
        self.assertIn("# Week\n", week_txt)
        self.assertIn("(said on 2023-05-20) Lots happened.", week_txt)
        self.assertIn("\ncode\n", week_txt)
        self.assertIn("\n| a | b |", week_txt)
        self.assertIn("- Until 2023-01-01: old thing.", week_txt)
        hist = [e for e in guard.history(self.memory, 5) if e["page"] == "garden"][0]
        self.assertTrue(hist["why"].startswith("From 2023-05-22 session in"), hist)
        queued = proposals.get_proposal(self.memory, res.proposed[0])
        self.assertEqual(queued.changes[0]["append"], "- (said on 2023-05-20) Maybe.")
        dated = capture.date_changes(self.memory, [{"page": "shop", "replace": "contact", "with": "Contact: Ana."}], "2023-05-22")
        self.assertEqual(dated[0]["with"], "(said on 2023-05-22) Contact: Ana.")
        self.assertEqual(capture.date_changes(self.memory, [{"page": "x", "append": "- Y."}], ""), [{"page": "x", "append": "- Y."}])
        self.assertEqual(capture._tag_lines_with_date("- (said on 2023-01-01) Something.", "2023-05-22", set()), "- (said on 2023-01-01) Something.")

    def test_agent_replies_have_generous_cap_in_capture(self):
        long_reply = "Here are recommendations: " + "; ".join("coastal spot number %d by the sea" % n for n in range(80))
        self.assertGreater(len(long_reply), 2000)
        path = self.write_session(
            "places.jsonl",
            [
                ("user", "Recommend places to visit this summer.", "10:00:00"),
                ("assistant", long_reply, "10:00:30"),
                ("user", "Great, I pick coastal spot number 57.", "10:01:00"),
            ],
        )
        sess = self.load_session(path)
        agent_text = [m.text for m in sess.messages if m.who == sessions.AGENT][0]
        self.assertIn("coastal spot number 57 by the sea", agent_text)
        self.assertLessEqual(len(agent_text), capture.AGENT_CHAR_CAP + len(sessions.TRUNCATION))
        prompt_text = capture.prompt(self.memory, sess, today=NOW.date())
        self.assertIn("coastal spot number 57 by the sea", prompt_text)
        self.assertIn("Conversation date: 2026-12-07.", prompt_text)
        self.assertIn("(said on YYYY-MM-DD)", prompt_text)
        self.assertEqual(
            len(sessions._build_messages([(sessions.AGENT, long_reply, "")])[0].text),
            sessions.AGENT_CHAR_CAP + len(sessions.TRUNCATION),
        )

    def test_fit_messages_truncates_oversized_session(self):
        long_txt = "x" * (capture.AGENT_CHAR_CAP + 500)
        msgs = []
        for n in range(100):
            msgs += [
                sessions.Message(sessions.OWNER, "Question %d" % n, ""),
                sessions.Message(sessions.AGENT, sessions._truncate(long_txt, capture.AGENT_CHAR_CAP), ""),
            ]
        kept, cut = capture._fit_messages(msgs, 50000)
        self.assertLessEqual(sum(len(m.text) for m in kept), 50000)
        self.assertTrue(sessions.AGENT_CHAR_CAP <= cut < capture.AGENT_CHAR_CAP)
        self.assertTrue(all(len(m.text) <= cut + len(sessions.TRUNCATION) for m in kept))
        self.assertEqual(sum(1 for m in kept if m.who == sessions.OWNER), 100)
        self.assertNotIn(sessions.TRUNCATION + sessions.TRUNCATION, "".join(m.text for m in kept))

        few, _ = capture._fit_messages(msgs, 5000)
        self.assertLessEqual(sum(len(m.text) for m in few), 5000)
        self.assertTrue(few and all(m.who == sessions.OWNER for m in few))
        self.assertEqual(capture._fit_messages(msgs[:4], 50000), (msgs[:4], 0))

    def test_limit_of_eight_and_malformed_json(self):
        many = [
            {
                "certain": False,
                "title": "Fact %d" % n,
                "why": "Owner said: 'fact number %d'." % n,
                "changes": [{"page": "shop", "append": "- Fact %d." % n}],
            }
            for n in range(10)
        ]
        res = self.ingest({"remember": many + ["broken"]}, mode="propose")
        self.assertEqual(len(res.proposed), 8)
        self.assertEqual(sum("at most 8" in d for d in res.discarded), 3)
        for bad in ("", "not json", "[1, 2]", '{"remember": "nope"}'):
            r = capture.receive(self.memory, bad, "capture", self.load_session(), now=NOW)
            self.assertEqual((r.noted, r.proposed), ([], []), bad)
            self.assertTrue(r.message)
        wrapped = "Output:\n```json\n%s\n```\nRegards." % json.dumps(self.three_items())
        self.assertEqual(
            len(capture.receive(self.memory, wrapped, "capture", self.load_session(), mode="propose", now=NOW).proposed),
            3,
        )

    def test_empty_response_writes_nothing(self):
        res = self.ingest({"remember": [], "handoff": ""})
        self.assertEqual((res.noted, res.proposed, res.handoff), ([], [], False))
        self.assertIn("Nothing worth remembering", res.message)

    def test_handoff_saved_unless_newer_handoff_already_exists(self):
        text = "Goal: checkout.\nDone: form.\nNext: webhook.\nWatch: none.\nFiles: pay.py"
        old = handoff.leave(self.memory, "codex", "Goal: older.", work="shop", now=datetime(2026, 12, 6, 18, 0, 0))
        self.assertTrue(old.ok)
        res = self.ingest({"remember": [], "handoff": text})
        self.assertTrue(res.handoff)
        latest = handoff.latest(self.memory, "shop")
        self.assertEqual((latest["text"], latest["author"]), (text, "capture"))
        self.assertIn("saved a work handoff", res.message)

        newer = handoff.leave(self.memory, "claude-code", "Goal: agent left newer.", work="shop", now=datetime(2026, 12, 7, 12, 30, 0))
        self.assertTrue(newer.ok)
        res = self.ingest({"remember": [], "handoff": "Goal: stale."})
        self.assertFalse(res.handoff)
        self.assertEqual(handoff.latest(self.memory, "shop")["text"], "Goal: agent left newer.")
        no_proj = self.load_session()
        no_proj.project = ""
        self.assertFalse(self.ingest({"handoff": text}, sess=no_proj).handoff)

    def test_incremental_read_marks_progress_and_respects_min_messages(self):
        path = self.write_session()
        sess = self.load_session(path)
        self.assertEqual(len(capture.pending(self.memory, sess).messages), 4)
        capture.mark(self.memory, sess, NOW)
        self.assertTrue((self.memory / ".local" / "captures.json").is_file())
        self.assertIsNone(capture.pending(self.memory, self.load_session(path)))
        self.write_session(lines=[("user", "One more thing: store opens at ten.", "11:00:00")])
        config.set_value(self.memory, "capture.min_messages", "2")
        self.assertIsNone(capture.pending(self.memory, self.load_session(path)))
        self.write_session(lines=[("assistant", "Noted.", "11:00:05"), ("user", "Closes at eight.", "11:01:00")])
        nxt = capture.pending(self.memory, self.load_session(path))
        self.assertEqual([m.text for m in nxt.messages], ["One more thing: store opens at ten.", "Noted.", "Closes at eight."])
        self.assertEqual(nxt.start, "2026-12-07 11:00:00")

    def test_capture_end_to_end_with_mock_agent(self):
        path = self.write_session()
        self.set_agent_response(self.three_items())
        config.set_value(self.memory, "capture.mode", "note")
        res = capture.capture(self.memory, path, now=NOW)
        self.assertEqual((len(res.noted), len(res.proposed)), (1, 2), res.message)
        self.assertIn("Ana Perez", self.page_text("shop"))
        self.assertEqual((self.agent_dir / "envflag.txt").read_text(encoding="utf-8"), "1")
        prompts = self.received_prompts()
        self.assertEqual(len(prompts), 1)
        self.assertIn("Ana Perez", prompts[0])
        self.assertNotIn(SECRET, prompts[0])

        again = capture.capture(self.memory, path, now=NOW)
        self.assertIn("No new messages", again.message)
        self.assertEqual(len(self.received_prompts()), 1)

        self.write_session(lines=[("user", "Store opens at ten.", "11:00:00"), ("user", "Closes at eight.", "11:01:00")])
        self.set_agent_response({"remember": []})
        capture.capture(self.memory, path, now=NOW)
        prompts = self.received_prompts()
        self.assertEqual(len(prompts), 2)
        self.assertIn("Closes at eight", prompts[1])
        self.assertNotIn("Ana Perez", prompts[1].split(sessions.BEGIN_MARKER)[1])

    def program_session(self, entrypoint="sdk-cli"):
        path = self.sessions_dir / "program.jsonl"
        rec = {"type": "user", "message": {"content": "Summarize this."}, "cwd": str(self.repo),
               "timestamp": "2026-12-07T10:00:00", "entrypoint": entrypoint}
        with open(str(path), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        return path

    def test_sessions_run_by_a_program_are_not_read(self):
        self.set_agent_response({"remember": [], "handoff": ""})
        path = self.program_session()
        res = capture.capture(self.memory, path, now=NOW)
        self.assertIn("A program ran that session", res.message)
        self.assertEqual(self.received_prompts(), [])
        self.program_session(entrypoint="cli")       # a person continued it: now it is theirs
        capture.capture(self.memory, path, now=NOW)
        self.assertEqual(len(self.received_prompts()), 1)

    def test_setting_allows_reading_program_sessions(self):
        self.set_agent_response({"remember": [], "handoff": ""})
        self.assertTrue(config.set_value(self.memory, "capture.programs", True)[0])
        capture.capture(self.memory, self.program_session(), now=NOW)
        self.assertEqual(len(self.received_prompts()), 1)

    def test_missing_command_does_nothing(self):
        path = self.write_session()
        res = capture.capture(self.memory, path, now=NOW)
        self.assertIn("capture.command", res.message)
        self.assertEqual(self.received_prompts(), [])
        self.assertFalse((self.memory / ".local" / "captures.json").exists())

    def test_malformed_or_failing_agent_never_marks_or_raises(self):
        path = self.write_session()
        self.set_agent_response("this is not json")
        res = capture.capture(self.memory, path, now=NOW)
        self.assertIn("Could not parse", res.message)
        self.assertIsNone(capture.mark_of(self.memory, str(path)))

        config.set_value(self.memory, "capture.command", str(self.root / "missing-program"))
        self.assertIn("not found", capture.capture(self.memory, path, now=NOW).message)
        config.set_value(self.memory, "capture.command", '"%s" -c "import sys; sys.exit(3)"' % sys.executable)
        self.assertIn("code 3", capture.capture(self.memory, path, now=NOW).message)
        with mock.patch("memboard.capture.from_file", side_effect=RuntimeError("boom")):
            self.assertIn("unexpectedly", capture.capture(self.memory, path, now=NOW).message)
        self.assertIn("MEMORY.md", capture.capture(self.root / "missing-mem", path).message)

    def test_in_hook_guards_and_spawn_arguments(self):
        path = self.write_session()
        payload = {"transcript_path": str(path), "hook_event_name": "SessionEnd"}
        with mock.patch("memboard.capture.spawn") as sp:
            capture.in_hook(payload, self.memory, "memboard", dict(os.environ))
            self.set_agent_response({"remember": []})
            capture.in_hook(payload, self.memory, "memboard", dict(os.environ, MEMBOARD_CAPTURING="1"))
            capture.in_hook({}, self.memory, "memboard", dict(os.environ))
            capture.in_hook({"transcript_path": str(self.root / "missing.jsonl")}, self.memory, "memboard", dict(os.environ))
            capture.in_hook(payload, self.root / "not-a-memory", "memboard", dict(os.environ))
            capture.in_hook("broken", self.memory, "memboard", dict(os.environ))
            self.assertEqual(sp.call_count, 0)
            capture.in_hook(payload, self.memory, "memboard", dict(os.environ))
            self.assertEqual(sp.call_count, 1)
            args, log_file, _ = sp.call_args[0]
            self.assertEqual(args, ["memboard", "capture", "--session", str(path), "--memory", str(self.memory)])
            self.assertEqual(log_file, self.memory / ".local" / "capture.log")

    def test_in_hook_spawns_detached_worker(self):
        path = self.write_session()
        self.set_agent_response({"remember": []})
        (self.agent_dir / "spawned.py").write_text(SPAWNED_WORKER, encoding="utf-8")
        out_file = self.agent_dir / "spawned.json"
        start_ts = time.monotonic()
        capture.in_hook(
            {"transcript_path": str(path)},
            self.memory,
            [sys.executable, str(self.agent_dir / "spawned.py"), str(out_file)],
            dict(os.environ),
        )
        self.assertLess(time.monotonic() - start_ts, 0.8)
        self.assertFalse(out_file.exists())
        deadline = time.monotonic() + 15
        while not out_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        time.sleep(0.1)
        self.assertTrue(out_file.exists(), "detached worker did not finish within 15s")
        self.assertEqual(
            json.loads(out_file.read_text(encoding="utf-8")),
            ["capture", "--session", str(path), "--memory", str(self.memory)],
        )
        self.assertIn("capture started", (self.memory / ".local" / "capture.log").read_text(encoding="utf-8"))

    def test_log_trimming(self):
        log_file = self.memory / ".local" / "capture.log"
        log_file.parent.mkdir()
        log_file.write_text("old line\n" * 40000, encoding="utf-8")
        with mock.patch("memboard.capture.subprocess.Popen"):
            self.assertTrue(capture.spawn(["memboard"], log_file))
        self.assertLess(log_file.stat().st_size, capture.LOG_CAP)
        self.assertTrue(log_file.read_text(encoding="utf-8").startswith("old line\n"))

    def test_hook_installs_capture_events_and_uninstalls_cleanly(self):
        others = {
            "theme": "dark",
            "hooks": {
                "SessionEnd": [{"hooks": [{"type": "command", "command": "echo bye"}]}],
                "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/bin/true"}]}],
            },
        }
        path = self.home / ".claude" / "settings.json"
        path.parent.mkdir()
        path.write_text(json.dumps(others, indent=2) + "\n", encoding="utf-8")
        env = {}
        start_line = hook.command_line("memboard", windows=False)
        cap_line = hook.capture_command_line("~/mb/bin/memboard", "/data/memory", windows=False)
        self.assertEqual(
            cap_line,
            'test -x "$HOME/mb/bin/memboard" && "$HOME/mb/bin/memboard" capture --hook '
            '--agent claude-code --memory "/data/memory"; true',
        )
        self.assertEqual(
            hook.capture_command_line("memboard", windows=False),
            "command -v memboard >/dev/null 2>&1 && memboard capture --hook --agent claude-code; true",
        )
        with self.assertRaises(hook.HookError):
            hook.capture_command_line("/path/$(bad)/memboard", windows=False)
        self.assertFalse(hook.status(self.home, env)["capture_installed"])

        ok, msg = hook.install(start_line, self.home, env, capture_line=cap_line)
        self.assertTrue(ok, msg)
        self.assertIn("Installed", msg)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["hooks"]["PreToolUse"], others["hooks"]["PreToolUse"])
        self.assertEqual(data["hooks"]["SessionEnd"][0], others["hooks"]["SessionEnd"][0])
        for event, expected in (("SessionStart", start_line), ("SessionEnd", cap_line), ("PreCompact", cap_line)):
            self.assertEqual(
                data["hooks"][event][-1],
                {"hooks": [{"type": "command", "command": expected, "timeout": hook.TIMEOUT}]},
            )
        st = hook.status(self.home, env)
        self.assertTrue(st["installed"] and st["capture_installed"])
        self.assertEqual(st["capture"], {"SessionEnd": cap_line, "PreCompact": cap_line})

        written = path.read_bytes()
        self.assertIn("Already installed", hook.install(start_line, self.home, env, capture_line=cap_line)[1])
        self.assertEqual(path.read_bytes(), written)
        self.assertTrue(hook.install(start_line, self.home, env)[0])
        self.assertTrue(hook.status(self.home, env)["capture_installed"])
        other_cap = hook.capture_command_line("memboard", windows=False)
        self.assertIn("Updated", hook.install(start_line, self.home, env, capture_line=other_cap)[1])
        groups = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionEnd"]
        self.assertEqual(sum(hook.CAPTURE_MARKER in h["command"] for g in groups for h in g["hooks"]), 1)

        ok, msg = hook.uninstall(self.home, env)
        self.assertTrue(ok, msg)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), others)
        st = hook.status(self.home, env)
        self.assertFalse(st["installed"] or st["capture_installed"])

    def test_creates_all_three_hooks_from_scratch_and_cleans_on_uninstall(self):
        path = self.home / ".claude" / "settings.json"
        path.parent.mkdir()
        start_line, cap_line = hook.command_line("memboard", windows=False), hook.capture_command_line("memboard", windows=False)
        self.assertTrue(hook.install(start_line, self.home, {}, capture_line=cap_line)[0])
        self.assertEqual(set(json.loads(path.read_text(encoding="utf-8"))["hooks"]), {"SessionStart", "SessionEnd", "PreCompact"})
        self.assertTrue(hook.uninstall(self.home, {})[0])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {})


if __name__ == "__main__":
    unittest.main()

"""Tests for session-to-session work handoffs: leave, resume, close, and redaction."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import guard, handoff, layout

TEXT = (
    "Goal: add card checkout to shop.\n"
    "Done: payment form tested with sandbox card.\n"
    "Next: wire payment webhook.\n"
    "Watch: leave orders table untouched.\n"
    "Files: shop/pay.py"
)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        patcher = mock.patch.object(Path, "home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.memory = self.root / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# Rules\n", encoding="utf-8")
        (self.memory / "index.md").write_text("# Index\n\n## Always read\n", encoding="utf-8")
        (self.memory / "log.md").write_text("# Log\n", encoding="utf-8")

    def lines(self, work):
        path = self.memory / "handoffs" / (work + ".jsonl")
        return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()]

    def test_slug_of(self):
        self.assertEqual(handoff.slug_of("Notch Helper"), "notch-helper")
        self.assertEqual(handoff.slug_of("  Coffee_Shop v2 "), "coffee-shop-v2")
        self.assertEqual(handoff.slug_of("memboard"), "memboard")
        self.assertIsNone(handoff.slug_of("!!??"))
        self.assertIsNone(handoff.slug_of(""))

    def test_work_inferred_from_enclosing_git_repo(self):
        repo = self.home / "Developer" / "My Shop"
        (repo / ".git").mkdir(parents=True)
        (repo / "docs" / "notes").mkdir(parents=True)
        self.assertEqual(handoff.work_of(repo), "my-shop")
        self.assertEqual(handoff.work_of(repo / "docs" / "notes"), "my-shop")

    def test_work_falls_back_to_folder_name_and_ignores_home(self):
        loose = self.home / "Developer" / "notes"
        loose.mkdir(parents=True)
        self.assertEqual(handoff.work_of(loose), "notes")
        self.assertIsNone(handoff.work_of(self.home))
        self.assertIsNone(handoff.work_of(Path(self.root.anchor)))
        (self.home / ".git").mkdir()
        self.assertEqual(handoff.work_of(loose), "notes")
        self.assertIsNone(handoff.work_of(self.home))

    def test_current_dir_preserves_symlink_from_pwd(self):
        real = self.root / "disk" / "code"
        real.mkdir(parents=True)
        link = self.home / "shop"
        try:
            os.symlink(str(real), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this platform")
        with mock.patch("os.getcwd", return_value=str(real)):
            self.assertEqual(handoff.current_dir({"PWD": str(link)}), link)
            self.assertEqual(handoff.work_of(None, {"PWD": str(link)}), "shop")
            self.assertEqual(handoff.current_dir({"PWD": str(self.home)}), real)
            self.assertEqual(handoff.current_dir({}), real)

    def test_leave_appends_jsonl_without_touching_pages_or_log(self):
        before = sorted(p.name for p in self.memory.iterdir())
        res = handoff.leave(
            self.memory,
            "codex",
            TEXT,
            work="my-shop",
            folder=self.home / "Developer" / "my-shop",
            now=datetime(2026, 12, 6, 21, 40, 5),
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.work, "my-shop")
        self.assertRegex(res.id, r"^20261206-214005-[0-9a-f]{4}$")
        (row,) = self.lines("my-shop")
        self.assertEqual(row["author"], "codex")
        self.assertEqual(row["when"], "2026-12-06 21:40")
        self.assertEqual(row["text"], TEXT)
        self.assertEqual(row["folder"], "~" + os.sep + os.path.join("Developer", "my-shop"))
        after = sorted(p.name for p in self.memory.iterdir())
        self.assertEqual([n for n in after if n not in before], ["handoffs", "history"])
        self.assertEqual(list((self.memory / "history").iterdir()), [])
        self.assertEqual((self.memory / "log.md").read_text(encoding="utf-8"), "# Log\n")

        handoff.leave(self.memory, "claude-code", "Next: publish.", work="my-shop", now=datetime(2026, 12, 7, 9, 0, 0))
        self.assertEqual([r["author"] for r in self.lines("my-shop")], ["codex", "claude-code"])

    def test_leave_redacts_secrets(self):
        secret = "sk-ant-" + "fake0123456789ABCDEFGHIJKLMNOPQRSTUV"
        res = handoff.leave(self.memory, "codex", "Next: test with API_KEY=%s" % secret, work="shop")
        self.assertTrue(res.ok, res.message)
        self.assertTrue(res.redacted)
        self.assertIn("redacted", res.message.lower())
        saved = (self.memory / "handoffs" / "shop.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(secret, saved)

    def test_leave_rejects_invalid_inputs(self):
        cases = [
            dict(author="codex", text="   ", work="shop"),
            dict(author="codex", text="x" * (handoff.MAX_CHARS + 1), work="shop"),
            dict(author="Big Codex", text=TEXT, work="shop"),
            dict(author="", text=TEXT, work="shop"),
            dict(author="codex", text=TEXT, work="../outside"),
            dict(author="codex", text=TEXT, work="With Spaces"),
        ]
        for case in cases:
            res = handoff.leave(self.memory, case["author"], case["text"], work=case["work"])
            self.assertFalse(res.ok, case)
            self.assertTrue(res.message)
        self.assertFalse((self.memory / "handoffs").exists())
        self.assertFalse((self.root / "outside.jsonl").exists())

    def test_leave_infers_work_or_requests_flag(self):
        repo = self.home / "Developer" / "shop"
        (repo / ".git").mkdir(parents=True)
        res = handoff.leave(self.memory, "codex", TEXT, folder=repo)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.work, "shop")
        res = handoff.leave(self.memory, "codex", TEXT, folder=self.home)
        self.assertFalse(res.ok)
        self.assertIn("--work", res.message)

    def test_leave_rejects_missing_or_newer_memory(self):
        self.assertFalse(handoff.leave(self.root / "missing", "codex", TEXT, work="shop").ok)
        (self.memory / "MEMORY.md").write_text("# Rules\n\n<!-- memboard format 99 -->\n", encoding="utf-8")
        res = handoff.leave(self.memory, "codex", TEXT, work="shop")
        self.assertFalse(res.ok)
        self.assertIn("newer version of Memboard", res.message)
        self.assertFalse((self.memory / "handoffs").exists())

    def test_lock_busy_does_not_write(self):
        lock_file = layout.history_lock_path(self.memory)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text("99999", encoding="ascii")
        with mock.patch.object(guard, "LOCK_WAIT", 0.0):
            res = handoff.leave(self.memory, "codex", TEXT, work="shop")
        lock_file.unlink()
        self.assertFalse(res.ok)
        self.assertEqual(res.message, handoff.BUSY_MESSAGE)
        self.assertFalse((self.memory / "handoffs" / "shop.jsonl").exists())

    def test_resume_orders_by_timestamp_and_handles_missing(self):
        for day, author, text in ((1, "codex", "Next: one."), (3, "claude-code", "Next: two."), (2, "codex", "Next: middle.")):
            handoff.leave(self.memory, author, text, work="shop", now=datetime(2026, 12, day, 10, 0, 0))
        self.assertEqual(handoff.latest(self.memory, "shop")["text"], "Next: two.")
        self.assertEqual(
            [e["text"] for e in handoff.for_work(self.memory, "shop", 5)],
            ["Next: two.", "Next: middle.", "Next: one."],
        )
        self.assertIsNone(handoff.latest(self.memory, "other"))
        self.assertEqual(handoff.for_work(self.memory, "../x"), [])

    def test_works_skips_corrupt_lines(self):
        handoff.leave(self.memory, "codex", "Next: a.", work="shop", now=datetime(2026, 12, 1, 10, 0, 0))
        handoff.leave(self.memory, "codex", "Next: b.", work="shop", now=datetime(2026, 12, 2, 10, 0, 0))
        handoff.leave(self.memory, "claude-code", "Next: c.", work="site", now=datetime(2026, 12, 5, 10, 0, 0))
        folder = self.memory / "handoffs"
        with open(str(folder / "shop.jsonl"), "a", encoding="utf-8") as fh:
            fh.write("{broken\n\n[1, 2]\n" + json.dumps({"id": "x", "text": ""}) + "\n")
        (folder / "Bad Name.jsonl").write_text(json.dumps({"id": "9", "text": "ignored"}) + "\n", encoding="utf-8")
        (folder / "empty.jsonl").write_text("", encoding="utf-8")
        all_open = handoff.works(self.memory)
        self.assertEqual([(w["work"], w["text"], w["count"]) for w in all_open], [("site", "Next: c.", 1), ("shop", "Next: b.", 2)])
        self.assertEqual(handoff.works(self.root / "missing"), [])

    def test_close_hides_work_without_deleting_history_and_reopens_on_new_handoff(self):
        handoff.leave(self.memory, "codex", "Next: a.", work="shop", now=datetime(2026, 12, 1, 10, 0, 0))
        handoff.leave(self.memory, "codex", "Next: c.", work="site", now=datetime(2026, 12, 2, 10, 0, 0))
        res = handoff.close(
            self.memory,
            "ana",
            "shop",
            "Shipped  to\nproduction. key sk-ant-api03-" + "A" * 40,
            now=datetime(2026, 12, 3, 9, 0, 0),
        )
        self.assertTrue(res.ok, res.message)
        self.assertIn("marked closed", res.message)
        self.assertTrue(bool(res.redacted))
        last = self.lines("shop")[-1]
        self.assertEqual((last["closed"], last["author"], last["when"]), (True, "ana", "2026-12-03 09:00"))
        self.assertNotIn("text", last)
        self.assertNotIn("sk-ant", last["note"])
        self.assertTrue(last["note"].startswith("Shipped to production."))
        self.assertEqual(len(self.lines("shop")), 2)

        self.assertEqual([w["work"] for w in handoff.works(self.memory)], ["site"])
        self.assertIsNone(handoff.latest(self.memory, "shop"))
        self.assertEqual([e["text"] for e in handoff.for_work(self.memory, "shop", 5)], ["Next: a."])
        closure = handoff.closure_of(self.memory, "shop")
        phrase = handoff.format_closure(closure, now=datetime(2026, 12, 4, 9, 0, 0))
        self.assertIn("'shop' was marked closed on 2026-12-03 09:00 (yesterday) by ana — Shipped to production.", phrase)
        self.assertIsNone(handoff.closure_of(self.memory, "site"))

        again = handoff.close(self.memory, "ana", "shop")
        self.assertTrue(again.ok)
        self.assertIn("already closed", again.message)
        self.assertEqual(len(self.lines("shop")), 2)
        handoff.leave(self.memory, "codex", "Next: b.", work="shop", now=datetime(2026, 12, 5, 10, 0, 0))
        self.assertEqual(handoff.latest(self.memory, "shop")["text"], "Next: b.")
        self.assertEqual([(w["work"], w["count"]) for w in handoff.works(self.memory)], [("shop", 2), ("site", 1)])
        self.assertIsNone(handoff.closure_of(self.memory, "shop"))

    def test_same_second_preserves_append_order(self):
        now = datetime(2026, 12, 1, 10, 0, 0)
        for i in range(12):
            work = "shop-%d" % i
            handoff.leave(self.memory, "codex", "Next: one.", work=work, now=now)
            handoff.close(self.memory, "codex", work, now=now)
            self.assertIsNone(handoff.latest(self.memory, work))
            handoff.leave(self.memory, "codex", "Next: two.", work=work, now=now)
            self.assertEqual(handoff.latest(self.memory, work)["text"], "Next: two.")

    def test_close_rejects_invalid_and_missing(self):
        self.assertFalse(handoff.close(self.memory, "codex", "shop").ok)
        self.assertIn("nothing to close", handoff.close(self.memory, "codex", "shop").message)
        self.assertFalse(handoff.close(self.memory, "codex", "../x").ok)
        self.assertFalse(handoff.close(self.memory, "", "shop").ok)
        self.assertFalse(handoff.close(self.root / "missing", "codex", "shop").ok)
        self.assertFalse((self.memory / "handoffs").exists())

    def test_format_handoff_shows_author_when_and_verify_warning(self):
        handoff.leave(
            self.memory,
            "codex",
            TEXT,
            work="shop",
            folder=self.home / "shop",
            now=datetime(2026, 12, 4, 21, 40, 0),
        )
        formatted = handoff.format_handoff(handoff.latest(self.memory, "shop"), now=datetime(2026, 12, 6, 8, 0, 0))
        self.assertIn("'shop'", formatted)
        self.assertIn("by codex on 2026-12-04 21:40 (2 days ago)", formatted)
        self.assertIn("verify before relying on it", formatted)
        self.assertTrue(formatted.endswith(TEXT))
        one_line = handoff.format_one_line(handoff.latest(self.memory, "shop"), now=datetime(2026, 12, 5, 8, 0, 0))
        self.assertEqual(one_line, "shop — codex, yesterday: Goal: add card checkout to shop.")
        self.assertEqual(handoff.ago("2026-12-06 10:00", datetime(2026, 12, 6, 23, 0, 0)), "today")
        self.assertEqual(handoff.ago("no date"), "")

    def test_manually_pasted_secret_is_redacted_on_read(self):
        secret = "ghp_" + "FakeSecret0123456789abcdefghijklmnop"
        folder = self.memory / "handoffs"
        folder.mkdir(exist_ok=True)
        (folder / "manual.jsonl").write_text(
            json.dumps(
                {
                    "id": "20261206-100000-aaaa",
                    "when": "2026-12-06 10:00",
                    "author": "codex",
                    "text": "Next: use %s" % secret,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        entry = handoff.latest(self.memory, "manual")
        self.assertNotIn(secret, handoff.format_handoff(entry))
        self.assertNotIn(secret, handoff.format_one_line(entry))


if __name__ == "__main__":
    unittest.main()

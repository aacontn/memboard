"""Unit tests for the write guard, secret redactor, manual edit collector, and history (`guard.py`, `redact.py`)."""
import inspect
import os
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import gate, guard, health, page, proposals, redact

NOW = datetime(2026, 12, 6, 10, 30, 0)

INDEX = """# Index

One line per page.

## Always read

- [[how-we-work]] — Style and language

## Other
"""

HOW_WE_WORK = """---
summary: Style and language
updated: 2026-01-01
authors: [codex]
---

# How We Work

Respond in plain language.

## Before

- Until 2025-12-01: responded in bullet fragments.
"""

NEW_BODY = "# Quotes\n\nValid for ten days. See [[how-we-work]].\n"


def snapshot(folder: Path) -> dict:
    """Capture every file's bytes and every directory under `folder`."""
    return {
        r.relative_to(folder).as_posix(): (r.read_bytes() if r.is_file() else None)
        for r in folder.rglob("*")
    }


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# How this memory works\n", encoding="utf-8")
        (self.memory / "index.md").write_text(INDEX, encoding="utf-8")
        (self.memory / "log.md").write_text("# Log\n\nAppend-only.\n", encoding="utf-8")
        self.how_we_work = self.memory / "pages" / "how-we-work.md"
        self.how_we_work.write_bytes(HOW_WE_WORK.encode("utf-8"))

    def tearDown(self):
        self.tmp.cleanup()

    def create_note(self, name="quotes", author="claude-code", **extra):
        extra.setdefault("summary", "How quotes\nare prepared")
        return guard.note(self.memory, name, author, extra.pop("body", NEW_BODY), now=NOW, **extra)

    def read_log(self) -> str:
        return (self.memory / "log.md").read_text(encoding="utf-8")

    def test_new_page_writes_page_index_log_and_history(self):
        res = self.create_note(requested=True)
        self.assertTrue(res.ok, res.message)
        self.assertTrue(res.created)
        self.assertEqual(res.warnings, [])
        path = self.memory / "pages" / "quotes.md"
        text = path.read_text(encoding="utf-8")
        self.assertEqual(
            text,
            "---\nsummary: How quotes are prepared\nupdated: 2026-12-06\nauthors: [claude-code]\n---\n\n" + NEW_BODY,
        )

        idx = page.read_index(self.memory)
        self.assertEqual(idx.section_of("quotes"), "Other")
        self.assertEqual(idx.section_of("how-we-work"), "Always read")

        self.assertTrue(
            self.read_log().endswith(
                "Append-only.\n\n## [2026-12-06 10:30] note | Quotes\n"
                "By claude-code, requested by owner. New page.\n"
            )
        )

        entries = guard.history(self.memory)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["id"], res.id)
        self.assertRegex(entry["id"], r"^20261206-103000-[0-9a-f]{4}$")
        self.assertEqual(entry["when"], "2026-12-06 10:30")
        self.assertEqual(entry["action"], "note")
        self.assertEqual(entry["page"], "quotes")
        self.assertEqual(entry["title"], "Quotes")
        self.assertIsNone(entry["before"])
        self.assertIsNone(entry["undoes"])
        self.assertEqual(entry["after"], guard.digest(text))
        obj = self.memory / "history" / "objects" / entry["after"]
        self.assertEqual(obj.read_text(encoding="utf-8"), text)
        self.assertFalse((self.memory / "history" / ".lock").exists())

    def test_creates_pages_dir_if_missing(self):
        self.how_we_work.unlink()
        (self.memory / "pages").rmdir()
        res = self.create_note(body="# Quotes\n\nValid for ten days.\n")
        self.assertTrue(res.ok, res.message)
        self.assertTrue((self.memory / "pages" / "quotes.md").is_file())

    def test_warns_broken_links_and_strips_submitted_frontmatter(self):
        res = self.create_note(body="---\nsummary: other\n---\n# Quotes\n\nSee [[does-not-exist]].\n")
        self.assertTrue(res.ok)
        self.assertEqual(len(res.warnings), 2)
        self.assertTrue(any("[[does-not-exist]]" in w for w in res.warnings))
        loaded = page.read(self.memory / "pages" / "quotes.md")
        self.assertEqual(loaded.summary, "How quotes are prepared")
        self.assertTrue(loaded.body.startswith("# Quotes"))

    def test_updating_preserves_section_and_deduplicates_author(self):
        res = guard.note(self.memory, "how-we-work", "codex", "# How We Work\n\nShort and direct.\n", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertFalse(res.created)
        loaded = page.read(self.how_we_work)
        self.assertEqual(loaded.authors, ["codex"])
        self.assertEqual(loaded.summary, "Style and language")
        self.assertEqual(loaded.fields["updated"], "2026-12-06")
        self.assertEqual(page.read_index(self.memory).section_of("how-we-work"), "Always read")
        self.assertIn("By codex, on its own. Updated page.", self.read_log())

        upd = guard.note(
            self.memory,
            "how-we-work",
            "claude-code",
            summary="Style, language, and tone",
            locations=["External drive · Notes"],
            now=NOW,
        )
        self.assertTrue(upd.ok, upd.message)
        loaded = page.read(self.how_we_work)
        self.assertEqual(loaded.authors, ["codex", "claude-code"])
        self.assertEqual(loaded.locations, ["External drive · Notes"])
        self.assertEqual(loaded.body, "# How We Work\n\nShort and direct.")
        idx = page.read_index(self.memory)
        self.assertEqual(idx.section_of("how-we-work"), "Always read")
        self.assertIn(
            "- [[how-we-work]] — Style, language, and tone · External drive · Notes",
            (self.memory / "index.md").read_text(encoding="utf-8"),
        )

    def test_append_inserts_above_before_section(self):
        res = guard.note(self.memory, "how-we-work", "claude-code", append="No filler.", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(
            page.read(self.how_we_work).body,
            "# How We Work\n\nRespond in plain language.\n\nNo filler.\n\n## Before\n\n"
            "- Until 2025-12-01: responded in bullet fragments.",
        )

    def test_append_without_before_section_appends_at_end(self):
        self.create_note()
        res = guard.note(self.memory, "quotes", "codex", append="Send as PDF.", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(
            page.read(self.memory / "pages" / "quotes.md").body,
            "# Quotes\n\nValid for ten days. See [[how-we-work]].\n\nSend as PDF.",
        )

    def test_redacts_secrets_everywhere_including_why_and_history(self):
        secret = "Q7" + "xYz4" * 6
        res = self.create_note(
            name="test-account",
            body="# Account\n\nAPI_KEY=%s\n" % secret,
            summary="Test account",
            why="Saved API_KEY=%s" % secret,
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.redacted, [redact.ASSIGNED, redact.ASSIGNED])
        self.assertIn("Redacted 2", res.message)
        text = (self.memory / "pages" / "test-account.md").read_text(encoding="utf-8")
        self.assertIn("API_KEY=" + redact.REDACTED, text)
        for p in self.memory.rglob("*"):
            if p.is_file():
                self.assertNotIn(secret, p.read_bytes().decode("utf-8", errors="replace"), p.name)

    def test_rejections_write_nothing_to_disk(self):
        before = snapshot(self.memory)
        failures = [
            guard.note(self.memory, "Bad Name", "codex", NEW_BODY, summary="s", now=NOW),
            guard.note(self.memory, "new-page", "", NEW_BODY, summary="s", now=NOW),
            guard.note(self.memory, "new-page", "Bad Author", NEW_BODY, summary="s", now=NOW),
            guard.note(self.memory, "new-page", "codex", NEW_BODY, now=NOW),
            guard.note(self.memory, "new-page", "codex", "Body without heading.", summary="s", now=NOW),
            guard.note(self.memory, "how-we-work", "codex", NEW_BODY, append="More.", now=NOW),
            guard.note(self.memory, "new-page", "codex", append="More.", summary="s", now=NOW),
            guard.note(self.memory, "how-we-work", "codex", now=NOW),
            guard.note(self.memory, "how-we-work", "codex", summary="x" * 241, now=NOW),
        ]
        for res in failures:
            self.assertFalse(res.ok)
            self.assertTrue(res.message)
            self.assertIsNone(res.id)
        self.assertIn("lowercase", failures[0].message)
        self.assertIn("author", failures[1].message.lower())
        self.assertIn("summary", failures[3].message.lower())
        self.assertIn("# Title", failures[4].message)
        self.assertEqual(snapshot(self.memory), before)
        self.assertFalse((self.memory / "history").exists())

        empty_dir = Path(self.tmp.name) / "not-a-memory"
        empty_dir.mkdir()
        res = guard.note(empty_dir, "new-page", "codex", NEW_BODY, summary="s", now=NOW)
        self.assertFalse(res.ok)
        self.assertEqual(list(empty_dir.iterdir()), [])

    def test_no_change_is_a_noop(self):
        first = self.create_note()
        self.assertTrue(first.ok)
        log_before = self.read_log()
        again = self.create_note()
        self.assertTrue(again.ok)
        self.assertIn("No changes made", again.message)
        self.assertIsNone(again.id)
        self.assertEqual(len(guard.history(self.memory)), 1)
        self.assertEqual(self.read_log(), log_before)

    def test_undo_newly_created_page(self):
        res = self.create_note()
        path = self.memory / "pages" / "quotes.md"
        text = path.read_text(encoding="utf-8")
        reverted = guard.undo(self.memory, res.id, "codex", now=NOW)
        self.assertTrue(reverted.ok, reverted.message)
        self.assertFalse(path.exists())
        self.assertIsNone(page.read_index(self.memory).locate("quotes"))
        self.assertTrue((self.memory / "history" / "objects" / guard.digest(text)).is_file())
        latest = guard.history(self.memory)[0]
        self.assertEqual(latest["id"], reverted.id)
        self.assertEqual(latest["action"], "undo")
        self.assertEqual(latest["undoes"], res.id)
        self.assertEqual(latest["before"], guard.digest(text))
        self.assertIsNone(latest["after"])
        self.assertEqual(len(guard.history(self.memory)), 2)
        self.assertIn(
            "## [2026-12-06 10:30] undo | Quotes\nBy codex. Undoes edit %s by claude-code." % res.id,
            self.read_log(),
        )

    def test_undo_edit_restores_exact_bytes(self):
        original = self.how_we_work.read_bytes()
        res = guard.note(self.memory, "how-we-work", "claude-code", append="No filler.", now=NOW)
        self.assertNotEqual(self.how_we_work.read_bytes(), original)
        reverted = guard.undo(self.memory, res.id, "claude-code", now=NOW)
        self.assertTrue(reverted.ok, reverted.message)
        self.assertEqual(self.how_we_work.read_bytes(), original)
        self.assertEqual(page.read_index(self.memory).section_of("how-we-work"), "Always read")

    def test_cannot_undo_out_of_order_after_newer_edit(self):
        original = self.how_we_work.read_bytes()
        one = guard.note(self.memory, "how-we-work", "codex", append="One.", now=NOW)
        two = guard.note(self.memory, "how-we-work", "codex", append="Two.", now=NOW)
        self.assertTrue(one.ok and two.ok)
        with_two = self.how_we_work.read_bytes()
        reverted = guard.undo(self.memory, one.id, "codex", now=NOW)
        self.assertFalse(reverted.ok)
        self.assertIn("modified after", reverted.message)
        self.assertEqual(self.how_we_work.read_bytes(), with_two)
        self.assertTrue(guard.undo(self.memory, two.id, "codex", now=NOW).ok)
        self.assertTrue(guard.undo(self.memory, one.id, "codex", now=NOW).ok)
        self.assertEqual(self.how_we_work.read_bytes(), original)
        self.assertFalse(guard.undo(self.memory, one.id, "codex", now=NOW).ok)

    def test_undo_without_id_skips_already_undone(self):
        self.assertTrue(self.create_note(name="one", body="# One\n").ok)
        self.assertTrue(self.create_note(name="two", body="# Two\n").ok)
        first = guard.undo(self.memory, None, "codex", now=NOW)
        self.assertTrue(first.ok, first.message)
        self.assertEqual(first.page, "two")
        self.assertTrue((self.memory / "pages" / "one.md").exists())
        self.assertFalse((self.memory / "pages" / "two.md").exists())
        second = guard.undo(self.memory, None, "codex", now=NOW)
        self.assertTrue(second.ok, second.message)
        self.assertEqual(second.page, "one")
        self.assertFalse((self.memory / "pages" / "one.md").exists())
        self.assertFalse(guard.undo(self.memory, None, "codex", now=NOW).ok)

    def test_stale_lock_is_broken(self):
        folder = self.memory / "history"
        folder.mkdir()
        lock_file = folder / ".lock"
        lock_file.write_text("123", encoding="utf-8")
        old_ts = time.time() - 120
        os.utime(str(lock_file), (old_ts, old_ts))
        res = self.create_note()
        self.assertTrue(res.ok, res.message)
        self.assertFalse(lock_file.exists())

    def test_lock_reentrant_same_thread_and_blocks_other_thread(self):
        lock_file = self.memory / guard.HISTORY_DIR / guard.LOCK_FILE
        other_results = []
        with guard.lock(self.memory):
            with guard.lock(self.memory):
                self.assertTrue(lock_file.exists())
            self.assertTrue(lock_file.exists())

            def other_thread():
                try:
                    with guard.lock(self.memory):
                        other_results.append("entered")
                except guard.BusyError:
                    other_results.append("busy")

            with mock.patch.object(guard, "LOCK_WAIT", 0.0):
                thread = threading.Thread(target=other_thread)
                thread.start()
                thread.join()
        self.assertEqual(other_results, ["busy"])
        self.assertFalse(lock_file.exists())

    def test_fresh_lock_causes_busy_failure(self):
        folder = self.memory / "history"
        folder.mkdir()
        lock_file = folder / ".lock"
        lock_file.write_text("123", encoding="utf-8")
        with mock.patch.object(guard, "LOCK_WAIT", 0.3):
            res = self.create_note()
        self.assertFalse(res.ok)
        self.assertIn("another agent is currently writing", res.message)
        self.assertFalse((self.memory / "pages" / "quotes.md").exists())
        self.assertTrue(lock_file.exists())
        self.assertEqual(guard.history(self.memory), [])

    def test_section_argument_cannot_inject_index_lines(self):
        res = guard.note(
            self.memory,
            "quotes",
            "codex",
            NEW_BODY,
            summary="Validity",
            section="Stuff\n- [[fake]] — injected\n## Always read",
            now=NOW,
        )
        self.assertTrue(res.ok)
        idx = page.read_index(self.memory)
        self.assertNotIn("fake", idx.names())
        self.assertEqual(idx.names("Always read"), ["how-we-work"])
        self.assertEqual(sum(1 for title, _ in idx.sections if page.is_always_read(title)), 1)

    def test_directory_named_like_page_does_not_crash_readers(self):
        (self.memory / "pages" / "subdir.md").mkdir()
        self.assertNotIn("subdir", page.pages(self.memory))
        self.assertIsNotNone(health.check(self.memory))

    def test_malformed_history_lines_are_skipped(self):
        guard.note(self.memory, "quotes", "codex", NEW_BODY, summary="Validity", now=NOW)
        with open(str(self.memory / "history" / "log.jsonl"), "a", encoding="utf-8") as fh:
            fh.write('{"id": 5, "page": ["x"], "action": null}\nnot json\n[1]\n')
        self.assertEqual(len(guard.history(self.memory)), 1)
        self.assertTrue(guard.collect(self.memory, "owner", now=NOW).ok)


COFFEE = """---
summary: Coffee preferences
updated: 2026-01-01
authors: [codex]
---

# Coffee

Drinks it without sugar.

- Grind: fine (expires 2027-03-31)
"""


class ReplaceFactViaGuardTests(unittest.TestCase):
    common_setup = GuardTests.setUp
    tearDown = GuardTests.tearDown
    read_log = GuardTests.read_log

    def setUp(self):
        self.common_setup()
        self.coffee = self.memory / "pages" / "coffee.md"
        self.coffee.write_bytes(COFFEE.encode("utf-8"))
        with open(str(self.memory / "index.md"), "a", encoding="utf-8") as fh:
            fh.write("\n- [[coffee]] — Coffee preferences\n")

    def body(self) -> str:
        return page.read(self.coffee).body

    def test_replaces_with_new_line(self):
        res = guard.note(
            self.memory,
            "coffee",
            "claude-code",
            replace="GRIND",
            with_line="Grind: medium",
            until="2026-12-01",
            requested=True,
            now=NOW,
        )
        self.assertTrue(res.ok, res.message)
        self.assertFalse(res.created)
        self.assertEqual(
            self.body(),
            "# Coffee\n\nDrinks it without sugar.\n\n- Grind: medium\n\n## Before\n\n- Until 2026-12-01: Grind: fine",
        )
        loaded = page.read(self.coffee)
        self.assertEqual(loaded.fields["updated"], "2026-12-06")
        self.assertEqual(loaded.authors, ["codex", "claude-code"])
        self.assertEqual(loaded.summary, "Coffee preferences")
        self.assertIn("By claude-code, requested by owner. Updated: 'GRIND'.", self.read_log())
        entry = guard.history(self.memory)[0]
        self.assertEqual((entry["id"], entry["action"], entry["page"]), (res.id, "note", "coffee"))
        self.assertEqual(entry["before"], guard.digest(COFFEE))
        self.assertEqual(entry["after"], guard.digest(self.coffee.read_text(encoding="utf-8")))
        self.assertIn("- [[coffee]] — Coffee preferences", (self.memory / "index.md").read_text(encoding="utf-8"))
        self.assertFalse((self.memory / "history" / ".lock").exists())

    def test_retires_without_replacement_using_today_date(self):
        res = guard.note(self.memory, "coffee", "codex", replace="without sugar", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(
            self.body(),
            "# Coffee\n\n- Grind: fine (expires 2027-03-31)\n\n## Before\n\n"
            "- Until 2026-12-06: Drinks it without sugar.",
        )
        self.assertIn("By codex, on its own. Retired: 'without sugar'.", self.read_log())

    def test_custom_why_preserved_and_long_snippet_truncated(self):
        guard.note(self.memory, "coffee", "codex", replace="without sugar", why="Now takes honey", now=NOW)
        self.assertIn("By codex, on its own. Now takes honey", self.read_log())
        long_line = "Grind: fine " + "x" * 200
        self.assertTrue(guard.note(self.memory, "coffee", "codex", append=long_line, now=NOW).ok)
        guard.note(self.memory, "coffee", "codex", replace=long_line, with_line="Other", now=NOW)
        last_line = self.read_log().rstrip().splitlines()[-1]
        self.assertIn("…'", last_line)
        self.assertLess(len(last_line), 140)

    def test_new_line_passes_through_redactor(self):
        secret = "Q7" + "xYz4" * 6
        res = guard.note(self.memory, "coffee", "codex", replace="grind", with_line="Grind: API_KEY=%s" % secret, now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.redacted, [redact.ASSIGNED])
        for p in self.memory.rglob("*"):
            if p.is_file():
                self.assertNotIn(secret, p.read_bytes().decode("utf-8", errors="replace"), p.name)

    def test_undo_replace(self):
        res = guard.note(self.memory, "coffee", "codex", replace="grind", with_line="Grind: medium", now=NOW)
        self.assertTrue(res.ok, res.message)
        reverted = guard.undo(self.memory, res.id, "codex", now=NOW)
        self.assertTrue(reverted.ok, reverted.message)
        self.assertEqual(self.coffee.read_bytes(), COFFEE.encode("utf-8"))

    def test_replace_rejections_write_nothing(self):
        before = snapshot(self.memory)
        failures = [
            guard.note(self.memory, "coffee", "codex", "# Coffee\n", replace="grind", now=NOW),
            guard.note(self.memory, "coffee", "codex", append="More.", replace="grind", now=NOW),
            guard.note(self.memory, "missing", "codex", replace="grind", summary="s", now=NOW),
            guard.note(self.memory, "coffee", "codex", replace="green tea", now=NOW),
            guard.note(self.memory, "coffee", "codex", replace="n", now=NOW),
            guard.note(self.memory, "coffee", "codex", replace="grind", until="yesterday", now=NOW),
            guard.note(self.memory, "coffee", "codex", replace="grind", with_line="  ", now=NOW),
            guard.note(self.memory, "coffee", "codex", replace="  ", now=NOW),
            guard.note(self.memory, "coffee", "codex", with_line="Grind: medium", now=NOW),
            guard.note(self.memory, "coffee", "", replace="grind", now=NOW),
        ]
        for res in failures:
            self.assertFalse(res.ok)
            self.assertTrue(res.message)
            self.assertIsNone(res.id)
        self.assertIn("without a full body", failures[0].message)
        self.assertIn("without a full body", failures[1].message)
        self.assertIn("does not exist", failures[2].message)
        self.assertIn("No line", failures[3].message)
        self.assertIn("matches 2 lines", failures[4].message)
        self.assertIn("YYYY-MM-DD", failures[5].message)
        self.assertIn("empty", failures[6].message)
        self.assertIn("Missing text", failures[7].message)
        self.assertIn("`--replace`", failures[8].message)
        self.assertIn("author", failures[9].message.lower())
        after = {k: v for k, v in snapshot(self.memory).items() if k != "history"}
        self.assertEqual(after, before)

    def test_replace_applies_against_locked_text(self):
        original_lock = guard.lock
        concurrent = []
        first_wait = [True]

        @contextmanager
        def wrapped_lock(memory, path=None):
            if first_wait[0]:
                first_wait[0] = False
                concurrent.append(
                    guard.note(
                        self.memory,
                        "coffee",
                        "codex",
                        replace="without sugar",
                        with_line="Drinks it with honey.",
                        now=NOW,
                    )
                )
            with original_lock(memory, path):
                yield

        with mock.patch.object(guard, "lock", wrapped_lock):
            res = guard.note(
                self.memory,
                "coffee",
                "claude-code",
                replace="with honey",
                with_line="Drinks it with cinnamon.",
                now=NOW,
            )
        self.assertTrue(concurrent[0].ok, concurrent[0].message)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(
            self.body(),
            "# Coffee\n\nDrinks it with cinnamon.\n\n- Grind: fine (expires 2027-03-31)\n\n"
            "## Before\n\n- Until 2026-12-06: Drinks it with honey.\n"
            "- Until 2026-12-06: Drinks it without sugar.",
        )
        self.assertEqual(guard.history(self.memory)[0]["before"], guard.history(self.memory)[1]["after"])

    def test_always_read_replace_queues_proposal(self):
        self.assertIn("replace", inspect.signature(gate.note).parameters)
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        (self.memory / "settings.json").write_text('{"owner": "ana"}', encoding="utf-8")
        before = self.how_we_work.read_bytes()
        res = gate.note(
            self.memory,
            "how-we-work",
            "codex",
            replace="plain language",
            with_line="Respond concisely and directly.",
            home=home,
            env={},
            now=NOW,
        )
        self.assertTrue(res.ok, res.message)
        self.assertIsNone(res.id)
        self.assertTrue(res.proposal)
        self.assertEqual(self.how_we_work.read_bytes(), before)
        self.assertTrue(proposals.accept(self.memory, res.proposal, "ana").ok)
        self.assertEqual(
            page.read(self.how_we_work).body,
            "# How We Work\n\nRespond concisely and directly.\n\n## Before\n\n"
            "- Until 2026-12-06: Respond in plain language.\n"
            "- Until 2025-12-01: responded in bullet fragments.",
        )


class RedactorTests(unittest.TestCase):
    def test_redacts_assigned_secret_preserving_var_name(self):
        val = "Q7" + "xYz4" * 6
        self.assertEqual(redact.redact("API_KEY=%s" % val), ("API_KEY=[secret redacted]", [redact.ASSIGNED]))
        self.assertEqual(redact.redact('token: "%s"' % val), ('token: "[secret redacted]"', [redact.ASSIGNED]))

    def test_redacts_entire_private_key_block(self):
        start, end = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
        text, kinds = redact.redact("before\n%s\nMIIabc/def+ghi\n%s\nafter" % (start, end))
        self.assertEqual(text, "before\n[secret redacted]\nafter")
        self.assertEqual(kinds, ["private key"])

    def test_ignores_paths_dates_digests_and_env_var_names(self):
        text = (
            "Notes live at /mnt/drive/work/tools/github-main/README.md and in ~/.agents/secrets. "
            "Meeting on 2026-12-06. Digest is 0123456789abcdef. "
            "Path key: tools/github-main/README.md. Token var: GITHUB_PERSONAL_TOKEN. "
            "La clave del asunto es entender bien."
        )
        self.assertEqual(redact.redact(text), (text, []))

    def test_redacts_urls_bearer_provider_tokens_and_passwords(self):
        cases = {
            redact.PASSWORD: "password: Hola1234",
            redact.IN_URL: "postgres://admin:S3cretPass99@db.example.test:5432/app",
            "bearer token": "Authorization: Bearer abcdEFGH1234ijklMNOP5678",
            "service token": "hf_" + "aBcD1234" * 4 + "ab",
            redact.ASSIGNED: "STRIPE_SECRET_KEY=" + "Q7xYz4" * 4,
        }
        for expected_kind, sample in cases.items():
            cleaned, kinds = redact.redact(sample)
            self.assertEqual(kinds, [expected_kind], sample)
            self.assertIn(redact.REDACTED, cleaned)
        self.assertEqual(
            redact.redact("postgres://admin:S3cretPass99@db.example.test/app")[0],
            "postgres://admin:[secret redacted]@db.example.test/app",
        )
        self.assertEqual(
            redact.redact("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")[1],
            [redact.ASSIGNED],
        )

    def test_redacts_unlabeled_high_entropy_strings(self):
        with_slashes = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY"
        mixed = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH"
        hex_str = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
        for sample in (with_slashes, mixed, hex_str):
            cleaned, kinds = redact.redact("Pasted here: %s and moved on." % sample)
            self.assertEqual(kinds, [redact.HIGH_ENTROPY], sample)
            self.assertEqual(cleaned, "Pasted here: [secret redacted] and moved on.")

    def test_ignores_git_digests_and_long_slash_paths(self):
        sha = "3f2a9c0d1e4b5a6978879605f4e3d2c1b0a99887"
        text = (
            "Merged in commit %s. sha256: %s%s. Digest (%s) matches archive. Lives in "
            "Projects/BigClient/DigitalApps/SystemV2/Sources and at "
            "https://site.example.test/Docs/UserGuide2026/ChapterOneFinalVersion."
            % (sha, sha, sha[:24], sha)
        )
        self.assertEqual(redact.redact(text), (text, []))
        self.assertEqual(redact.redact("Use %s to log in." % sha)[1], [redact.HIGH_ENTROPY])

    def test_ignores_prose_about_passwords(self):
        text = (
            "Password: pending. Password: none. Repo at ssh://git@host.example:22/team/app and "
            "panel https://panel.example.test:8443/login. Bearer is the header scheme. "
            "max_tokens: 4096. Contraseña: en gestor."
        )
        self.assertEqual(redact.redact(text), (text, []))

    def test_secret_kind_distinguishes_env_names_from_values(self):
        self.assertEqual(redact.secret_kind("Token var: GITHUB_PERSONAL_TOKEN"), "")
        self.assertEqual(redact.secret_kind("password: Hola1234"), redact.PASSWORD)
        self.assertEqual(redact.secret_kind("contraseña: Hola1234"), redact.PASSWORD)

    def test_health_detects_secrets_in_pages(self):
        self.assertIs(health.secret_kind, redact.secret_kind)
        with tempfile.TemporaryDirectory() as tmp:
            memory = Path(tmp)
            (memory / "pages").mkdir()
            (memory / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
            (memory / "pages" / "x.md").write_text(
                "---\nsummary: s\nupdated: 2026-12-06\nauthors: [codex]\n---\n\n# X\n\nghp_%s\n"
                % ("A1b2C3d4E5" * 4),
                encoding="utf-8",
            )
            report = health.check(memory)
            self.assertEqual(len(report.secrets), 1)
            self.assertIn("GitHub token", report.secrets[0])
            self.assertIn("pages/x.md, line 9", report.secrets[0])


class CollectManualEditsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# How this works\n", encoding="utf-8")
        (self.memory / "index.md").write_bytes(INDEX.encode("utf-8"))
        (self.memory / "log.md").write_bytes("# Log\n\nAppend-only.\n".encode("utf-8"))
        self.how_we_work = self.memory / "pages" / "how-we-work.md"
        self.how_we_work.write_bytes(HOW_WE_WORK.encode("utf-8"))

    def tearDown(self):
        self.tmp.cleanup()

    def manual(self):
        return [(item.page, item.kind) for item in guard.manual_changes(self.memory)]

    def read_log(self) -> str:
        return (self.memory / "log.md").read_bytes().decode("utf-8")

    def write_page(self, name: str, text: str) -> Path:
        path = self.memory / "pages" / (name + ".md")
        path.write_bytes(text.encode("utf-8"))
        return path

    def baseline(self):
        res = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        return res

    def test_first_collect_records_baseline_without_modifying_files(self):
        self.assertFalse(guard.has_snapshot(self.memory))
        self.assertEqual(self.manual(), [])
        idx_bytes = (self.memory / "index.md").read_bytes()
        log_text = self.read_log()

        res = self.baseline()
        self.assertIn("Initial baseline", res.message)
        self.assertIn("(1 pages)", res.message)
        self.assertIsNone(res.id)
        self.assertTrue(guard.has_snapshot(self.memory))
        self.assertEqual(self.how_we_work.read_bytes(), HOW_WE_WORK.encode("utf-8"))
        self.assertEqual((self.memory / "index.md").read_bytes(), idx_bytes)
        self.assertEqual(self.read_log(), log_text)

        entries = guard.history(self.memory)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "snapshot")
        self.assertEqual(entries[0]["page"], "how-we-work")
        self.assertIsNone(entries[0]["before"])
        self.assertEqual(entries[0]["after"], guard.digest(HOW_WE_WORK))
        self.assertTrue((self.memory / "history" / "objects" / guard.digest(HOW_WE_WORK)).is_file())
        self.assertEqual(self.manual(), [])

        self.assertFalse(guard.undo(self.memory, None, "codex", now=NOW).ok)
        self.assertFalse(guard.undo(self.memory, entries[0]["id"], "codex", now=NOW).ok)

        again = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(again.ok)
        self.assertEqual(again.message, "No manual edits found.")
        self.assertIsNone(again.id)
        self.assertEqual(len(guard.history(self.memory)), 1)

    def test_initial_snapshot_with_prior_notes_keeps_pages_untouched(self):
        self.write_page("recipes", "---\nsummary: Bread\nupdated: 2026-01-01\nauthors: [codex]\n---\n\n# Recipes\n")
        self.write_page("travel", "---\nsummary: Routes\nupdated: 2026-01-01\nauthors: [codex]\n---\n\n# Travel\n")
        res = guard.note(self.memory, "how-we-work", "codex", append="No filler.", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertFalse(guard.has_snapshot(self.memory))
        self.assertEqual(self.manual(), [])
        before = {p.name: p.read_bytes() for p in (self.memory / "pages").glob("*.md")}

        first = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(first.ok, first.message)
        self.assertIn("(2 pages)", first.message)
        self.assertEqual({p.name: p.read_bytes() for p in (self.memory / "pages").glob("*.md")}, before)
        snaps = [e["page"] for e in guard.history(self.memory) if e["action"] == "snapshot"]
        self.assertEqual(sorted(snaps), ["recipes", "travel"])
        self.assertTrue((self.memory / "history" / "snapshot").is_file())
        self.assertTrue(guard.has_snapshot(self.memory))
        self.assertEqual(self.manual(), [])

        self.write_page("travel", "---\nsummary: Routes\n---\n\n# Travel\n\nBy train.\n")
        self.assertEqual(self.manual(), [("travel", "edited")])

    def test_initial_snapshot_on_empty_memory_writes_marker(self):
        self.how_we_work.unlink()
        res = guard.take_snapshot(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertIn("(0 pages)", res.message)
        self.assertEqual((self.memory / "history" / "snapshot").read_bytes(), b"2026-12-06 10:30\n")
        self.assertTrue(guard.has_snapshot(self.memory))
        self.assertEqual(guard.history(self.memory), [])
        self.write_page("recipes", "# Recipes\n")
        self.assertEqual(self.manual(), [("recipes", "new")])

    def test_guard_notes_do_not_show_as_manual(self):
        self.baseline()
        res = guard.note(self.memory, "how-we-work", "codex", append="No filler.", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.manual(), [])

    def test_collect_edited_page(self):
        self.baseline()
        edited = HOW_WE_WORK.replace("Respond in plain language.", "Respond in plain language, concisely.")
        self.how_we_work.write_bytes(edited.encode("utf-8"))
        self.assertEqual(self.manual(), [("how-we-work", "edited")])

        res = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.message, "Collected 1 page edited manually.")
        self.assertEqual(res.warnings, [])
        loaded = page.read(self.how_we_work)
        self.assertEqual(loaded.authors, ["codex", "owner"])
        self.assertEqual(loaded.fields["updated"], "2026-12-06")
        self.assertEqual(loaded.summary, "Style and language")
        self.assertIn("concisely", loaded.body)
        self.assertEqual(page.read_index(self.memory).section_of("how-we-work"), "Always read")
        self.assertTrue(
            self.read_log().endswith("## [2026-12-06 10:30] collect | How We Work\nBy owner. Collected manual edits.\n")
        )

        latest = guard.history(self.memory)[0]
        self.assertEqual(latest["id"], res.id)
        self.assertEqual(latest["action"], "collect")
        self.assertEqual(latest["before"], guard.digest(HOW_WE_WORK))
        text = self.how_we_work.read_bytes().decode("utf-8")
        self.assertEqual(latest["after"], guard.digest(text))
        self.assertTrue((self.memory / "history" / "objects" / guard.digest(text)).is_file())
        self.assertEqual(self.manual(), [])

    def test_collect_new_and_removed_pages(self):
        self.baseline()
        recipes = self.write_page("recipes", "# Recipes\n\nHomemade bread. See [[how-we-work]].\n")
        self.how_we_work.unlink()
        self.assertEqual(self.manual(), [("how-we-work", "removed"), ("recipes", "new")])

        res = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.message, "Collected 1 page new and 1 removed.")
        self.assertEqual(res.warnings, ["Page 'recipes' is missing a summary."])
        loaded = page.read(recipes)
        self.assertEqual(loaded.authors, ["owner"])
        self.assertEqual(loaded.fields["updated"], "2026-12-06")
        self.assertEqual(loaded.body, "# Recipes\n\nHomemade bread. See [[how-we-work]].")
        idx = page.read_index(self.memory)
        self.assertEqual(idx.section_of("recipes"), "Other")
        self.assertIsNone(idx.locate("how-we-work"))
        log_text = self.read_log()
        self.assertIn("collect | Recipes\nBy owner. New page created manually.", log_text)
        self.assertIn("collect | How We Work\nBy owner. Page removed manually; previous text remains in history.", log_text)

        entries = {e["page"]: e for e in guard.history(self.memory) if e["action"] == "collect"}
        self.assertIsNone(entries["recipes"]["before"])
        self.assertEqual(entries["how-we-work"]["before"], guard.digest(HOW_WE_WORK))
        self.assertIsNone(entries["how-we-work"]["after"])
        self.assertEqual(self.manual(), [])

    def test_skips_invalid_slug_when_collecting(self):
        self.baseline()
        bad = self.write_page("Bad Name", "# Bad\n")
        res = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(len(res.warnings), 1)
        self.assertIn("Bad Name", res.warnings[0])
        self.assertEqual(bad.read_bytes(), b"# Bad\n")
        self.assertIsNone(res.id)

    def test_redacts_secrets_in_manual_edits(self):
        self.baseline()
        secret = "Q7" + "xYz4" * 6
        self.how_we_work.write_bytes((HOW_WE_WORK + "\nAPI_KEY=%s\n" % secret).encode("utf-8"))
        res = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.redacted, [redact.ASSIGNED])
        self.assertIn("Redacted", res.message)
        self.assertIn("API_KEY=[secret redacted]", self.how_we_work.read_bytes().decode("utf-8"))
        for p in self.memory.rglob("*"):
            if p.is_file():
                self.assertNotIn(secret, p.read_bytes().decode("utf-8", errors="replace"), p.name)

    def test_undo_collected_edits(self):
        self.baseline()
        original = self.how_we_work.read_bytes()
        self.how_we_work.write_bytes(HOW_WE_WORK.replace("plain language", "short sentences").encode("utf-8"))
        recipes = self.write_page("recipes", "---\nsummary: Bread\n---\n\n# Recipes\n")
        res = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)

        first = guard.undo(self.memory, None, "owner", now=NOW)
        self.assertTrue(first.ok, first.message)
        self.assertEqual(first.page, "recipes")
        self.assertFalse(recipes.exists())
        second = guard.undo(self.memory, None, "owner", now=NOW)
        self.assertTrue(second.ok, second.message)
        self.assertEqual(second.page, "how-we-work")
        self.assertEqual(self.how_we_work.read_bytes(), original)
        self.assertEqual(self.manual(), [])
        self.assertFalse(guard.undo(self.memory, None, "owner", now=NOW).ok)

    def test_undo_manual_removal_restores_page(self):
        self.baseline()
        self.how_we_work.unlink()
        res = guard.collect(self.memory, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        reverted = guard.undo(self.memory, res.id, "owner", now=NOW)
        self.assertTrue(reverted.ok, reverted.message)
        self.assertEqual(self.how_we_work.read_bytes(), HOW_WE_WORK.encode("utf-8"))
        self.assertIsNotNone(page.read_index(self.memory).locate("how-we-work"))
        self.assertEqual(self.manual(), [])


if __name__ == "__main__":
    unittest.main()

"""Tests for line-level provenance, expiring facts, and unseen agent changes."""
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from memboard import guard, layout, provenance

INDEX = """# Index

One line per page.

## Always read

- [[how-to-work]] — Tone and language

## Other
"""

HOW_TO_WORK = """---
summary: Tone and language
updated: 2026-01-01
authors: [codex]
---

# How to work

Respond concisely in English.
"""

RULES = "# Rules\n\nOne.\nTwo.\nThree.\n"

DEADLINES = """---
summary: Deadlines
updated: 2026-12-01
authors: [codex]
---

# Deadlines

- Hosting contract (expires 2026-12-01)
- Quote sent (until 2026-12-10).
- Annual insurance (expires on 31-01-2027)
- Domain renewal (expires 2027-06-01)
- Invalid date (expires 2026-02-30)
- Inline code: `(expires 2026-12-02)`

```
- Inside fence (expires 2026-12-03)
```

## Before

- Old contract (expires 2026-11-01)
"""

OWNER = "ana"


def ts(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, 0)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# Rules\n", encoding="utf-8")
        (self.memory / "index.md").write_text(INDEX, encoding="utf-8")
        (self.memory / "log.md").write_text("# Log\n", encoding="utf-8")
        (self.memory / "pages" / "how-to-work.md").write_bytes(HOW_TO_WORK.encode("utf-8"))

    def tearDown(self):
        self.tmp.cleanup()

    def note(self, name, author, now, **kwargs):
        res = guard.note(self.memory, name, author, now=now, **kwargs)
        self.assertTrue(res.ok, res.message)
        self.assertIsNotNone(res.id)
        return res


class ProvenanceTests(Base):
    def test_snapshot_and_two_agent_appends(self):
        self.assertTrue(guard.take_snapshot(self.memory, "claude-code", now=ts(1, 9)))
        one = self.note("how-to-work", "claude-code", ts(2, 10), append="Keep technical terms accurate.")
        two = self.note(
            "how-to-work", "codex", ts(3, 11), append="Never push without asking.", why="Git safety rule",
        )

        spans = provenance.for_page(self.memory, "how-to-work")
        self.assertEqual([(s.start_line, s.end_line) for s in spans], [(1, 4), (5, 6), (7, 7)])

        old, first, second = spans
        self.assertTrue(old.pre_history)
        self.assertEqual(old.author, "")
        self.assertEqual(old.action, "snapshot")
        self.assertEqual(old.text, "# How to work\n\nRespond concisely in English.\n")

        self.assertFalse(first.pre_history)
        self.assertEqual(first.author, "claude-code")
        self.assertEqual(first.id, one.id)
        self.assertEqual(first.action, "note")
        self.assertEqual(first.when, "2026-12-02 10:00")
        self.assertEqual(first.text, "Keep technical terms accurate.\n")

        self.assertEqual(second.author, "codex")
        self.assertEqual(second.id, two.id)
        self.assertEqual(second.why, "Git safety rule")
        self.assertEqual(second.text, "Never push without asking.")

        summary = provenance.page_summary(self.memory, "how-to-work")
        self.assertEqual(summary["by_author"], {"claude-code": 1, "codex": 1})
        self.assertEqual(summary["unknown_origin"], 2)
        self.assertEqual(summary["manual"], 0)
        self.assertEqual(len(summary["spans"]), 3)
        self.assertEqual(summary["spans"][2]["author"], "codex")

    def test_editing_single_line_credits_only_that_line(self):
        first = self.note("rules", "claude-code", ts(2, 10), body=RULES, summary="Rules")
        second = self.note("rules", "codex", ts(3, 10), body=RULES.replace("Two.", "TWO."))
        spans = provenance.for_page(self.memory, "rules")
        self.assertEqual(
            [(s.start_line, s.end_line, s.id) for s in spans],
            [(1, 3, first.id), (4, 4, second.id), (5, 5, first.id)],
        )
        self.assertEqual(spans[1].text, "TWO.")

    def test_undo_restores_prior_attribution(self):
        first = self.note("rules", "claude-code", ts(2, 10), body=RULES, summary="Rules")
        second = self.note("rules", "codex", ts(3, 10), body=RULES.replace("Two.", "TWO."))
        undone = guard.undo(self.memory, second.id, "codex", now=ts(4, 10))
        self.assertTrue(undone.ok, undone.message)
        spans = provenance.for_page(self.memory, "rules")
        self.assertEqual([(s.start_line, s.end_line, s.id) for s in spans], [(1, 5, first.id)])
        self.assertEqual(spans[0].author, "claude-code")

    def test_uncollected_manual_edit_attributed_then_collected(self):
        self.assertTrue(guard.take_snapshot(self.memory, "claude-code", now=ts(1, 9)))
        first = self.note("rules", "claude-code", ts(2, 10), body=RULES, summary="Rules")
        fpath = self.memory / "pages" / "rules.md"
        fpath.write_bytes(fpath.read_bytes().replace(b"Two.", b"Two and a half."))

        spans = provenance.for_page(self.memory, "rules")
        self.assertEqual(
            [(s.start_line, s.end_line, s.action) for s in spans],
            [(1, 3, "note"), (4, 4, "manual"), (5, 5, "note")],
        )
        self.assertEqual(spans[1].id, "")
        self.assertEqual(spans[1].author, "")
        self.assertEqual(spans[0].id, first.id)
        self.assertEqual(provenance.page_summary(self.memory, "rules")["manual"], 1)

        collected = guard.collect(self.memory, "claude-code", now=ts(3, 10))
        self.assertTrue(collected.ok, collected.message)
        spans = provenance.for_page(self.memory, "rules")
        self.assertEqual(
            [(s.start_line, s.end_line, s.action) for s in spans],
            [(1, 3, "note"), (4, 4, "collect"), (5, 5, "note")],
        )

    def test_nonexistent_or_invalid_page(self):
        self.assertEqual(provenance.for_page(self.memory, "missing"), [])
        self.assertEqual(provenance.for_page(self.memory, "Bad Name"), [])


class ExpiringTests(Base):
    def setUp(self):
        super().setUp()
        (self.memory / "pages" / "deadlines.md").write_bytes(DEADLINES.encode("utf-8"))

    def test_expired_and_upcoming_within_default_window(self):
        items = provenance.expiring(self.memory, today=date(2026, 12, 6))
        self.assertEqual(
            [(x.page, x.date, x.days, x.expired) for x in items],
            [("deadlines", "2026-12-01", -5, True), ("deadlines", "2026-12-10", 4, False)],
        )
        self.assertEqual(items[0].line, 3)
        self.assertEqual(items[0].text, "- Hosting contract (expires 2026-12-01)")

    def test_all_markers_when_warn_days_is_none(self):
        items = provenance.expiring(self.memory, today=date(2026, 12, 6), warn_days=None)
        self.assertEqual([x.date for x in items], ["2026-12-01", "2026-12-10", "2027-01-31", "2027-06-01"])
        self.assertEqual(items[2].days, 56)

    def test_longer_warning_window(self):
        items = provenance.expiring(self.memory, today=date(2026, 12, 6), warn_days=60)
        self.assertEqual([x.date for x in items], ["2026-12-01", "2026-12-10", "2027-01-31"])


class UnseenTests(Base):
    def test_without_marker_lists_agent_changes_only(self):
        self.assertTrue(guard.take_snapshot(self.memory, "claude-code", now=ts(1, 9)))
        agent_edit = self.note(
            "quotes", "claude-code", ts(2, 10), body="# Quotes\n\nTen days.\n", summary="Quotes", requested=True,
        )
        self.note("notes", OWNER, ts(2, 11), body="# Notes\n\nOwner note.\n", summary="Notes")
        items = provenance.unseen(self.memory, OWNER)
        self.assertEqual([e["id"] for e in items], [agent_edit.id])
        entry = items[0]
        self.assertEqual(entry["author"], "claude-code")
        self.assertEqual(entry["action"], "note")
        self.assertEqual(entry["page"], "quotes")
        self.assertEqual(entry["title"], "Quotes")
        self.assertTrue(entry["new"])
        self.assertIn(entry["requested"], (None, True))
        self.assertTrue(entry["undoable"])
        self.assertFalse(entry["always_read"])

    def test_mark_seen_clears_unseen_list(self):
        self.note("quotes", "claude-code", ts(2, 10), body="# Quotes\n\nTen days.\n", summary="Quotes")
        self.assertIsNone(provenance.last_seen(self.memory))
        ok, msg = provenance.mark_seen(self.memory, OWNER, now=ts(2, 12, 5))
        self.assertTrue(ok, msg)
        self.assertIn("12:05", msg)
        marker = provenance.last_seen(self.memory)
        self.assertEqual(marker["until"], guard.history(self.memory, 1)[0]["id"])
        self.assertEqual(marker["when"], "2026-12-02 12:05")
        self.assertEqual(marker["author"], OWNER)
        self.assertEqual(provenance.unseen(self.memory, OWNER), [])

    def test_mark_seen_without_history_does_not_write(self):
        ok, msg = provenance.mark_seen(self.memory, OWNER, now=ts(2, 12))
        self.assertFalse(ok)
        self.assertTrue(msg)
        self.assertFalse(layout.history_seen_path(self.memory).exists())

    def test_change_and_its_undo_cancel_each_other(self):
        self.note("quotes", "claude-code", ts(2, 10), body="# Quotes\n\nTen days.\n", summary="Quotes")
        self.assertTrue(provenance.mark_seen(self.memory, OWNER, now=ts(2, 12))[0])
        edit = self.note("quotes", "codex", ts(3, 10), body="# Quotes\n\nFifteen days.\n")
        undone = guard.undo(self.memory, edit.id, "codex", now=ts(3, 11))
        self.assertTrue(undone.ok, undone.message)
        self.assertEqual(provenance.unseen(self.memory, OWNER), [])

    def test_undo_of_previously_seen_change_still_shows(self):
        seen_edit = self.note("quotes", "claude-code", ts(2, 10), body="# Quotes\n\nTen days.\n", summary="Quotes")
        self.assertTrue(provenance.mark_seen(self.memory, OWNER, now=ts(2, 12))[0])
        undone = guard.undo(self.memory, seen_edit.id, "codex", now=ts(3, 11))
        self.assertTrue(undone.ok, undone.message)
        items = provenance.unseen(self.memory, OWNER)
        self.assertEqual([(e["id"], e["action"]) for e in items], [(undone.id, "undo")])
        self.assertFalse(items[0]["undoable"])

    def test_only_latest_change_per_page_is_undoable(self):
        first = self.note("quotes", "claude-code", ts(2, 10), body="# Quotes\n\nTen days.\n", summary="Quotes")
        second = self.note("quotes", "codex", ts(2, 11), append="Sent as PDF.")
        third = self.note("how-to-work", "codex", ts(2, 12), append="Be direct.")
        items = provenance.unseen(self.memory, OWNER)
        self.assertEqual([e["id"] for e in items], [third.id, second.id, first.id])
        by_id = {e["id"]: e for e in items}
        self.assertTrue(by_id[third.id]["undoable"])
        self.assertTrue(by_id[second.id]["undoable"])
        self.assertFalse(by_id[first.id]["undoable"])
        self.assertTrue(by_id[third.id]["always_read"])
        self.assertFalse(by_id[second.id]["always_read"])
        self.assertFalse(by_id[third.id]["new"])

    def test_marker_with_missing_id_falls_back_to_timestamp(self):
        self.note("quotes", "claude-code", ts(2, 10), body="# Quotes\n\nTen days.\n", summary="Quotes")
        later = self.note("quotes", "codex", ts(4, 10), append="Sent as PDF.")
        layout.history_seen_path(self.memory).parent.mkdir(parents=True, exist_ok=True)
        layout.history_seen_path(self.memory).write_text(
            json.dumps({"until": "gone-id", "when": "2026-12-03 09:00", "author": OWNER}), encoding="utf-8"
        )
        self.assertEqual([e["id"] for e in provenance.unseen(self.memory, OWNER)], [later.id])


if __name__ == "__main__":
    unittest.main()

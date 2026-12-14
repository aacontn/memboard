"""Tests for temporal point-in-time queries (`as_of`, `timeline`, `search_as_of`)."""
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from memboard import guard, when

COFFEE = "# Coffee\n\nServed black.\nGrind: fine.\n"


def dt(day_str, hour=10):
    return datetime.strptime(day_str, "%Y-%m-%d").replace(hour=hour)


def d(day_str):
    return date.fromisoformat(day_str)


class WhenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        (self.memory / "index.md").write_text("# Index\n", encoding="utf-8")
        (self.memory / "log.md").write_text("# Log\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def note(self, *args, **kwargs):
        res = guard.note(self.memory, *args, **kwargs)
        self.assertTrue(res.ok, res.message)
        return res

    def seed_three_versions(self):
        self.note("coffee", "codex", COFFEE, summary="Coffee preferences", now=dt("2026-03-01"))
        self.note("coffee", "claude-code", replace="Grind: fine", with_line="Grind: medium", now=dt("2026-03-10"))
        self.note("coffee", "codex", replace="Served black", with_line="Served with honey.", now=dt("2026-03-20"))

    def test_as_of_before_between_and_after(self):
        self.seed_three_versions()
        self.assertIsNone(when.as_of(self.memory, "coffee", d("2026-02-28")))
        first = when.as_of(self.memory, "coffee", d("2026-03-01"))
        self.assertTrue(first.existed)
        self.assertFalse(first.pre_history)
        self.assertEqual((first.when, first.author), ("2026-03-01 10:00", "codex"))
        self.assertIn("Grind: fine.", first.text)
        mid = when.as_of(self.memory, "coffee", d("2026-03-15"))
        self.assertEqual((mid.when, mid.author), ("2026-03-10 10:00", "claude-code"))
        self.assertIn("Grind: medium", mid.text)
        self.assertIn("Served black", mid.text.split("## Before")[0])
        latest = when.as_of(self.memory, "coffee", d("2027-01-01"))
        self.assertEqual(latest.when, "2026-03-20 10:00")
        self.assertEqual(latest.text, (self.memory / "pages" / "coffee.md").read_text(encoding="utf-8"))
        self.assertIsNone(when.as_of(self.memory, "missing", d("2027-01-01")))
        self.assertIsNone(when.as_of(self.memory, "Bad Name", d("2027-01-01")))

    def test_multiple_edits_same_day_returns_latest(self):
        self.note("coffee", "codex", COFFEE, summary="Coffee preferences", now=dt("2026-03-01", 9))
        self.note("coffee", "codex", append="Large mug.", now=dt("2026-03-01", 18))
        snap = when.as_of(self.memory, "coffee", d("2026-03-01"))
        self.assertIn("Large mug.", snap.text)
        self.assertEqual(snap.when, "2026-03-01 18:00")

    def test_undone_page_shows_removed(self):
        self.note("tea", "codex", "# Tea\n\nGreen.\n", summary="Tea", now=dt("2026-04-01"))
        res = guard.undo(self.memory, None, "codex", now=dt("2026-04-05"))
        self.assertTrue(res.ok, res.message)
        self.assertTrue(when.as_of(self.memory, "tea", d("2026-04-02")).existed)
        removed = when.as_of(self.memory, "tea", d("2026-04-06"))
        self.assertFalse(removed.existed)
        self.assertEqual(removed.text, "")
        self.assertIn("did not exist", when.format_as_of("tea", d("2026-04-06"), removed))

    def test_pre_history_snapshot_and_prior_object(self):
        (self.memory / "pages" / "house.md").write_text("---\nsummary: House\n---\n\n# House\n\nHas a yard.\n", encoding="utf-8")
        self.assertTrue(guard.take_snapshot(self.memory, "codex", now=dt("2026-05-01")))
        before = when.as_of(self.memory, "house", d("2020-01-01"))
        self.assertTrue(before.existed and before.pre_history)
        self.assertEqual(before.author, "")
        self.assertIn("Has a yard.", before.text)
        self.assertIn("before history tracking started", when.format_as_of("house", d("2020-01-01"), before))

        (self.memory / "pages" / "car.md").write_text("---\nsummary: Car\n---\n\n# Car\n\nRed.\n", encoding="utf-8")
        self.note("car", "codex", replace="Red", with_line="Blue.", now=dt("2026-06-01"))
        old = when.as_of(self.memory, "car", d("2026-05-15"))
        self.assertTrue(old.pre_history)
        self.assertIn("Red.", old.text)

    def test_timeline_includes_since_dates(self):
        self.seed_three_versions()
        spans = when.timeline(self.memory, "coffee")
        self.assertEqual([(s.until, s.since, s.text) for s in spans], [
            ("2026-03-20", "2026-03-01", "Served black."),
            ("2026-03-10", "2026-03-01", "Grind: fine."),
        ])
        formatted = when.format_timeline("coffee", spans)
        self.assertIn("from 2026-03-01 to 2026-03-20: Served black.", formatted)

    def test_timeline_does_not_fabricate_unknown_since(self):
        (self.memory / "pages" / "car.md").write_text(
            "---\nsummary: Car\n---\n\n# Car\n\nRed.\n\n## Before\n\n- Until 2025-01-01: was green.\n- undated line\n",
            encoding="utf-8",
        )
        self.note("car", "codex", replace="Red", with_line="Blue.", now=dt("2026-06-01"))
        spans = when.timeline(self.memory, "car")
        self.assertEqual([(s.until, s.since, s.text) for s in spans], [
            ("2026-06-01", None, "Red."),
            ("2025-01-01", None, "was green."),
            (None, None, "undated line"),
        ])
        self.assertIn("until 2025-01-01: was green.", when.format_timeline("car", spans))
        self.assertEqual(when.timeline(self.memory, "missing"), [])
        self.assertIn("No retired facts", when.format_timeline("x", []))

    def test_search_as_of_finds_and_compares_with_today(self):
        self.seed_three_versions()
        self.note("kitchen", "codex", "# Kitchen\n\nGrind beans on the counter.\n", summary="Kitchen", now=dt("2026-03-05"))
        hits = when.search_as_of(self.memory, "grind", d("2026-03-06"), today=d("2026-12-01"))
        by_page = {h.page: h for h in hits}
        self.assertEqual(set(by_page), {"coffee", "kitchen"})
        cf = by_page["coffee"]
        self.assertEqual(cf.line, "Grind: fine.")
        self.assertEqual((cf.when, cf.author), ("2026-03-01 10:00", "codex"))
        self.assertFalse(cf.still_true)
        self.assertEqual(cf.today_note, "moved to Before until 2026-03-10")
        self.assertTrue(by_page["kitchen"].still_true)
        formatted = when.format_search_as_of("grind", d("2026-03-06"), hits)
        self.assertLess(formatted.index("Kitchen"), formatted.index("No longer true today:"))
        self.assertLess(formatted.index("No longer true today:"), formatted.index("Grind: fine."))

        later = when.search_as_of(self.memory, "grind", d("2026-03-12"), today=d("2026-12-01"))
        cf = [h for h in later if h.page == "coffee"][0]
        self.assertEqual(cf.line, "Grind: medium")
        self.assertTrue(cf.still_true)
        self.assertEqual(when.search_as_of(self.memory, "grind", d("2026-02-01")), [])
        self.assertIn("No pages mentioned", when.format_search_as_of("grind", d("2026-02-01"), []))

    def test_search_as_of_skips_facts_already_retired_or_expired_on_target_date(self):
        self.seed_three_versions()
        self.assertEqual(when.search_as_of(self.memory, "fine", d("2026-03-15")), [])
        self.note("plan", "codex", "# Plan\n\nGym on Mondays (expires 2026-04-30).\n", summary="Plan", now=dt("2026-04-01"))
        self.assertEqual(len(when.search_as_of(self.memory, "gym", d("2026-04-10"))), 1)
        self.assertEqual(when.search_as_of(self.memory, "gym", d("2026-05-10")), [])
        expired = when.search_as_of(self.memory, "gym", d("2026-04-10"), today=d("2026-06-01"))[0]
        self.assertFalse(expired.still_true)
        self.assertEqual(expired.today_note, "expired on 2026-04-30")

    def test_search_as_of_reports_removed_page(self):
        self.note("tea", "codex", "# Tea\n\nGreen with ginger.\n", summary="Tea", now=dt("2026-04-01"))
        guard.undo(self.memory, None, "codex", now=dt("2026-04-05"))
        hit = when.search_as_of(self.memory, "ginger", d("2026-04-02"))[0]
        self.assertFalse(hit.still_true)
        self.assertEqual(hit.today_note, "page was removed")
        self.assertEqual(when.search_as_of(self.memory, "ginger", d("2026-04-06")), [])

    def test_read_only(self):
        self.seed_three_versions()
        before = {p.relative_to(self.memory).as_posix(): p.read_bytes() for p in self.memory.rglob("*") if p.is_file()}
        when.as_of(self.memory, "coffee", d("2026-03-15"))
        when.timeline(self.memory, "coffee")
        when.search_as_of(self.memory, "grind", d("2026-03-15"))
        after = {p.relative_to(self.memory).as_posix(): p.read_bytes() for p in self.memory.rglob("*") if p.is_file()}
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()

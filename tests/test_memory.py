"""Unit tests for the source registry (`sources.py`) and health check (`health.py`)."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from memboard import health, plug, sources


def write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


PAGE = "---\nsummary: {s}\nupdated: 2026-01-31\nauthors: [agent-one]\n---\n\n# {t}\n\n{b}\n"


class MemorySourcesAndHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "home"
        self.memory = self.home / "memory"
        write_file(self.memory / "pages/git.md", PAGE.format(s="How to commit", t="Git", b="See [[tone]]."))
        write_file(self.memory / "pages/tone.md", PAGE.format(s="Communication style", t="Tone", b="Concise."))
        write_file(
            self.memory / "index.md",
            "# Index\n\n```\n- [[name]] — example\n```\n\n- [[git]] — How to commit\n- [[tone]] — Communication style\n",
        )
        write_file(self.memory / "log.md", "# Log\n")
        write_file(self.home / "notes/one.md", "Rule one.\n")
        write_file(self.home / "notes/two.md", "Rule two.\n")
        write_file(
            self.home / "global.md",
            "# Global\n\nIntro.\n\n## Tone\n\nConcise.\n\n```\n## not a section\n```\n\n## Git\n\nNo force-push.\n",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def write_sources(self, read_lines: str) -> None:
        write_file(
            self.memory / "sources.md",
            "# Sources\n\n## Tracked locations\n\n- `~/notes`\n- `~/global.md#`\n\n## Read\n\n"
            "```\n- `~/example.md` · [[missing]]\n```\n\n" + read_lines,
        )

    def test_reports_unread_and_unstamped_sources(self):
        self.write_sources("- `~/notes/one.md` · [[git]]\n")
        res = sources.check(self.memory, self.home)
        self.assertEqual(res.unread, ["~/notes/two.md", "~/global.md#(intro)", "~/global.md#Tone", "~/global.md#Git"])
        self.assertEqual(res.unstamped, ["~/notes/one.md"])
        self.assertEqual(res.missing_page, [])
        self.assertFalse(res.ok)

    def test_stamp_and_detect_source_changes(self):
        self.write_sources(
            "- `~/notes/one.md` · [[git]]\n- `~/notes/two.md` · skip: index list\n"
            "- `~/global.md#(intro)` · [[tone]]\n- `~/global.md#Tone` · [[tone]]\n- `~/global.md#Git` · [[git]], [[tone]]\n"
        )
        self.assertEqual(sources.stamp(self.memory, self.home), 5)
        res = sources.check(self.memory, self.home)
        self.assertTrue(res.ok)
        self.assertEqual((res.up_to_date, res.unstamped), (5, []))
        self.assertEqual(sources.stamp(self.memory, self.home), 0)

        global_file = self.home / "global.md"
        global_file.write_text(
            global_file.read_text(encoding="utf-8").replace("No force-push.", "No force-push or unrequested push."),
            encoding="utf-8",
        )
        write_file(self.home / "notes/three.md", "New rule.\n")
        res = sources.check(self.memory, self.home)
        self.assertEqual(res.changed, ["~/global.md#Git"])
        self.assertEqual(res.unread, ["~/notes/three.md"])

    def test_plugging_source_file_does_not_count_as_change(self):
        write_file(self.memory / "MEMORY.md", "# Rules\n")
        self.write_sources(
            "- `~/notes/one.md` · [[git]]\n- `~/notes/two.md` · [[git]]\n"
            "- `~/global.md#(intro)` · [[tone]]\n- `~/global.md#Tone` · [[tone]]\n"
            "- `~/global.md#Git` · [[git]]\n"
        )
        sources.stamp(self.memory, self.home)
        self.assertTrue(plug.plug(self.home / "global.md", self.memory, self.home).changed)
        res = sources.check(self.memory, self.home)
        self.assertEqual(res.changed, [])
        self.assertEqual(res.up_to_date, 5)

    def test_missing_target_page_and_unavailable_location(self):
        self.write_sources("- `~/notes/one.md` · [[git]], [[ghost]]\n- `~/notes/two.md` · unclear target\n")
        res = sources.check(self.memory, self.home)
        self.assertEqual(res.missing_page, ["~/notes/one.md → [[ghost]]"])
        self.assertEqual(res.no_target, ["~/notes/two.md"])
        res = sources.check(self.memory, self.home / "other-home")
        self.assertEqual(res.unread, [])
        self.assertEqual(res.unavailable, ["~/notes", "~/global.md#"])

    def test_health_ok_and_errors(self):
        self.assertTrue(health.check(self.memory).ok)
        write_file(self.memory / "pages/loose.md", "# No header\n\nSee [[nobody]] and `[[ignored-code]]`.\n")
        write_file(
            self.memory / "pages/with-secret.md",
            PAGE.format(
                s="Bad",
                t="Bad",
                b="Path Clients/One-Two/04-digital-builds/long-project/AGENTS.md is fine.\nAPI_KEY=" + "a1B2" * 8,
            ),
        )
        res = health.check(self.memory)
        self.assertEqual(res.broken_links, ["pages/loose.md → [[nobody]]"])
        self.assertEqual(res.unindexed, ["loose", "with-secret"])
        self.assertEqual(res.headers, ["pages/loose.md: missing summary, updated, authors"])
        self.assertEqual(res.secrets, ["pages/with-secret.md, line 10: looks like assigned secret value"])

    def test_warnings_for_long_stale_and_always_read_budget(self):
        write_file(self.memory / "settings.json", '{"page.long_kb": 1, "page.stale_days": 30, "always_read.max_kb": 1}')
        write_file(self.memory / "pages/long.md", PAGE.format(s="Long", t="Long", b="Text. " * 300))
        write_file(
            self.memory / "pages/stale.md",
            "---\nsummary: Old\nupdated: 2025-01-10\nauthors: [agent-one]\n---\n\n# Old\n",
        )
        write_file(
            self.memory / "pages/odd.md",
            "---\nsummary: Odd\nupdated: recently\nauthors: [agent-one]\n---\n\n# Odd\n",
        )
        write_file(
            self.memory / "index.md",
            "# Index\n\n## Always read\n\n- [[long]] — Long\n- [[git]] — How to commit\n\n"
            "## Other\n\n- [[tone]] — Communication style\n- [[stale]] — Old\n- [[odd]] — Odd\n",
        )
        res = health.check(self.memory, today=date(2026, 2, 15))
        self.assertEqual(len(res.warnings), 3, res.warnings)
        self.assertTrue(any(w.startswith("pages/long.md: long page (") and w.endswith("consider splitting it") for w in res.warnings), res.warnings)
        self.assertIn("pages/stale.md: not updated since 2025-01-10", res.warnings)
        self.assertTrue(any(w.startswith("Pages in 'Always read' total") for w in res.warnings), res.warnings)
        self.assertTrue(res.ok)

        write_file(self.memory / "settings.json", "{}")
        self.assertEqual(health.check(self.memory, today=date(2025, 6, 1)).warnings, [])


if __name__ == "__main__":
    unittest.main()

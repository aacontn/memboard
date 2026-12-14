"""Tests for the guided owner `profile` page."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from memboard import guard, profile, proposals

from .test_graph import sample_memory, write_file

NOW = datetime(2026, 12, 6, 10, 30)
BODY = "# Profile\n\n## Who they are\n\nAna, QA tester.\n\n## How they work\n\nConcise. See [[a]].\n"


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = sample_memory(Path(self.tmp.name).resolve())
        write_file(self.memory / "MEMORY.md", "# How this memory works\n")
        write_file(self.memory / "log.md", "# Log\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_profile(self):
        st = profile.status(self.memory)
        self.assertFalse(st["exists"])
        self.assertEqual(st["page"], "profile")
        self.assertEqual(len(st["missing"]), len(profile.PARTS))
        self.assertIsNone(st["pending"])
        p_txt = profile.prompt(self.memory, "memboard")
        self.assertIn("does not exist yet", p_txt)
        self.assertIn("memboard propose", p_txt)
        self.assertIn("do not write it directly", p_txt)

    def test_pending_proposal_for_profile_appears_in_status(self):
        received = proposals.receive(
            self.memory,
            [{
                "kind": "missing",
                "title": "Missing profile",
                "why": "No page introduces the owner.",
                "changes": [{"page": "profile", "body": BODY, "summary": "Who Ana is", "section": "Always read"}],
            }],
            "agent",
            now=NOW,
        )
        self.assertEqual(received.discarded, [])
        st = profile.status(self.memory)
        self.assertFalse(st["exists"])
        self.assertEqual(st["pending"], received.saved[0].id)

        self.assertTrue(proposals.accept(self.memory, st["pending"], "ana", now=NOW).ok)
        st = profile.status(self.memory)
        self.assertTrue(st["exists"])
        self.assertTrue(st["always_read"])
        self.assertEqual(st["summary"], "Who Ana is")
        self.assertEqual(st["parts"], ["Who they are", "How they work"])
        self.assertEqual(st["missing"], ["What they work on", "People", "Priorities"])
        self.assertIsNone(st["pending"])
        p_txt = profile.prompt(self.memory)
        self.assertIn("already exists", p_txt)
        self.assertIn("People", p_txt)

    def test_outside_always_read(self):
        res = guard.note(self.memory, "profile", "ana", BODY, summary="Who Ana is", section="Topics", now=NOW)
        self.assertTrue(res.ok)
        st = profile.status(self.memory)
        self.assertTrue(st["exists"])
        self.assertFalse(st["always_read"])

    def test_owner_writes_profile_by_parts(self):
        guide = profile.status(self.memory)["guide"]
        self.assertEqual([g["key"] for g in guide], [title for title, _ in profile.PARTS])
        self.assertTrue(all(g["question"] and g["hint"] for g in guide))

        self.assertFalse(profile.write_profile(self.memory, "ana", {})[0])
        self.assertFalse(profile.write_profile(self.memory, "ana", {"Who they are": "   "})[0])
        self.assertFalse(profile.write_profile(self.memory, "ana", {"Unknown part": "x"})[0])
        self.assertFalse(profile.write_profile(self.memory, "ana", {"Who they are": 3})[0])
        self.assertFalse(profile.write_profile(self.memory, "ana", ["Who they are"])[0])
        self.assertFalse(profile.write_profile(self.memory, "ana", {"Who they are": "x" * (profile.MAX_PART_CHARS + 1)})[0])
        self.assertFalse(profile.status(self.memory)["exists"])

        ok, msg = profile.write_profile(self.memory, "ana", {
            "How they work": "Concise answers.\n\nOwner decides.",
            "Who they are": "  Ana Soto, product designer. Works solo.  ",
            "People": "",
        })
        self.assertTrue(ok, msg)
        self.assertIn("always read it", msg)
        st = profile.status(self.memory)
        self.assertTrue(st["exists"])
        self.assertTrue(st["always_read"])
        self.assertEqual(st["summary"], "Ana Soto, product designer.")
        self.assertEqual(st["missing"], ["What they work on", "People", "Priorities"])
        text = (self.memory / "pages" / "profile.md").read_text(encoding="utf-8")
        self.assertLess(text.index("## Who they are"), text.index("## How they work"))
        self.assertIn("Owner decides.", text)
        self.assertNotIn("## People", text)

        ok, msg = profile.write_profile(self.memory, "ana", {"Who they are": "Other."})
        self.assertFalse(ok)
        self.assertIn("already exists", msg)
        self.assertIn("Ana Soto", (self.memory / "pages" / "profile.md").read_text(encoding="utf-8"))

    def test_written_outside_always_read_and_redacts_secrets(self):
        ok, msg = profile.write_profile(
            self.memory, "ana",
            {"What they work on": "A shop. Secret key sk-ant-api03-" + "a" * 40 + " done."},
            always_read=False,
        )
        self.assertTrue(ok, msg)
        st = profile.status(self.memory)
        self.assertFalse(st["always_read"])
        self.assertEqual(st["missing"][0], "Who they are")
        self.assertNotIn("sk-ant-api03", (self.memory / "pages" / "profile.md").read_text(encoding="utf-8"))

    def test_long_summary_truncated(self):
        long_text = "word " * 80
        self.assertTrue(profile.write_profile(self.memory, "ana", {"Who they are": long_text})[0])
        summary = profile.status(self.memory)["summary"]
        self.assertLessEqual(len(summary), 240)
        self.assertTrue(summary.endswith("…"))


if __name__ == "__main__":
    unittest.main()

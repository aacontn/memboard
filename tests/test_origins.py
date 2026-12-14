"""Tests for cloud assistant origin imports (`origins.py`)."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from memboard import origins, sources

from .test_graph import sample_memory, write_file

NOW = datetime(2026, 12, 6, 10, 30)
TEXT = "- Prefers concise answers (2026-10-02)\n- Runs an independent software shop\n"


class OriginsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = sample_memory(self.root)
        write_file(self.memory / "MEMORY.md", "# How this memory works\n")
        write_file(self.memory / "log.md", "# Log\n")

    def tearDown(self):
        self.tmp.cleanup()

    def pages_snapshot(self) -> dict:
        return {p.name: p.read_bytes() for p in (self.memory / "pages").glob("*.md")}

    def test_catalog_and_empty_status(self):
        ids = [item["id"] for item in origins.catalog()]
        self.assertEqual(ids, ["chatgpt", "claude", "gemini"])
        st = origins.status(self.memory, self.home)
        self.assertEqual([o["id"] for o in st], ids)
        self.assertTrue(all(o["files"] == [] and o["unread"] == 0 and o["prompt"] for o in st))

    def test_import_saves_unread_without_modifying_pages(self):
        before = self.pages_snapshot()
        res = origins.import_origin(self.memory, "ChatGPT", TEXT, "ana", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.path, "origins/chatgpt/2026-12-06.md")
        self.assertEqual(self.pages_snapshot(), before)
        saved = (self.memory / res.path).read_text(encoding="utf-8")
        self.assertTrue(saved.startswith("---\norigin: chatgpt\nimported: 2026-12-06 10:30\nauthor: ana\n---\n"))
        self.assertIn("- Runs an independent software shop", saved)

        registry = (self.memory / "sources.md").read_text(encoding="utf-8")
        self.assertIn("- `origins/chatgpt`", registry)
        self.assertEqual(sources.check(self.memory, self.home).unread, ["origins/chatgpt/2026-12-06.md"])
        chatgpt = origins.status(self.memory, self.home)[0]
        self.assertEqual(chatgpt["unread"], 1)
        self.assertEqual(chatgpt["files"][0]["day"], "2026-12-06")
        self.assertFalse(chatgpt["files"][0]["read"])
        self.assertIn("import | What ChatGPT remembers", (self.memory / "log.md").read_text(encoding="utf-8"))

    def test_does_not_overwrite_or_duplicate(self):
        self.assertTrue(origins.import_origin(self.memory, "chatgpt", TEXT, "ana", now=NOW).ok)
        dup = origins.import_origin(self.memory, "chatgpt", TEXT.replace("\n", "\r\n"), "ana", now=NOW)
        self.assertTrue(dup.ok)
        self.assertIn("already imported", dup.message)
        second = origins.import_origin(self.memory, "chatgpt", TEXT + "- One more item\n", "ana", now=NOW)
        self.assertEqual(second.path, "origins/chatgpt/2026-12-06-2.md")
        self.assertEqual(len(list((self.memory / "origins" / "chatgpt").glob("*.md"))), 2)
        self.assertEqual((self.memory / "sources.md").read_text(encoding="utf-8").count("`origins/chatgpt`"), 1)

    def test_redacts_secrets(self):
        secret = "sk-ant-" + "a" * 40
        res = origins.import_origin(self.memory, "claude", "- API key is %s\n" % secret, "ana", now=NOW)
        self.assertTrue(res.ok)
        self.assertIn("Redacted", res.message)
        self.assertNotIn(secret, (self.memory / res.path).read_text(encoding="utf-8"))

    def test_invalid_inputs_rejected(self):
        self.assertIn("Unknown origin", origins.import_origin(self.memory, "unknown-ai", TEXT, "ana").message)
        self.assertIn("No text", origins.import_origin(self.memory, "gemini", "  \n", "ana").message)
        self.assertFalse(origins.import_origin(self.memory, "gemini", "x" * (origins.SIZE_CAP + 1), "ana").ok)
        self.assertFalse(origins.import_origin(self.root / "not-a-memory", "gemini", TEXT, "ana").ok)
        self.assertFalse((self.memory / "origins").exists())

    def test_prompt_asks_for_proposals_not_direct_writes(self):
        p_txt = origins.prompt(self.memory, "origins/chatgpt/2026-12-06.md", "memboard")
        self.assertIn("origins/chatgpt/2026-12-06.md", p_txt)
        self.assertIn("memboard propose", p_txt)
        self.assertIn("do not treat it as ground truth", p_txt)


if __name__ == "__main__":
    unittest.main()

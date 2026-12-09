"""Unit tests for plugging and unplugging memory blocks (`plug.py`)."""
import os
import tempfile
import unittest
from pathlib import Path

from memboard import plug


class PlugTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "home"
        self.memory = self.home / "memory"
        self.memory.mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# How this works\n", encoding="utf-8")
        self.global_file = self.home / "agents" / "AGENTS.md"
        self.global_file.parent.mkdir()
        self.original = "# Rules\n\nRespond concisely.\n\n## Git\n\nNever force-push.".encode("utf-8")
        self.global_file.write_bytes(self.original)
        if os.name != "nt":
            os.chmod(str(self.global_file), 0o640)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip_leaves_original_file_byte_identical(self):
        res = plug.plug(self.global_file, self.memory, self.home)
        self.assertTrue(res.changed)
        text = self.global_file.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(plug.START_MARKER))
        self.assertIn("`~/memory/MEMORY.md`", text)
        self.assertIn("Always read", text)
        self.assertTrue(text.endswith(self.original.decode("utf-8")))
        self.assertEqual(Path(res.backup).read_bytes(), self.original)
        self.assertEqual(plug.plugged_memory(self.global_file), "~/memory")
        if os.name != "nt":
            self.assertEqual(oct(self.global_file.stat().st_mode & 0o777), "0o640")

        out = plug.unplug(self.global_file, self.memory, self.home)
        self.assertTrue(out.identical)
        self.assertEqual(self.global_file.read_bytes(), self.original)
        self.assertIsNone(plug.plugged_memory(self.global_file))

    def test_plugging_twice_does_not_duplicate(self):
        plug.plug(self.global_file, self.memory, self.home)
        once = self.global_file.read_bytes()
        again = plug.plug(self.global_file, self.memory, self.home)
        self.assertFalse(again.changed)
        self.assertEqual(self.global_file.read_bytes(), once)
        self.assertEqual(len(list((self.memory / "plugs").glob("*.before"))), 1)

    def test_preserves_subsequent_edits_on_unplug_and_restores_on_restore(self):
        plug.plug(self.global_file, self.memory, self.home)
        with open(str(self.global_file), "a", encoding="utf-8") as fh:
            fh.write("\n\n## Added\n\nA rule added later.\n")
        out = plug.unplug(self.global_file, self.memory, self.home)
        self.assertFalse(out.identical)
        text = self.global_file.read_text(encoding="utf-8")
        self.assertNotIn(plug.START_MARKER, text)
        self.assertIn("A rule added later.", text)

        restored = plug.restore(self.global_file, self.memory, self.home)
        self.assertEqual(self.global_file.read_bytes(), self.original)
        self.assertIn("A rule added later.", Path(restored.backup).read_text(encoding="utf-8"))

    def test_writes_through_symlink_to_target(self):
        link = self.home / "other" / "AGENTS.md"
        link.parent.mkdir()
        try:
            os.symlink(str(self.global_file), str(link))
        except OSError:
            self.skipTest("symlinks unavailable on this OS")
        plug.plug(link, self.memory, self.home, display_path="~/index/memory")
        self.assertTrue(link.is_symlink())
        self.assertEqual(plug.plugged_memory(self.global_file), "~/index/memory")
        self.assertTrue(plug.unplug(link, self.memory, self.home).identical)

    def test_rejects_non_memory_and_unplugs_when_memory_unavailable(self):
        self.assertFalse(plug.plug(self.global_file, self.home / "missing", self.home).changed)
        self.assertEqual(self.global_file.read_bytes(), self.original)
        self.assertFalse(plug.unplug(self.global_file, self.memory, self.home).changed)
        plug.plug(self.global_file, self.memory, self.home)
        out = plug.unplug(self.global_file, None, self.home)
        self.assertTrue(out.changed)
        self.assertIsNone(out.identical)
        self.assertEqual(self.global_file.read_bytes(), self.original)


if __name__ == "__main__":
    unittest.main()

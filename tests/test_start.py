"""Tests for multi-agent onboarding (`start.py`)."""
import os
import tempfile
import unittest
from pathlib import Path

from memboard import paths, plug, start

GENERAL = "# Rules\n\nBe concise.\n\n## Git\n\nNever push without asking.\n"


def try_symlink(src: Path, dst: Path, test: unittest.TestCase) -> None:
    try:
        os.symlink(str(src), str(dst))
    except OSError as err:
        test.skipTest("symlinks unavailable on this platform: %s" % err)


class StartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "home"
        self.memory = self.home / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        self.general = self.home / "agents" / "AGENTS.md"
        self.general.parent.mkdir()
        self.general.write_text(GENERAL, encoding="utf-8")
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "CLAUDE.md").write_text("@~/agents/AGENTS.md\n", encoding="utf-8")
        (self.home / ".codex").mkdir()
        try_symlink(self.general, self.home / ".codex" / "AGENTS.md", self)
        (self.home / ".gemini").mkdir()
        self.gemini = self.home / ".gemini" / "GEMINI.md"
        self.cmd = self.home / "bin" / "memboard"
        self.cmd.parent.mkdir()
        self.cmd.write_text("#!/bin/sh\n", encoding="utf-8")
        self.env = {"PATH": "", start.CMD_ENV: str(self.cmd)}

    def tearDown(self):
        self.tmp.cleanup()

    def build_plan(self, **kwargs):
        return start.plan(self.memory, self.home, self.env, **kwargs)

    def test_plan_does_not_write_and_groups_shared_files(self):
        pl = self.build_plan()
        self.assertEqual(self.general.read_text(encoding="utf-8"), GENERAL)
        self.assertFalse(self.gemini.exists())
        self.assertEqual(len(pl.steps), 2)
        shared, single = pl.steps
        self.assertEqual(shared.file, self.general)
        self.assertEqual(shared.agents, ["Claude Code", "Codex"])
        self.assertEqual(shared.status, start.MISSING)
        self.assertEqual(shared.display_path, "~/memory")
        self.assertEqual(shared.command, "~/bin/memboard")
        self.assertEqual((single.file, single.agents, single.status), (self.gemini, ["Gemini CLI"], start.CREATE))
        self.assertIn("OpenCode", pl.absent)
        self.assertEqual(pl.changes, 2)
        txt = start.format_plan(pl, self.home)
        self.assertIn("Claude Code and Codex read `~/agents/AGENTS.md`", txt)
        self.assertIn("Would create `~/.gemini/GEMINI.md`", txt)

    def test_apply_verify_and_undo(self):
        done = start.apply_plan(self.build_plan(), self.home, self.env)
        self.assertEqual(len(done), 3)
        self.assertTrue(self.general.read_text(encoding="utf-8").startswith(plug.START_MARKER))
        self.assertTrue(self.general.read_text(encoding="utf-8").endswith(GENERAL))
        self.assertEqual(plug.plugged_memory(self.gemini), "~/memory")
        self.assertEqual(paths.locate(None, self.home, self.env, cwd=self.home), self.memory)

        checks = start.verify(self.memory, self.home, self.env)
        self.assertEqual([c.agent for c in checks], ["Claude Code", "Codex", "Gemini CLI"])
        self.assertTrue(all(c.ok for c in checks), [c.message for c in checks])

        before = self.general.read_bytes()
        pl = self.build_plan()
        self.assertEqual([s.status for s in pl.steps], [start.UP_TO_DATE, start.UP_TO_DATE])
        self.assertEqual(pl.changes, 0)
        start.apply_plan(pl, self.home, self.env)
        self.assertEqual(self.general.read_bytes(), before)

        start.undo_all(self.memory, self.home)
        self.assertEqual(self.general.read_text(encoding="utf-8"), GENERAL)
        self.assertFalse(self.gemini.exists())
        self.assertFalse(any(c.ok for c in start.verify(self.memory, self.home, self.env)))

    def test_created_file_edited_afterwards_keeps_user_edits_on_undo(self):
        start.apply_plan(self.build_plan(only=["gemini-cli"]), self.home, self.env)
        with open(str(self.gemini), "a", encoding="utf-8") as fh:
            fh.write("User custom rule.\n")
        start.undo_all(self.memory, self.home)
        self.assertEqual(self.gemini.read_text(encoding="utf-8"), "User custom rule.\n")

    def test_filter_single_agent(self):
        pl = self.build_plan(only=["codex"])
        self.assertEqual([s.agents for s in pl.steps], [["Codex"]])
        self.assertEqual(pl.absent, [])

    def test_preserves_existing_display_path(self):
        try_symlink(self.memory, self.home / "shortcut", self)
        plug.plug(self.general, self.memory, self.home, display_path="~/shortcut", command="~/bin/memboard")
        step = self.build_plan(only=["codex"]).steps[0]
        self.assertEqual((step.status, step.display_path), (start.UP_TO_DATE, "~/shortcut"))

    def test_fixes_block_missing_command(self):
        plug.plug(self.general, self.memory, self.home)
        step = self.build_plan(only=["codex"]).steps[0]
        self.assertEqual(step.status, start.FIX)
        self.assertFalse(start.verify(self.memory, self.home, self.env, ["codex"])[0].ok)
        start.apply_plan(self.build_plan(only=["codex"]), self.home, self.env)
        self.assertEqual(start.command_in_block(self.general), "~/bin/memboard")
        self.assertTrue(start.verify(self.memory, self.home, self.env, ["codex"])[0].ok)
        self.assertEqual(len(plug.plug_log(self.memory)), 1)

    def test_warns_when_plugged_to_other_memory(self):
        other = self.home / "other"
        other.mkdir()
        (other / "MEMORY.md").write_text("# Other\n", encoding="utf-8")
        plug.plug(self.general, other, self.home)
        step = self.build_plan(only=["codex"]).steps[0]
        self.assertEqual(step.status, start.OTHER)
        self.assertIn("~/other", step.detail)

    def test_warns_when_command_not_found(self):
        pl = start.plan(self.memory, self.home, {"PATH": ""})
        self.assertTrue(pl.missing_command)
        self.assertIn("--command", start.format_plan(pl, self.home))

    def test_creates_new_memory_when_nonexistent(self):
        fresh = self.home / "fresh"
        pl = start.plan(fresh, self.home, self.env)
        self.assertTrue(pl.create_memory)
        self.assertFalse(fresh.exists())
        start.apply_plan(pl, self.home, self.env)
        self.assertTrue((fresh / "MEMORY.md").is_file())
        self.assertTrue((fresh / "pages").is_dir())
        self.assertEqual(plug.plugged_memory(self.general), "~/fresh")

    def test_refuses_non_empty_non_memory_folder(self):
        pl = start.plan(self.home / "agents", self.home, self.env)
        self.assertTrue(pl.error)
        self.assertEqual(start.apply_plan(pl, self.home, self.env), [pl.error])
        self.assertEqual(self.general.read_text(encoding="utf-8"), GENERAL)


if __name__ == "__main__":
    unittest.main()

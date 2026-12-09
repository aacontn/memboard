"""Tests for instruction-file shortening (`shorten.py`), deterministic improvements (`improvements.py`), and catalog specs."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import TEMPLATE_DIR, export, improvements, plug, shorten, sources, start
from memboard.__main__ import main as cli_main
from memboard.instructions import catalog, scan


def run_cli(*args: str, interactive: bool = True):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
            mock.patch("memboard.gate.is_interactive_human", return_value=interactive):
        try:
            code = cli_main(list(args))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue()

NOW = datetime(2026, 12, 8, 10, 0, 0)
GENERAL = """# Rules

Respond concisely in English.

## Git

Never push without asking. Imperative commit messages.

## Disks

Drive A holds active work; Drive B holds regenerable artifacts.

## Secrets

Never commit or print secrets.
"""
PAGE = "---\nsummary: %s\nupdated: 2026-12-01\nauthors: [codex]\n---\n\n# %s\n\nBody text.\n"


def sec_digest(text: str, title: str) -> str:
    return dict((t, sources.digest("\n".join(lines))) for t, lines in shorten._parts(text))[title]


def template_sources() -> str:
    return (TEMPLATE_DIR / "sources.md").read_text(encoding="utf-8")


def try_symlink(src: Path, dst: Path, test: unittest.TestCase) -> None:
    try:
        os.symlink(str(src), str(dst))
    except OSError as err:
        test.skipTest("symlinks unavailable on this platform: %s" % err)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "home"
        self.memory = self.home / "memory"
        start.create_memory(self.memory)
        for name in ("git", "disks"):
            (self.memory / "pages" / (name + ".md")).write_text(PAGE % (name, name), encoding="utf-8")
        self.general = self.home / ".agents" / "AGENTS.md"
        self.general.parent.mkdir(parents=True)
        self.general.write_text(GENERAL, encoding="utf-8")
        (self.home / ".codex").mkdir()
        try_symlink(self.general, self.home / ".codex" / "AGENTS.md", self)
        self.env = {"PATH": ""}
        plug.plug(self.general, self.memory, self.home, command="memboard")
        self.block = plug.split_block(self.general.read_text(encoding="utf-8"))[1]
        self.register("~/.agents/AGENTS.md", {
            "(intro)": "skip: title header",
            "Git": "[[git]]",
            "Disks": "[[disks]]",
            "Secrets": "skip: rule that must remain in instructions",
        })

    def register(self, display: str, entries: dict, text: str = GENERAL) -> None:
        src_path = self.memory / "sources.md"
        current = src_path.read_text(encoding="utf-8")
        current = current.replace("## Read", "- `%s#`\n\n## Read" % display, 1)
        current += "\n" + "".join("- `%s#%s` · %s · %s\n" % (display, t, sec_digest(text, t), d) for t, d in entries.items())
        src_path.write_text(current, encoding="utf-8")
        self.sources_before = current

    def inspect_file(self, fpath=None):
        return shorten.inspect(self.memory, fpath or self.general, self.home, self.env)

    def statuses(self, insp):
        return {s.title: s.status for s in insp.sections}


class InspectTests(Base):
    def test_four_section_statuses(self):
        text = GENERAL.replace("## Secrets", "## Stale\n\nEdited text.\n\n## Fresh\n\nNot read yet.\n\n## Secrets")
        self.general.write_text(self.block + text, encoding="utf-8")
        src_path = self.memory / "sources.md"
        src_path.write_text(
            src_path.read_text(encoding="utf-8") + "- `~/.agents/AGENTS.md#Stale` · 0123456789abcdef · [[git]]\n",
            encoding="utf-8",
        )
        insp = self.inspect_file()
        self.assertEqual(self.statuses(insp), {
            "(intro)": shorten.SKIPPED,
            "Git": shorten.IN_MEMORY,
            "Disks": shorten.IN_MEMORY,
            "Secrets": shorten.SKIPPED,
            "Stale": shorten.CHANGED,
            "Fresh": shorten.UNREAD,
        })
        self.assertEqual([s.title for s in insp.removable], ["Git", "Disks"])
        self.assertEqual(insp.removable[0].pages, ["git"])
        formatted = shorten.format_inspection(insp)
        self.assertIn("Git (", formatted)
        self.assertIn("already in memory, in `git` (safe to remove).", formatted)
        self.assertIn("Codex (as a personal file): fits within limits.", formatted)
        self.assertIn("--prepare [--file SHORT.md]", formatted)

    def test_missing_target_page_not_considered_in_memory(self):
        (self.memory / "pages" / "disks.md").unlink()
        sec = [s for s in self.inspect_file().sections if s.title == "Disks"][0]
        self.assertEqual(sec.status, shorten.UNREAD)
        self.assertIn("`disks`", sec.note)

    def test_matches_by_real_path_across_symlinks(self):
        try_symlink(self.general.parent, self.home / "shortcut", self)
        (self.memory / "sources.md").write_text(template_sources(), encoding="utf-8")
        self.register("~/shortcut/AGENTS.md", {"Git": "[[git]]"})
        insp = self.inspect_file(self.home / ".codex" / "AGENTS.md")
        self.assertEqual(insp.prefix, "~/shortcut/AGENTS.md")
        self.assertEqual(insp.display_path, "~/.agents/AGENTS.md")
        self.assertEqual(self.statuses(insp)["Git"], shorten.IN_MEMORY)

    def test_untracked_file_marks_everything_unread(self):
        (self.memory / "sources.md").write_text(template_sources(), encoding="utf-8")
        insp = self.inspect_file()
        self.assertIsNone(insp.prefix)
        self.assertEqual(set(self.statuses(insp).values()), {shorten.UNREAD})
        self.assertIn("Tracked locations", shorten.format_inspection(insp))
        prep = shorten.prepare(self.memory, insp, "Short.\n")
        self.assertFalse(prep.ok)
        self.assertIn("Tracked locations", prep.message)

    def test_choose_file(self):
        self.assertEqual(shorten.choose_file(self.memory, self.home, self.env), (self.general, ""))
        bridge = self.home / ".claude" / "CLAUDE.md"
        bridge.parent.mkdir()
        bridge.write_text("@~/.agents/AGENTS.md\n", encoding="utf-8")
        fpath, err = shorten.choose_file(self.memory, self.home, self.env, str(bridge))
        self.assertIsNone(fpath)
        self.assertIn("only imports `~/.agents/AGENTS.md`", err)
        loose = self.home / "loose.md"
        loose.write_text("# Loose\n", encoding="utf-8")
        fpath, err = shorten.choose_file(self.memory, self.home, self.env, str(loose))
        self.assertIsNone(fpath)
        self.assertIn("memboard start", err)

        other = self.home / ".gemini" / "GEMINI.md"
        other.parent.mkdir()
        other.write_text("# Gemini\n", encoding="utf-8")
        plug.plug(other, self.memory, self.home, command="memboard")
        fpath, err = shorten.choose_file(self.memory, self.home, self.env)
        self.assertIsNone(fpath)
        self.assertIn("~/.gemini/GEMINI.md", err)
        self.assertIn("~/.agents/AGENTS.md", err)


class PrepareTests(Base):
    def test_auto_generated_draft(self):
        before = self.general.read_bytes()
        prep = shorten.prepare(self.memory, self.inspect_file(), now=NOW)
        self.assertTrue(prep.ok, prep.message)
        self.assertEqual(self.general.read_bytes(), before)
        short = prep.short
        self.assertIn("Respond concisely in English.", short)
        self.assertIn("## Secrets\n\nNever commit or print secrets.\n", short)
        self.assertNotIn("Drive A holds active work", short)
        self.assertIn("## " + shorten.FINAL_SECTION, short)
        self.assertIn("- 'Git': moved to `git`.", short)
        self.assertEqual([s.title for s in prep.removed], ["Git", "Disks"])
        self.assertEqual(prep.kept, ["(intro)", "Secrets"])
        data = json.loads(prep.saved.read_text(encoding="utf-8"))
        self.assertEqual(data["file"], "~/.agents/AGENTS.md")
        self.assertEqual(data["original_digest"], plug.digest(before))
        self.assertEqual(prep.saved.parent, self.memory / ".local" / "shorten")
        txt = shorten.format_prepared(self.inspect_file(), prep)
        self.assertIn("Git (", txt)
        self.assertIn("in `git`", txt)
        self.assertIn("Fits within limits for: Codex.", txt)

    def test_refuses_when_unread_content_would_be_lost(self):
        text = GENERAL.replace("## Secrets", "## Fresh\n\nNot read yet.\n\n## Secrets")
        self.general.write_text(self.block + text, encoding="utf-8")
        prep = shorten.prepare(self.memory, self.inspect_file(), "# Rules\n\nRespond concisely.\n")
        self.assertFalse(prep.ok)
        self.assertEqual([s.title for s in prep.lost], ["Fresh"])
        self.assertIn("Fresh (unread)", prep.message)
        self.assertFalse((self.memory / ".local" / "shorten").exists())

    def test_strips_plug_block_if_supplied_in_draft(self):
        short = "# Rules\n\nRespond concisely in English.\n\n## Secrets\n\nNever commit or print secrets.\n"
        other_block = plug.block("~/other-memory", "other")
        for candidate in (short, other_block + short):
            prep = shorten.prepare(self.memory, self.inspect_file(), candidate)
            self.assertTrue(prep.ok, prep.message)
            self.assertEqual(prep.short, short)
            self.assertNotIn(plug.START_MARKER, prep.short)

    def test_refuses_secrets_and_empty_draft(self):
        prep = shorten.prepare(self.memory, self.inspect_file(), "Use API_KEY=" + "Ab3" * 8 + "\n")
        self.assertFalse(prep.ok)
        self.assertIn("secret-like text", prep.message)
        prep = shorten.prepare(self.memory, self.inspect_file(), self.block)
        self.assertFalse(prep.ok)
        self.assertIn("no content outside", prep.message)

    def test_auto_refuses_when_nothing_is_in_memory(self):
        (self.memory / "sources.md").write_text(template_sources(), encoding="utf-8")
        self.register("~/.agents/AGENTS.md", {"Git": "skip: rule"})
        self.assertFalse(shorten.prepare(self.memory, self.inspect_file()).ok)


class ApplyAndUndoTests(Base):
    SHORT = (
        "# Rules\n\nRespond concisely in English.\n\n"
        "## Git\n\nNever push. Full notes in memory.\n\n"
        "## Secrets\n\nNever commit or print secrets.\n"
    )

    def test_apply_preserves_plug_block_and_updates_sources(self):
        original = self.general.read_bytes()
        plug_log = (self.memory / "plugs" / "log.json").read_bytes()
        self.assertTrue(shorten.prepare(self.memory, self.inspect_file(), self.SHORT).ok)
        res = shorten.apply_shortened(self.memory, self.general, self.home, "ana", self.env, NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.general.read_text(encoding="utf-8"), self.block + self.SHORT)
        self.assertEqual(res.backup.read_bytes(), original)
        self.assertEqual((self.memory / "plugs" / "log.json").read_bytes(), plug_log)
        entry = shorten.shorten_log(self.memory)[-1]
        self.assertEqual(entry["file"], "~/.agents/AGENTS.md")

        chk = sources.check(self.memory, self.home)
        self.assertTrue(chk.ok, chk)
        self.assertEqual((chk.unread, chk.changed, chk.unavailable, chk.unstamped), ([], [], [], []))
        src_text = (self.memory / "sources.md").read_text(encoding="utf-8")
        self.assertIn("## Removed", src_text)
        self.assertIn("#Disks` · %s · [[disks]] · removed on 2026-12-08" % sec_digest(GENERAL, "Disks"), src_text)
        self.assertIn(
            "#Git` · %s · skip: shortened on 2026-12-08; details in [[git]]" % sec_digest(self.SHORT, "Git"),
            src_text,
        )
        self.assertIn("#Secrets` · %s · skip: rule" % sec_digest(GENERAL, "Secrets"), src_text)
        self.assertIn("shorten | Sources", (self.memory / "log.md").read_text(encoding="utf-8"))
        self.assertEqual(
            [s.status for s in start.plan(self.memory, self.home, self.env, command="memboard").steps],
            [start.UP_TO_DATE],
        )
        self.assertIn("already applied", shorten.apply_shortened(self.memory, self.general, self.home).message)

    def test_auto_shorten_end_to_end(self):
        self.assertTrue(shorten.prepare(self.memory, self.inspect_file()).ok)
        self.assertTrue(shorten.apply_shortened(self.memory, self.general, self.home, env=self.env, now=NOW).ok)
        self.assertTrue(sources.check(self.memory, self.home).ok)
        self.assertEqual(self.inspect_file().removable, [])

    def test_shortening_twice_appends_to_final_section(self):
        shorten.prepare(self.memory, self.inspect_file())
        shorten.apply_shortened(self.memory, self.general, self.home, env=self.env, now=NOW)
        (self.memory / "pages" / "extra.md").write_text(PAGE % ("extra", "extra"), encoding="utf-8")
        txt = self.general.read_text(encoding="utf-8").replace("## Secrets", "## Extra\n\nMore details.\n\n## Secrets")
        self.general.write_text(txt, encoding="utf-8")
        src_path = self.memory / "sources.md"
        src_path.write_text(
            src_path.read_text(encoding="utf-8").replace(
                "\n## Removed",
                "- `~/.agents/AGENTS.md#Extra` · %s · [[extra]]\n\n## Removed"
                % sec_digest(plug.split_block(txt)[2], "Extra"),
                1,
            ),
            encoding="utf-8",
        )
        prep = shorten.prepare(self.memory, self.inspect_file())
        self.assertTrue(prep.ok, prep.message)
        self.assertEqual(prep.short.count("## " + shorten.FINAL_SECTION), 1)
        self.assertIn("- 'Disks': moved to `disks`.\n- 'Extra': moved to `extra`.\n", prep.short)
        self.assertTrue(shorten.apply_shortened(self.memory, self.general, self.home, env=self.env, now=NOW).ok)
        self.assertTrue(sources.check(self.memory, self.home).ok)
        self.assertEqual(len(shorten.shorten_log(self.memory)), 2)

    def test_original_changed_between_prepare_and_apply(self):
        self.assertTrue(shorten.prepare(self.memory, self.inspect_file(), self.SHORT).ok)
        with open(str(self.general), "a", encoding="utf-8") as fh:
            fh.write("\nLast-minute rule.\n")
        before = self.general.read_bytes()
        res = shorten.apply_shortened(self.memory, self.general, self.home, env=self.env)
        self.assertFalse(res.ok)
        self.assertIn("changed since the draft was prepared", res.message)
        self.assertEqual(self.general.read_bytes(), before)
        self.assertEqual((self.memory / "sources.md").read_text(encoding="utf-8"), self.sources_before)

    def test_undo_restores_file_and_sources(self):
        original = self.general.read_bytes()
        shorten.prepare(self.memory, self.inspect_file(), self.SHORT)
        shorten.apply_shortened(self.memory, self.general, self.home, env=self.env, now=NOW)
        res = shorten.undo_shortened(self.memory, self.general, self.home)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(self.general.read_bytes(), original)
        self.assertEqual((self.memory / "sources.md").read_text(encoding="utf-8"), self.sources_before)
        self.assertEqual(res.warnings, [])
        self.assertFalse(shorten.undo_shortened(self.memory, self.general, self.home).ok)

    def test_undo_when_both_file_and_sources_changed(self):
        original = self.general.read_bytes()
        shorten.prepare(self.memory, self.inspect_file(), self.SHORT)
        shorten.apply_shortened(self.memory, self.general, self.home, env=self.env, now=NOW)
        with open(str(self.general), "a", encoding="utf-8") as fh:
            fh.write("Added afterwards.\n")
        src_path = self.memory / "sources.md"
        src_path.write_text(src_path.read_text(encoding="utf-8") + "- `~/other.md` · skip: test\n", encoding="utf-8")
        after_src = src_path.read_text(encoding="utf-8")
        res = shorten.undo_shortened(self.memory, self.general, self.home)
        self.assertTrue(res.ok)
        self.assertEqual(self.general.read_bytes(), original)
        self.assertEqual(src_path.read_text(encoding="utf-8"), after_src)
        self.assertTrue(res.backup.read_text(encoding="utf-8").endswith("Added afterwards.\n"))
        self.assertEqual(len(res.warnings), 2)
        self.assertIn("memboard sources", res.warnings[1])


class CommandTests(Base):
    def setUp(self):
        super().setUp()
        self.m = ("--memory", str(self.memory), "--home", str(self.home))

    def test_inspect_prepare_and_apply_via_cli(self):
        code, out = run_cli("shorten", str(self.general), *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("safe to remove", out)
        short_file = self.home / "short.md"
        short_file.write_text(ApplyAndUndoTests.SHORT, encoding="utf-8")
        code, out = run_cli("shorten", str(self.general), "--prepare", "--file", str(short_file), *self.m, interactive=False)
        self.assertEqual(code, 0, out)
        before = self.general.read_bytes()
        code, out = run_cli("shorten", str(self.general), "--apply", *self.m, interactive=False)
        self.assertEqual(code, 1)
        self.assertIn("owner", out.lower())
        self.assertEqual(self.general.read_bytes(), before)
        code, out = run_cli("shorten", str(self.general), "--undo", *self.m, interactive=False)
        self.assertEqual(code, 1)
        code, out = run_cli("shorten", str(self.general), "--apply", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("--undo", out)
        code, out = run_cli("sources", str(self.memory), "--home", str(self.home))
        self.assertEqual(code, 0, out)
        self.assertNotIn("Unavailable", out)
        self.assertNotIn("Unread", out)
        code, out = run_cli("shorten", str(self.general), "--undo", *self.m)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.general.read_bytes(), before)

    def test_start_mentions_shortening_at_end(self):
        with mock.patch.dict(os.environ, {"PATH": ""}, clear=True), mock.patch.object(shorten, "WORTH_WARNING", 0):
            _, out = run_cli("start", *self.m, "--command", "memboard")
        self.assertIn("already in memory (2 sections)", out)
        self.assertTrue(out.rstrip().endswith("shorten` shows what can be safely moved out."), out)

    def test_file_flag_requires_prepare_and_actions_are_exclusive(self):
        self.assertEqual(run_cli("shorten", "--file", "x.md", *self.m)[0], 2)
        self.assertEqual(run_cli("shorten", "--prepare", "--apply", *self.m)[0], 2)


class ImprovementsTests(Base):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(shorten, "WORTH_WARNING", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def test_small_duplication_below_threshold_not_warned(self):
        with mock.patch.object(shorten, "WORTH_WARNING", 4096):
            st = scan(home=self.home, env=self.env)
            self.assertNotIn("already-in-memory", {m.key for m in improvements.propose(st, self.home)})
            self.assertEqual(start.shortening_hints(self.memory, self.home, self.env), [])

    def test_propose_detects_already_in_memory(self):
        st = scan(home=self.home, env=self.env)
        imps = {m.key: m for m in improvements.propose(st, self.home)}
        self.assertIn("already-in-memory", imps)
        self.assertIn("memboard shorten", imps["already-in-memory"].suggestion)
        self.assertIn("`~/.agents/AGENTS.md`: 2 sections", imps["already-in-memory"].where[0])
        self.assertNotIn("already-in-memory", {m.key for m in improvements.propose(st)})

    def test_start_surfaces_shortening_hints(self):
        hints = start.shortening_hints(self.memory, self.home, self.env)
        self.assertEqual(len(hints), 2)
        self.assertIn("`~/.agents/AGENTS.md` is", hints[0])
        self.assertIn("already in memory (2 sections)", hints[0])
        self.assertIn("memboard shorten", hints[1])
        (self.memory / "sources.md").write_text(template_sources(), encoding="utf-8")
        self.assertEqual(start.shortening_hints(self.memory, self.home, self.env), [])


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "home"
        (self.home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        self.memory = self.home / "memory"
        start.create_memory(self.memory)
        self.env = {"PATH": "", start.CMD_ENV: ""}

    def test_catalog_entry(self):
        spec = [s for s in catalog() if s["id"] == "antigravity"][0]
        self.assertEqual(spec["programs"], ["agy", "antigravity"])
        self.assertEqual(spec["personal"]["files"], ["~/.gemini/GEMINI.md"])
        self.assertEqual(spec["project"]["files"], ["GEMINI.md", "AGENTS.md"])
        self.assertEqual(spec["max_file_bytes"], 24000)
        self.assertNotIn("max_bytes", spec)
        self.assertEqual(
            export.for_agent("antigravity"),
            {"format": "instructions", "file": "GEMINI.md", "max_bytes": 24000},
        )
        agent = [a for a in scan(home=self.home, env=self.env).agents if a.id == "antigravity"][0]
        self.assertTrue(agent.installed)
        self.assertEqual(agent.max_file_bytes, 24000)

    def test_shares_gemini_md_and_plugs_once(self):
        pl = start.plan(self.memory, self.home, self.env, command="memboard")
        gemini_steps = [s for s in pl.steps if s.file == self.home / ".gemini" / "GEMINI.md"]
        self.assertEqual(len(gemini_steps), 1)
        self.assertEqual(gemini_steps[0].agents, ["Gemini CLI", "Antigravity"])
        self.assertEqual(gemini_steps[0].status, start.CREATE)
        start.apply_plan(pl, self.home, self.env)
        text = (self.home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
        self.assertEqual(text.count(plug.START_MARKER), 1)
        self.assertEqual(len(plug.plug_log(self.memory)), 1)
        self.assertEqual(start.plan(self.memory, self.home, self.env, command="memboard").changes, 0)

    def test_per_file_byte_limit(self):
        personal = self.home / ".gemini" / "GEMINI.md"
        personal.write_text("# Rules\n\n" + ("paddingword " * 10 + "\n") * 400, encoding="utf-8")
        imps = [m for m in improvements.propose(scan(home=self.home, env=self.env), self.home) if m.key == "truncated"]
        self.assertEqual(len(imps), 1)
        self.assertIn("Antigravity", imps[0].issue)
        self.assertIn("above 23.4 KB per file", imps[0].issue)
        self.assertIn("personal instruction file: `GEMINI.md`", imps[0].where[0])
        self.assertNotIn("memboard shorten", imps[0].suggestion)
        plug.plug(personal, self.memory, self.home, command="memboard")
        imps = [m for m in improvements.propose(scan(home=self.home, env=self.env), self.home) if m.key == "truncated"]
        self.assertIn("memboard shorten", imps[0].suggestion)
        insp = shorten.inspect(self.memory, personal, self.home, self.env)
        readers = {r.name: r for r in insp.readers}
        self.assertEqual(set(readers), {"Gemini CLI", "Antigravity"})
        self.assertIn(
            "reads up to 23.4 KB per file",
            shorten.limits_exceeded(readers["Antigravity"], insp.bytes, insp.lines)[0],
        )
        self.assertEqual(shorten.limits_exceeded(readers["Antigravity"], 1000, 10), [])
        hints = start.shortening_hints(self.memory, self.home, self.env)
        self.assertIn("does not fit in full for Antigravity", hints[0])


if __name__ == "__main__":
    unittest.main()

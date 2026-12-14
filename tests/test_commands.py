"""Full end-to-end CLI tests matching `test_ordenes.py` on temporary folders."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import guard, paths
from memboard.__main__ import main


def run_cli(*args, stdin_text=None, human=True, confirm=True):
    """Execute CLI `main(args)` capturing stdout/stderr. `human=False` simulates a non-interactive agent."""
    buf = io.StringIO()
    fake_in = mock.Mock()
    fake_in.isatty.return_value = stdin_text is None
    fake_in.buffer = io.BytesIO((stdin_text or "").encode("utf-8"))
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), \
            mock.patch("sys.stdin", fake_in), \
            mock.patch("memboard.gate.is_interactive_human", return_value=human), \
            mock.patch("memboard.gate.confirm", return_value=confirm):
        try:
            code = main(list(args))
        except SystemExit as exc:
            code = exc.code
    return code, buf.getvalue()


class TestPaths(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = self.root / "memory"
        self.memory.mkdir()
        (self.memory / "MEMORY.md").write_text("# Rules\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_explicit_path_wins_over_everything(self):
        env = {paths.ENV_VAR: "/other"}
        self.assertEqual(paths.locate("/given", self.home, env), Path("/given"))

    def test_env_var_wins_over_remembered_path(self):
        paths.remember(self.memory, self.home, {})
        self.assertEqual(paths.locate(None, self.home, {paths.ENV_VAR: "/other"}), Path("/other"))

    def test_remember_and_locate(self):
        ptr = paths.remember(self.memory, self.home, {})
        self.assertEqual(ptr, self.home / ".config" / "memboard" / "memory")
        self.assertEqual(paths.locate(None, self.home, {}, cwd=self.home), self.memory)

    def test_walks_up_from_cwd(self):
        inside = self.memory / "pages"
        inside.mkdir()
        self.assertEqual(paths.locate(None, self.home, {}, cwd=inside), self.memory)

    def test_returns_none_when_no_memory_configured(self):
        self.assertIsNone(paths.locate(None, self.home, {}, cwd=self.home))


class TestCommands(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = self.root / "my-memory"
        cfg_dir = str(self.root / "cfg")
        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_CONFIG_HOME": cfg_dir,
            "APPDATA": cfg_dir,
            "MEMBOARD_WORKSHOP": str(self.root / "workshop"),
        })
        self.env_patch.start()
        os.environ.pop(paths.ENV_VAR, None)
        os.environ.pop(paths.LEGACY_ENV_VAR, None)
        os.environ.pop("MEMBOARD_COMMAND", None)
        code, out = run_cli("init", str(self.memory))
        self.assertEqual(code, 0, out)
        self.m = ("--memory", str(self.memory))

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_init_creates_complete_healthy_memory(self):
        for fname in ("MEMORY.md", "index.md", "log.md", "sources.md"):
            self.assertTrue((self.memory / fname).is_file(), fname)
        self.assertTrue((self.memory / "pages").is_dir())
        code, out = run_cli("health", str(self.memory))
        self.assertEqual(code, 0, out)

    def test_init_refuses_non_empty_folder(self):
        code, out = run_cli("init", str(self.memory))
        self.assertEqual(code, 1)
        self.assertIn("not empty", out)

    def test_use_remembers_memory_for_subsequent_commands(self):
        code, _ = run_cli("use", str(self.memory))
        self.assertEqual(code, 0)
        code, out = run_cli("history")
        self.assertEqual(code, 0, out)
        self.assertIn("No recorded edits", out)

    def test_use_rejects_non_memory_folder(self):
        code, out = run_cli("use", str(self.root))
        self.assertEqual(code, 1)
        self.assertIn("No memory found", out)

    def test_note_search_and_undo(self):
        text = "# Coffee\n\nPrefers black espresso without sugar. See [[ghost]].\n"
        code, out = run_cli("note", "coffee", "--author", "tester", "--summary", "Coffee habits",
                            *self.m, stdin_text=text)
        self.assertEqual(code, 0, out)
        self.assertIn("ID: ", out)
        self.assertIn("Warning: ", out)
        self.assertIn("[[coffee]]", (self.memory / "index.md").read_text(encoding="utf-8"))

        code, out = run_cli("search", "sugar", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("pages/coffee.md", out)

        code, out = run_cli("undo", "--author", "tester", *self.m)
        self.assertEqual(code, 0, out)
        self.assertFalse((self.memory / "pages" / "coffee.md").exists())
        self.assertNotIn("[[coffee]]", (self.memory / "index.md").read_text(encoding="utf-8"))

    def test_note_replace_line_and_aliases(self):
        text = "# Elena\n\n- Works at North Clinic.\n- Available Tuesdays.\n"
        code, out = run_cli("note", "elena", "--author", "tester", "--summary", "Contact",
                            "--alias", "Eli", "--alias", "Dr. Ortiz", *self.m, stdin_text=text)
        self.assertEqual(code, 0, out)
        pfile = self.memory / "pages" / "elena.md"
        self.assertIn("aliases: [Eli, Dr. Ortiz]", pfile.read_text(encoding="utf-8"))

        code, out = run_cli("note", "elena", "--author", "tester", "--replace", "North Clinic",
                            "--with", "- Runs a private practice.", "--until", "2026-11-30", *self.m)
        self.assertEqual(code, 0, out)
        body = pfile.read_text(encoding="utf-8")
        self.assertIn("- Runs a private practice.\n- Available Tuesdays.", body)
        self.assertIn("## Before\n\n- Until 2026-11-30: Works at North Clinic.", body)

        code, out = run_cli("search", "eli", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("pages/elena.md", out)

        self.assertEqual(run_cli("note", "elena", "--author", "tester", "--replace", "not on page", *self.m)[0], 1)
        self.assertEqual(run_cli("note", "elena", "--author", "tester", "--with", "- Something.", *self.m)[0], 2)
        code, out = run_cli("note", "elena", "--author", "tester", "--alias", "Eli, from clinic", *self.m)
        self.assertEqual(code, 1, out)
        self.assertIn("comma", out.lower())
        code, out = run_cli("note", "elena", "--author", "tester", "--no-aliases", *self.m)
        self.assertEqual(code, 0, out)
        self.assertNotIn("aliases:", pfile.read_text(encoding="utf-8"))

    def test_note_with_empty_stdin_preserves_body(self):
        text = "# Coffee\n\nNo sugar.\n"
        self.assertEqual(run_cli("note", "coffee", "--author", "tester", "--summary", "Coffee",
                                 *self.m, stdin_text=text)[0], 0)
        pfile = self.memory / "pages" / "coffee.md"
        code, out = run_cli("note", "coffee", "--author", "tester", "--location", "Home · kitchen",
                            *self.m, stdin_text="")
        self.assertEqual(code, 0, out)
        self.assertIn("No sugar.", pfile.read_text(encoding="utf-8"))
        self.assertIn("Home · kitchen", pfile.read_text(encoding="utf-8"))
        code, out = run_cli("note", "coffee", "--author", "tester", *self.m, stdin_text="With milk.\n")
        self.assertEqual(code, 1, out)
        self.assertIn("No sugar.", pfile.read_text(encoding="utf-8"))

    def test_search_as_of_and_before_command(self):
        res = guard.note(self.memory, "hosting", "tester", "# Hosting\n\n- Site runs on Green Cloud.\n",
                         summary="Hosting provider", now=datetime(2026, 3, 1, 10, 0))
        self.assertTrue(res.ok, res.message)
        res = guard.note(self.memory, "hosting", "tester", replace="Green Cloud",
                         with_line="- Site runs on Blue Rock.", until="2026-09-30", now=datetime(2026, 10, 1, 10, 0))
        self.assertTrue(res.ok, res.message)
        code, out = run_cli("search", "site", "--as-of", "2026-05-01", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("Green Cloud", out)
        code, out = run_cli("before", "hosting", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("2026-09-30", out)
        self.assertIn("Green Cloud", out)
        code, out = run_cli("before", "hosting", "--as-of", "2026-05-01", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("Green Cloud", out)
        self.assertNotIn("Blue Rock", out)
        self.assertEqual(run_cli("before", "hosting", "--as-of", "may", *self.m)[0], 2)

    def test_note_redacts_secrets_from_disk_and_output(self):
        secret = "ghp_" + "a1B2c3D4e5" * 4
        code, out = run_cli("note", "acct", "--author", "tester", "--summary", "An account",
                            *self.m, stdin_text="# Account\n\nToken is %s here.\n" % secret)
        self.assertEqual(code, 0, out)
        self.assertNotIn(secret, out)
        self.assertIn("GitHub", out)
        for path in self.memory.rglob("*"):
            if path.is_file():
                self.assertNotIn(secret, path.read_text(encoding="utf-8", errors="replace"), str(path))

    def test_note_without_text_or_existing_page_fails_cleanly(self):
        code, out = run_cli("note", "missing", "--author", "tester", *self.m)
        self.assertEqual(code, 1)
        self.assertIn("does not exist", out)

    def test_missing_memory_exits_with_code_2(self):
        with mock.patch("pathlib.Path.cwd", return_value=self.root):
            code, out = run_cli("search", "anything")
        self.assertEqual(code, 2)
        self.assertIn("Memory not found", out)


class TestExtendedCommands(unittest.TestCase):
    """Settings, proposals, review, collect, export, profile, import-origin, view, plug, and start."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = self.root / "my-memory"
        cfg_dir = str(self.root / "cfg")
        self.env_patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_CONFIG_HOME": cfg_dir,
            "APPDATA": cfg_dir,
            "MEMBOARD_WORKSHOP": str(self.root / "workshop"),
        })
        self.env_patch.start()
        os.environ.pop(paths.ENV_VAR, None)
        os.environ.pop(paths.LEGACY_ENV_VAR, None)
        os.environ.pop("MEMBOARD_COMMAND", None)
        self.assertEqual(run_cli("init", str(self.memory))[0], 0)
        self.m = ("--memory", str(self.memory))
        code, out = run_cli("note", "coffee", "--author", "tester", "--summary", "Coffee habits",
                            *self.m, stdin_text="# Coffee\n\nNo sugar.\n")
        self.assertEqual(code, 0, out)

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def _page(self, name="coffee"):
        return (self.memory / "pages" / (name + ".md")).read_text(encoding="utf-8")

    def _propose(self, body="# Coffee\n\nNo sugar and strong.\n"):
        items = [{"kind": "outdated", "title": "Stronger coffee", "why": "Stated yesterday.",
                  "pages": ["coffee"], "changes": [{"page": "coffee", "body": body}]}]
        code, out = run_cli("propose", "--from", "tester", *self.m, stdin_text=json.dumps(items))
        self.assertEqual(code, 0, out)
        return out.split("Saved proposal ")[1].split(":")[0]

    def test_settings_list_set_validate_and_reset(self):
        code, out = run_cli("settings", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("owner", out)
        self.assertIn("Host settings", out)
        code, out = run_cli("settings", "owner", "ana", *self.m)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads((self.memory / "settings.json").read_text(encoding="utf-8")), {"owner": "ana"})
        code, out = run_cli("settings", "view.minutes", "5", *self.m)
        self.assertEqual(code, 0, out)
        self.assertTrue((self.root / "cfg" / "memboard" / "settings.json").is_file())
        self.assertEqual(run_cli("settings", "owner", "Ana Perez", *self.m)[0], 1)
        self.assertEqual(run_cli("settings", "unknown-key", "1", *self.m)[0], 1)
        self.assertEqual(run_cli("settings", "summary.max_chars", "many", *self.m)[0], 1)
        code, out = run_cli("settings", "owner", "--reset", *self.m)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads((self.memory / "settings.json").read_text(encoding="utf-8")), {})

    def test_proposal_does_not_edit_until_accepted_and_can_be_undone(self):
        before = self._page()
        pid = self._propose()
        self.assertEqual(self._page(), before)
        code, out = run_cli("proposals", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn(pid, out)
        code, out = run_cli("proposals", pid, *self.m)
        self.assertIn("No sugar and strong.", out)
        self.assertEqual(run_cli("settings", "owner", "ana", *self.m)[0], 0)
        code, out = run_cli("accept", pid, *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("strong", self._page())
        self.assertIn("authors: [tester, ana]", self._page())
        self.assertIn("undo", out)
        self.assertIn("No pending proposals", run_cli("proposals", *self.m)[1])
        code, out = run_cli("undo", "--author", "ana", *self.m)
        self.assertEqual(code, 0, out)
        self.assertEqual(self._page(), before)

    def test_multi_option_proposal_applies_selected_number(self):
        items = [{"kind": "contradiction", "title": "Coffee: sugar or no sugar", "why": "Unclear.",
                  "conflicts": [{"page": "coffee", "says": "No sugar."}],
                  "options": [
                      {"title": "No sugar", "changes": [{"page": "coffee", "append": "Confirmed: no sugar."}]},
                      {"title": "With sugar", "note": "Updates page.",
                       "changes": [{"page": "coffee", "append": "Now with sugar."}]},
                  ]}]
        code, out = run_cli("propose", "--from", "tester", *self.m, stdin_text=json.dumps(items))
        self.assertEqual(code, 0, out)
        pid = json.loads(next((self.memory / "proposals").glob("*.json")).read_text(encoding="utf-8"))["id"]
        code, out = run_cli("proposals", pid, *self.m)
        self.assertIn("Conflicts:", out)
        self.assertIn("--- Option 2: With sugar", out)
        self.assertIn("accept %s --option <N>" % pid, out)
        self.assertEqual(run_cli("settings", "owner", "ana", *self.m)[0], 0)
        code, out = run_cli("accept", pid, *self.m)
        self.assertEqual(code, 1)
        self.assertIn("multiple options", out)
        code, out = run_cli("accept", pid, "--option", "2", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("Now with sugar.", self._page())
        self.assertNotIn("Confirmed", self._page())

    def test_profile_and_import_origin(self):
        code, out = run_cli("profile", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("do not have an owner profile", out)
        self.assertIn("propose", out)
        code, out = run_cli("import-origin", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("ChatGPT (`chatgpt`): nothing imported yet", out)
        before = self._page()
        code, out = run_cli("import-origin", "chatgpt", "--author", "ana", *self.m, stdin_text="- Drinks black coffee\n")
        self.assertEqual(code, 0, out)
        self.assertIn("unread", out)
        self.assertIn("Give an agent this prompt", out)
        self.assertEqual(self._page(), before)
        self.assertEqual(len(list((self.memory / "origins" / "chatgpt").glob("*.md"))), 1)
        self.assertEqual(run_cli("import-origin", "unknown-ai", "--author", "ana", *self.m, stdin_text="x")[0], 1)

    def test_reject_prevents_resubmission_of_same_proposal(self):
        pid = self._propose()
        code, out = run_cli("reject", pid, "--note", "Not true", *self.m)
        self.assertEqual(code, 0, out)
        items = [{"kind": "outdated", "title": "Same thing again", "why": "Trying again.", "pages": ["coffee"],
                  "changes": [{"page": "coffee", "append": "Strong."}]}]
        code, out = run_cli("propose", "--from", "tester", *self.m, stdin_text=json.dumps(items))
        self.assertEqual(code, 1, out)
        self.assertIn("rejected", out.lower())

    def test_propose_invalid_json_reports_error(self):
        code, out = run_cli("propose", "--from", "tester", *self.m, stdin_text="not json")
        self.assertEqual(code, 1)
        self.assertIn("JSON array", out)

    def test_review_prompt_and_response(self):
        code, out = run_cli("review", "--prompt", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("coffee", out)
        self.assertNotIn("No sugar.", out)
        self.assertIn("No sugar.", run_cli("review", "--prompt", "--full", *self.m)[1])

        resp = self.root / "response.txt"
        resp.write_text("Here:\n```json\n%s\n```\n" % json.dumps([
            {"kind": "cleanup", "title": "Clearer summary", "why": "More specific.", "pages": ["coffee"],
             "changes": [{"page": "coffee", "summary": "How the owner takes coffee"}]}]), encoding="utf-8")
        self.assertEqual(run_cli("review", "--response", str(resp), *self.m)[0], 2)
        code, out = run_cli("review", "--response", str(resp), "--author", "tester", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("Saved proposal", out)
        self.assertIn("review | Memory review", (self.memory / "log.md").read_text(encoding="utf-8"))
        code, out = run_cli("review", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("Last review:", out)

    def test_review_without_configured_command_invokes_nothing(self):
        with mock.patch("subprocess.run") as run_mock:
            code, out = run_cli("review", *self.m)
        self.assertEqual(code, 0, out)
        run_mock.assert_not_called()
        self.assertIn("never invokes a model", out)

    def test_collect_records_manual_page_edits_and_supports_undo(self):
        code, out = run_cli("collect", "--dry-run", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("initial snapshot", out)
        self.assertEqual(run_cli("collect", *self.m)[0], 0)
        pfile = self.memory / "pages" / "coffee.md"
        pfile.write_text(self._page().replace("No sugar.", "With milk."), encoding="utf-8")
        code, out = run_cli("collect", "--dry-run", *self.m)
        self.assertIn("coffee — edited", out)
        self.assertEqual(run_cli("settings", "owner", "ana", *self.m)[0], 0)
        code, out = run_cli("collect", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("authors: [tester, ana]", self._page())
        self.assertIn("No uncollected manual edits", run_cli("collect", "--dry-run", *self.m)[1])
        code, out = run_cli("undo", "--author", "ana", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("No sugar.", self._page())

    def test_export_writes_outside_memory_and_blocks_inside(self):
        self.assertEqual(run_cli("export", *self.m)[0], 2)
        code, out = run_cli("export", "--format", "single-file", *self.m)
        self.assertEqual(code, 0, out)
        exported = self.root / "workshop" / "exported" / "my-memory-single-file" / "memory.md"
        self.assertIn("No sugar.", exported.read_text(encoding="utf-8"))
        code, out = run_cli("export", "--for", "codex", "--output", str(self.root / "for-codex"), *self.m)
        self.assertEqual(code, 0, out)
        self.assertTrue((self.root / "for-codex" / "AGENTS.md").is_file())
        code, out = run_cli("export", "--format", "single-file", "--output", str(self.memory / "copy"), *self.m)
        self.assertEqual(code, 1)
        self.assertFalse((self.memory / "copy").exists())

    def test_view_plug_start_instructions_and_sources(self):
        code, out = run_cli("view", *self.m)
        self.assertEqual(code, 0, out)
        self.assertTrue((self.root / "workshop" / "my-memory.html").is_file())
        (self.home / ".codex").mkdir()
        codex_md = self.home / ".codex" / "AGENTS.md"
        codex_md.write_text("# Codex rules\n", encoding="utf-8")
        # The runner may not have `memboard` on PATH: point start at a launcher file explicitly.
        launcher = self.root / "bin" / "memboard"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text("", encoding="utf-8")
        code, out = run_cli("start", "--apply", *self.m, "--home", str(self.home), "--command", str(launcher))
        self.assertEqual(code, 0, out)
        self.assertIn("<!-- memboard: start", codex_md.read_text(encoding="utf-8"))
        self.assertEqual(run_cli("unplug", str(codex_md), *self.m, "--home", str(self.home))[0], 0)
        self.assertEqual(run_cli("instructions", "--home", str(self.home), "--json")[0], 0)
        self.assertEqual(run_cli("sources", str(self.memory), "--home", str(self.home))[0], 0)


if __name__ == "__main__":
    unittest.main()

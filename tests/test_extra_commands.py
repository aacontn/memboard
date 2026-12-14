"""Full end-to-end CLI tests matching `test_otras_ordenes.py` plus hook, capture, and shorten CLI."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from memboard import FORMAT_VERSION, __version__, extra_commands, hook, paths, proposals
from tests.test_commands import run_cli


class TestExtraCommands(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = self.root / "my-memory"
        (self.root / "gitconfig").write_bytes(b"")
        cfg_dir = str(self.root / "cfg")
        for p in (
            mock.patch.dict(os.environ, {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "XDG_CONFIG_HOME": cfg_dir,
                "APPDATA": cfg_dir,
                "MEMBOARD_WORKSHOP": str(self.root / "workshop"),
                "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
                "GIT_CONFIG_NOSYSTEM": "1",
            }),
            mock.patch.object(Path, "home", return_value=self.home),
        ):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop(paths.ENV_VAR, None)
        os.environ.pop(paths.LEGACY_ENV_VAR, None)
        os.environ.pop("MEMBOARD_COMMAND", None)
        self.assertEqual(run_cli("init", str(self.memory))[0], 0)
        self.m = ("--memory", str(self.memory))

    def _note(self, name, body, author="codex", human=False, extra=()):
        code, out = run_cli("note", name, "--author", author, "--summary", "Test note", *extra,
                            *self.m, stdin_text=body, human=human)
        self.assertEqual(code, 0, out)
        return out

    # --- Provenance & expiring ---

    def test_provenance_shows_author_per_span(self):
        self._note("coffee", "# Coffee\n\nNo sugar.\n")
        code, out = run_cli("note", "coffee", "--author", "claude-code", "--append", *self.m,
                            stdin_text="Prefers medium roast.\n", human=False)
        self.assertEqual(code, 0, out)
        code, out = run_cli("provenance", "coffee", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("codex", out)
        self.assertIn("claude-code", out)
        self.assertIn("    Prefers medium roast.", out)
        self.assertEqual(run_cli("provenance", "coffee.md", *self.m)[0], 0)
        code, out = run_cli("provenance", "missing", *self.m)
        self.assertEqual(code, 1)
        self.assertIn("not found", out)

    def test_expiring_lists_expired_and_upcoming_markers(self):
        self.assertIn("Nothing expired", run_cli("expiring", *self.m)[1])
        self.assertIn("No expiring facts", run_cli("expiring", "--all", *self.m)[1])
        self._note("coffee", "# Coffee\n\nPromo ended (expires 2020-01-01).\n\n"
                             "Contract runs (expires 2099-01-01).\n")
        code, out = run_cli("expiring", *self.m)
        self.assertEqual(code, 0)
        self.assertIn("2020-01-01 (expired", out)
        self.assertNotIn("2099-01-01", out)
        self.assertIn("2099-01-01 (expires in", run_cli("expiring", "--all", *self.m)[1])

    # --- Updates / unseen ---

    def test_updates_marked_seen_by_owner_only(self):
        self.assertIn("No new agent edits", run_cli("updates", *self.m)[1])
        self._note("coffee", "# Coffee\n\nNo sugar.\n", extra=("--why", "Said today"))
        code, out = run_cli("updates", *self.m)
        self.assertEqual(code, 0)
        self.assertIn("codex", out)
        self.assertIn("coffee (new)", out)
        self.assertIn("Said today", out)
        code, out = run_cli("updates", "--seen", *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("reserved for the owner", out)
        self.assertIn("coffee", run_cli("updates", *self.m)[1])
        self.assertEqual(run_cli("updates", "--seen", *self.m)[0], 0)
        self.assertIn("No new agent edits since", run_cli("updates", *self.m)[1])

    def test_owner_edits_do_not_appear_as_agent_updates(self):
        self._note("coffee", "# Coffee\n\nNo sugar.\n", author="owner", human=True)
        self.assertIn("No new agent edits", run_cli("updates", *self.m)[1])

    # --- Search index ---

    def test_index_built_outside_memory_and_dropped(self):
        self._note("coffee", "# Coffee\n\nNo sugar.\n")
        before = sorted(p.name for p in self.memory.iterdir())
        with mock.patch.dict(os.environ):
            os.environ.pop("MEMBOARD_NO_INDEX", None)
            code, out = run_cli("index", *self.m)
            self.assertEqual(code, 0, out)
            self.assertIn("Index up to date", out)
            self.assertIn("Keyword search active", out)
            dbs = list((self.root / "cfg").rglob("*.sqlite"))
            self.assertEqual(len(dbs), 1)
            self.assertEqual(run_cli("index", "--rebuild", *self.m)[0], 0)
            code, out = run_cli("index", "--drop", *self.m)
            self.assertEqual(code, 0)
            self.assertFalse(dbs[0].exists())
        self.assertEqual(sorted(p.name for p in self.memory.iterdir()), before)

    # --- Sessions ---

    def test_sessions_stay_off_until_owner_enables_setting(self):
        with mock.patch("memboard.sessions.collect") as collect_mock:
            code, out = run_cli("sessions", *self.m)
            self.assertEqual(code, 1)
            self.assertIn("disabled", out)
            self.assertEqual(run_cli("sessions", "--prompt", *self.m, human=False)[0], 1)
            collect_mock.assert_not_called()
        code, out = run_cli("settings", "sessions.read", "yes", *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("reserved for the owner", out)
        self.assertEqual(run_cli("sessions", *self.m)[0], 1)

    def test_sessions_enabled_with_no_conversations(self):
        self.assertEqual(run_cli("settings", "sessions.read", "yes", *self.m)[0], 0)
        code, out = run_cli("sessions", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("No new agent sessions", out)
        code, out = run_cli("sessions", "--prompt", *self.m, human=False)
        self.assertEqual(code, 0, out)

    def test_sessions_response_stages_proposals_without_editing(self):
        self._note("coffee", "# Coffee\n\nNo sugar.\n")
        items = [{"kind": "outdated", "title": "Stronger coffee", "why": "From chat.",
                  "pages": ["coffee"], "changes": [{"page": "coffee", "body": "# Coffee\n\nStrong.\n"}]}]
        resp = self.root / "response.json"
        resp.write_text(json.dumps(items), encoding="utf-8")
        self.assertEqual(run_cli("sessions", "--response", str(resp), *self.m, human=False)[0], 2)
        code, out = run_cli("sessions", "--response", str(resp), "--author", "owner", *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("cannot sign on their behalf", out)
        code, out = run_cli("sessions", "--response", str(resp), "--author", "codex", *self.m, human=False)
        self.assertEqual(code, 0, out)
        pending = proposals.list_proposals(self.memory, proposals.PENDING)
        self.assertEqual([p.author for p in pending], ["codex"])
        self.assertIn("No sugar", (self.memory / "pages" / "coffee.md").read_text(encoding="utf-8"))

    # --- Sync ---

    @unittest.skipUnless(shutil.which("git"), "git required")
    def test_sync_connect_requires_owner_and_syncs_cleanly(self):
        replica = self.root / "shared-replica"
        code, out = run_cli("sync", "--status", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("Not connected", out)
        code, out = run_cli("sync", "--connect", str(replica), *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("reserved for the owner", out)
        code, out = run_cli("sync", "--connect", str(replica), *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("Shared folder:", run_cli("sync", "--status", *self.m)[1])
        code, out = run_cli("sync", *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("Missing `--author`", out)
        self.assertEqual(run_cli("sync", "--author", "owner", *self.m, human=False)[0], 1)
        self._note("coffee", "# Coffee\n\nNo sugar.\n")
        self.assertEqual(run_cli("sync", "--author", "codex", *self.m, human=False)[0], 0)
        self.assertEqual(run_cli("sync", *self.m)[0], 0)
        self.assertEqual(run_cli("sync", "--disconnect", *self.m, human=False)[0], 1)
        self.assertEqual(run_cli("sync", "--disconnect", *self.m)[0], 0)

    # --- Upgrade, format version, template, version & connector ---

    def test_upgrade_diffs_and_only_owner_applies(self):
        rules = self.memory / "MEMORY.md"
        self.assertEqual(extra_commands.memory_format(self.memory), FORMAT_VERSION)
        self.assertIn("already up to date", run_cli("upgrade", *self.m)[1])
        latest = rules.read_text(encoding="utf-8")
        old = latest.replace(extra_commands.FORMAT_MARKER % FORMAT_VERSION, "").rstrip("\n") + "\n\nMy custom rule.\n"
        rules.write_text(old, encoding="utf-8")
        self.assertEqual(extra_commands.memory_format(self.memory), 0)
        code, out = run_cli("upgrade", *self.m, human=False)
        self.assertEqual(code, 0, out)
        self.assertIn("-My custom rule.", out)
        self.assertIn("Format 0 -> %d" % FORMAT_VERSION, out)
        self.assertEqual(rules.read_text(encoding="utf-8"), old)
        code, out = run_cli("upgrade", "--apply", *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("reserved for the owner", out)
        self.assertEqual(rules.read_text(encoding="utf-8"), old)
        code, out = run_cli("upgrade", "--apply", *self.m)
        self.assertEqual(code, 0, out)
        self.assertEqual(rules.read_text(encoding="utf-8"), latest)
        saved_id = out.split("history/objects/")[1].strip().rstrip(".")
        self.assertEqual((self.memory / "history" / "objects" / saved_id).read_text(encoding="utf-8"), old)
        self.assertIn("Memory rules", (self.memory / "log.md").read_text(encoding="utf-8"))

    def test_newer_format_memory_is_refused(self):
        rules = self.memory / "MEMORY.md"
        text = rules.read_text(encoding="utf-8").replace(
            extra_commands.FORMAT_MARKER % FORMAT_VERSION,
            extra_commands.FORMAT_MARKER % (FORMAT_VERSION + 5),
        )
        rules.write_text(text, encoding="utf-8")
        code, out = run_cli("upgrade", "--apply", *self.m)
        self.assertEqual(code, 1)
        self.assertIn("newer format", out)
        self.assertEqual(rules.read_text(encoding="utf-8"), text)
        code, out = run_cli("note", "coffee", "--author", "codex", "--summary", "x", *self.m,
                            stdin_text="# Coffee\n", human=False)
        self.assertEqual(code, 1)
        self.assertIn("format", out.lower())
        self.assertFalse((self.memory / "pages" / "coffee.md").exists())

    def test_template_ships_inside_package(self):
        folder = extra_commands.template_dir()
        for fname in ("MEMORY.md", "index.md", "log.md"):
            self.assertTrue((folder / fname).is_file(), fname)
        self.assertIn(extra_commands.FORMAT_MARKER % FORMAT_VERSION,
                      (folder / "MEMORY.md").read_text(encoding="utf-8"))

    def test_version_and_connector_show(self):
        code, out = run_cli("version")
        self.assertEqual(code, 0)
        self.assertIn(__version__, out)
        code, out = run_cli("connector", "--show", "--author", "claude-app", *self.m)
        self.assertEqual(code, 0, out)
        cfg = json.loads(out[out.index("{"):out.rindex("}") + 1])
        srv = cfg["mcpServers"]["memboard"]
        self.assertIn("connector", srv["args"])
        self.assertIn("claude-app", srv["args"])
        self.assertEqual(run_cli("connector", "--show", "--author", "owner", *self.m)[0], 2)
        self.assertEqual(list(self.home.iterdir()), [])

    # --- Handoff & resume ---

    def test_handoff_and_resume_end_to_end(self):
        repo = self.home / "Developer" / "My Shop"
        (repo / ".git").mkdir(parents=True)
        text = "Goal: accept cards.\nDone: form.\nNext: payment webhook.\n"
        with mock.patch("memboard.handoff.current_dir", return_value=repo):
            code, out = run_cli("resume", *self.m, human=False)
            self.assertEqual(code, 0, out)
            self.assertIn("No handoffs found for 'my-shop'", out)

            code, out = run_cli("handoff", *self.m, stdin_text=text, human=False)
            self.assertEqual(code, 1)
            self.assertIn("--author", out)
            code, out = run_cli("handoff", "--author", "owner", *self.m, stdin_text=text, human=False)
            self.assertEqual(code, 1, out)
            self.assertFalse((self.memory / "handoffs").exists())

            code, out = run_cli("handoff", "--author", "codex", *self.m, stdin_text=text, human=False)
            self.assertEqual(code, 0, out)
            self.assertIn("resume --work my-shop", out)

            code, out = run_cli("resume", *self.m, human=False)
            self.assertEqual(code, 0, out)
            self.assertIn("codex", out)
            self.assertIn("Next: payment webhook.", out)

        fpath = self.root / "handoff.md"
        fpath.write_text("Next: publish the site.\n", encoding="utf-8")
        code, out = run_cli("handoff", "--work", "The Site", "--file", str(fpath), *self.m)
        self.assertEqual(code, 0, out)
        row = json.loads((self.memory / "handoffs" / "the-site.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(row["author"], "owner")

        code, out = run_cli("resume", "--all", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("the-site", out)
        self.assertIn("my-shop", out)

        code, out = run_cli("resume", "--work", "missing-work", *self.m)
        self.assertEqual(code, 0, out)
        self.assertIn("No handoffs found for 'missing-work'", out)
        self.assertIn("the-site", out)

        self.assertEqual(list((self.memory / "pages").iterdir()), [])
        self.assertNotIn("handoff", (self.memory / "log.md").read_text(encoding="utf-8").lower())

    def test_handoff_missing_text_or_work_slug(self):
        with mock.patch("memboard.handoff.current_dir", return_value=self.home):
            code, out = run_cli("handoff", "--author", "codex", *self.m, stdin_text="Next: x.", human=False)
            self.assertEqual(code, 1)
            self.assertIn("--work", out)
            code, out = run_cli("resume", *self.m)
            self.assertEqual(code, 1)
            self.assertIn("--work", out)
        code, out = run_cli("handoff", "--author", "codex", "--work", "shop", *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("Goal:", out)
        self.assertEqual(run_cli("handoff", "--author", "codex", "--work", "!!", *self.m, stdin_text="x", human=False)[0], 1)
        code, out = run_cli("resume", "--all", *self.m)
        self.assertEqual(code, 0)
        self.assertIn("No active handoffs", out)
        self.assertFalse((self.memory / "handoffs").exists())

    def test_close_handoff_via_cli(self):
        self.assertEqual(run_cli("handoff", "--author", "codex", "--work", "shop", *self.m,
                                 stdin_text="Next: a.", human=False)[0], 0)
        code, out = run_cli("handoff", "--close", "--work", "shop", *self.m, human=False)
        self.assertEqual(code, 1)
        self.assertIn("--author", out)
        code, out = run_cli("handoff", "--close", "--work", "shop", "--author", "codex", "--note", "Done.",
                            *self.m, human=False)
        self.assertEqual(code, 0, out)
        self.assertIn("closed", out.lower())
        self.assertIn("No active handoffs", run_cli("resume", "--all", *self.m)[1])
        code, out = run_cli("resume", "--work", "shop", *self.m)
        self.assertEqual(code, 0)
        self.assertIn("Done.", out)
        self.assertIn("Next: a.", out)
        code, out = run_cli("handoff", "--close", "--work", "missing", "--author", "codex", *self.m, human=False)
        self.assertEqual(code, 1)

    def test_new_memory_rules_document_handoffs(self):
        rules = (self.memory / "MEMORY.md").read_text(encoding="utf-8")
        for token in ("handoffs/", "memboard resume", "memboard handoff", "memory_resume", "memory_handoff"):
            self.assertIn(token, rules)

    def test_hook_capture_context_and_shorten_cli(self):
        claude_dir = self.home / ".claude"
        claude_dir.mkdir()
        (claude_dir / "settings.json").write_text("{}\n", encoding="utf-8")
        code, out = run_cli("hook", "--apply", "--command", "memboard", "--capture", *self.m, "--home", str(self.home))
        self.assertEqual(code, 0, out)
        self.assertTrue(hook.status(self.home, dict(os.environ))["installed"])
        self.assertEqual(run_cli("resume", "--hook", "--agent", "claude-code", *self.m, stdin_text="{}")[0], 0)
        self.assertEqual(run_cli("capture", "--hook", "--agent", "claude-code", *self.m, stdin_text="{}")[0], 0)
        sess_file = self.root / "sess.jsonl"
        sess_file.write_text(json.dumps({"type": "user", "timestamp": "2026-05-01T10:00:00Z",
                                         "message": {"content": "Remember I drink tea."}}) + "\n", encoding="utf-8")
        self.assertEqual(run_cli("capture", "--session", str(sess_file), *self.m)[0], 0)
        self.assertEqual(run_cli("context", "--folder", str(self.home), *self.m)[0], 0)
        self.assertEqual(run_cli("hook", "--remove", "--home", str(self.home))[0], 0)

        personal = claude_dir / "CLAUDE.md"
        self._note("style", "# Style\n\nUse dataclasses.\n")
        personal.write_text("# Personal rules\n\nKeep code clean.\n\n## Style\n\nUse dataclasses.\n", encoding="utf-8")
        self.assertEqual(run_cli("plug", str(personal), *self.m, "--home", str(self.home))[0], 0)
        (self.memory / "sources.md").write_text(
            "# Sources\n\n## Tracked locations\n\n- `~/.claude/CLAUDE.md#`\n\n## Read\n\n"
            "- `~/.claude/CLAUDE.md#(intro)` · skip: kept\n"
            "- `~/.claude/CLAUDE.md#Style` · [[style]]\n",
            encoding="utf-8",
        )
        self.assertEqual(run_cli("sources", str(self.memory), "--stamp", "--home", str(self.home))[0], 0)
        short_draft = self.root / "short.md"
        short_draft.write_text("# Personal rules\n\nKeep code clean.\n", encoding="utf-8")
        self.assertEqual(run_cli("shorten", str(personal), "--prepare", "--file", str(short_draft),
                                 *self.m, "--home", str(self.home))[0], 0)
        self.assertEqual(run_cli("shorten", str(personal), "--apply", *self.m, "--home", str(self.home))[0], 0)
        self.assertEqual(run_cli("shorten", str(personal), "--undo", *self.m, "--home", str(self.home))[0], 0)
        self.assertIn("Use dataclasses.", personal.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

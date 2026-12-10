"""Tests for hook startup context assembly and Claude Code settings hook installation."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import config, handoff, hook, paths, start
from memboard.__main__ import main as cli_main


def run_cli(*args: str, stdin_text: str = "", interactive: bool = True):
    out = io.StringIO()
    fake_in = io.TextIOWrapper(io.BytesIO(stdin_text.encode("utf-8")), encoding="utf-8")
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
            mock.patch.object(os, "environ", os.environ), \
            mock.patch("sys.stdin", fake_in), \
            mock.patch("memboard.gate.is_interactive_human", return_value=interactive):
        try:
            code = cli_main(list(args))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, out.getvalue()

TEXT = "Goal: shop checkout.\nDone: payment form.\nNext: wire payment webhook.\nWatch: leave orders untouched."
NOW = datetime(2026, 12, 10, 9, 0, 0)

SETTINGS = {
    "theme": "dark",
    "permissions": {"allow": ["Bash(ls:*)"]},
    "hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/bin/true", "timeout": 10}]}],
        "SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "echo hello"}]}],
    },
}


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        for patcher in (
            mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "config")}),
            mock.patch.object(Path, "home", return_value=self.home),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for var in (paths.ENV_VAR, paths.LEGACY_ENV_VAR, "MEMBOARD_COMMAND", "MEMBOARD_COMANDO", "CLAUDE_CONFIG_DIR"):
            os.environ.pop(var, None)
        self.memory = self.root / "memory"
        start.create_memory(self.memory)
        self.repo = self.home / "Developer" / "shop"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / "src").mkdir()
        self.env = {}

    def run_start(self, source="startup", folder=None, **opts):
        payload = {"cwd": str(folder or self.repo / "src"), "source": source, "hook_event_name": "SessionStart"}
        return hook.on_start(
            self.memory,
            payload,
            opts.pop("command", "memboard"),
            opts.pop("agent", "claude-code"),
            self.env,
            NOW,
        )

    def leave(self, day=9, text=TEXT, author="codex"):
        res = handoff.leave(self.memory, author, text, work="shop", now=datetime(2026, 12, day, 10, 0, 0))
        self.assertTrue(res.ok, res.message)

    def claude_settings(self, content=SETTINGS):
        path = self.home / ".claude" / "settings.json"
        path.parent.mkdir(exist_ok=True)
        if content is not None:
            path.write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return path

    def write_page(self, name, title, body, summary="A test page"):
        path = self.memory / "pages" / (name + ".md")
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            "---\nsummary: %s\nupdated: 2026-12-01\nauthors: [codex]\n---\n\n# %s\n\n%s\n"
            % (summary, title, body),
            encoding="utf-8",
        )

    def test_index_block_marks_always_read(self):
        (self.memory / "index.md").write_text(
            "# Index\n\n## Always read\n\n- [[style]] — How to reply\n\n## Topics\n\n- [[travel]] — Routes\n",
            encoding="utf-8",
        )
        text = hook._index_block(self.memory, 9000, "memboard")
        self.assertIn("## Always read (open these before any task)", text)
        self.assertIn("## Topics\n", text)

    def test_without_handoff_stays_quiet_unless_compacted(self):
        self.assertEqual(self.run_start(), "")
        self.assertEqual(self.run_start("resume"), "")
        text = self.run_start("compact")
        self.assertIn("conversation just compacted and work 'shop' has no handoff yet", text)
        self.assertIn("memboard handoff --work shop --author claude-code --file <path>", text)
        self.assertIn("Goal: what we are trying to achieve.", text)
        from_home = self.run_start("compact", folder=self.home)
        self.assertNotIn("handoff", from_home)
        self.assertIn("memboard note <page> --author claude-code", from_home)

    def test_with_handoff_surfaces_warning_and_instructions(self):
        self.leave()
        text = self.run_start()
        self.assertTrue(text.startswith("Memboard — resuming ongoing work."))
        self.assertIn("Where 'shop' left off — by codex on 2026-12-09 10:00 (yesterday)", text)
        self.assertIn("verify before relying on it", text)
        self.assertIn("Next: wire payment webhook.", text)
        self.assertIn("memboard handoff --work shop --author claude-code --file <path>", text)
        self.assertIn("memboard handoff --close --work shop --author claude-code", text)
        compacted = self.run_start("compact")
        self.assertIn("conversation just compacted", compacted)
        self.assertIn("Next: wire payment webhook.", compacted)

    def test_command_with_spaces_is_quoted_and_missing_agent_prompts_slug(self):
        self.leave()
        text = self.run_start(command="/opt/My Tools/memboard/bin/memboard", agent=None)
        self.assertIn(
            '"/opt/My Tools/memboard/bin/memboard" handoff --work shop --author <your-agent-slug>',
            text,
        )

    def test_stale_handoff_shows_notice_unless_days_zero(self):
        self.leave(day=1)
        handoff.leave(self.memory, "codex", TEXT, work="shop", now=datetime(2026, 10, 1, 10, 0, 0))
        self.assertIn("Next: wire payment webhook.", self.run_start())
        stale = hook.on_start(
            self.memory,
            {"cwd": str(self.repo), "source": "startup"},
            "memboard",
            "claude-code",
            self.env,
            datetime(2027, 2, 1, 9, 0, 0),
        )
        self.assertIn("stale handoff for 'shop' (62 days old, by codex)", stale)
        self.assertIn("memboard resume --work shop", stale)
        self.assertIn("handoff --close --work shop", stale)
        self.assertNotIn("Next: wire payment webhook.", stale)

        ok, msg = config.set_value(self.memory, "handoff.days", "0")
        self.assertTrue(ok, msg)
        full = hook.on_start(
            self.memory,
            {"cwd": str(self.repo), "source": "startup"},
            "memboard",
            "claude-code",
            self.env,
            datetime(2027, 2, 1, 9, 0, 0),
        )
        self.assertIn("Next: wire payment webhook.", full)

    def test_closed_work_is_hidden_and_long_handoff_truncates(self):
        self.leave(text="Next: " + "x" * 5900)
        text = self.run_start()
        self.assertLess(len(text), 8000)
        self.assertIn("… (more: memboard resume --work shop)", text)
        self.assertTrue(handoff.close(self.memory, "ana", "shop", now=datetime(2026, 12, 9, 12, 0, 0)).ok)
        self.assertEqual(self.run_start(), "")

    def test_invalid_payload_cwd_falls_back_to_current_dir(self):
        self.leave()
        with mock.patch("memboard.handoff.current_dir", return_value=self.repo):
            self.assertIn("Next: wire payment webhook.", hook.on_start(self.memory, {"cwd": "not/a/path"}, now=NOW))
            self.assertIn("Next: wire payment webhook.", hook.on_start(self.memory, None, now=NOW))

    def test_context_follows_handoff_and_respects_budget(self):
        self.write_page("shop", "Shop", "Accepts card payments.")
        only_ctx = self.run_start()
        self.assertTrue(only_ctx.startswith("Memboard — what your memory knows about the current working folder"))
        self.assertIn("### Shop ([[shop]]) · updated 2026-12-01\nAccepts card payments.", only_ctx)
        self.assertNotIn("Where 'shop' left off", only_ctx)

        self.leave()
        combined = self.run_start()
        self.assertTrue(combined.startswith("Memboard — resuming ongoing work."))
        self.assertLess(combined.index("Next: wire payment webhook."), combined.index("### Shop ([[shop]])"))
        self.assertNotIn("memboard note", combined)

        compacted = self.run_start("compact")
        self.assertLess(compacted.index("conversation just compacted."), compacted.index("memboard note <page>"))
        self.assertLess(compacted.index("memboard note <page>"), compacted.index("### Shop ([[shop]])"))
        self.assertIn("memboard propose --from claude-code --file <path>", compacted)

    def test_total_budget_and_context_max_chars_setting(self):
        self.write_page("shop", "Shop", "\n\n".join("Paragraph %d: " % n + "y" * 300 for n in range(40)))
        self.leave(text="Next: " + "x" * 5900)
        text = self.run_start("compact")
        self.assertLessEqual(len(text), hook.TOTAL_LIMIT)
        self.assertIn("[[shop]]", text)

        ok, msg = config.set_value(self.memory, "context.max_chars", "600")
        self.assertTrue(ok, msg)
        handoff.close(self.memory, "ana", "shop", now=datetime(2026, 12, 9, 12, 0, 0))
        without_handoff = self.run_start()
        self.assertTrue(0 < len(without_handoff) <= 600)
        ok, msg = config.set_value(self.memory, "context.max_chars", "0")
        self.assertTrue(ok, msg)
        self.assertEqual(self.run_start(), "")

    def test_context_failure_does_not_drop_handoff(self):
        self.write_page("shop", "Shop", "Accepts card payments.")
        self.leave()
        with mock.patch("memboard.context.build", side_effect=RuntimeError("boom")):
            text = self.run_start()
        self.assertIn("Next: wire payment webhook.", text)
        self.assertNotIn("[[shop]]", text)

    def test_command_line_generation_and_injection_guards(self):
        self.assertEqual(
            hook.command_line("memboard", windows=False),
            "command -v memboard >/dev/null 2>&1 && memboard resume --hook --agent claude-code; true",
        )
        # Claude Code runs hooks through Git Bash on Windows: the same `sh` line, with `/` in paths.
        self.assertEqual(hook.command_line("memboard", windows=True), hook.command_line("memboard", windows=False))
        self.assertEqual(
            hook.command_line("~/Developer/memboard/bin/memboard", windows=False),
            'test -x "$HOME/Developer/memboard/bin/memboard" && "$HOME/Developer/memboard/bin/memboard" '
            "resume --hook --agent claude-code; true",
        )
        self.assertEqual(
            hook.command_line('"/opt/My Tools/mb/bin/memboard"', "/opt/My Tools/memory", windows=False),
            'test -x "/opt/My Tools/mb/bin/memboard" && "/opt/My Tools/mb/bin/memboard" '
            'resume --hook --agent claude-code --memory "/opt/My Tools/memory"; true',
        )
        self.assertEqual(
            hook.command_line("~/mb/bin/memboard", windows=True, home=Path("/c/ana")),
            'test -f "/c/ana/mb/bin/memboard" && "/c/ana/mb/bin/memboard" resume --hook --agent claude-code; true',
        )
        self.assertEqual(
            hook.command_line(r"C:\Users\ana\AppData\Local\memboard\bin\memboard.cmd", r"C:\Users\ana\Memboard",
                              windows=True),
            'test -f "C:/Users/ana/AppData/Local/memboard/bin/memboard.cmd" && '
            '"C:/Users/ana/AppData/Local/memboard/bin/memboard.cmd" resume --hook --agent claude-code '
            '--memory "C:/Users/ana/Memboard"; true',
        )
        with self.assertRaises(hook.HookError):
            hook.command_line(r"C:\Users\$x\memboard.cmd", windows=True)
        with self.assertRaises(hook.HookError):
            hook.command_line("/path/back\\slash/memboard", windows=False)
        for bad in ("", "   ", '/path/with"quote/memboard', "/path/$(sub)/memboard", "/path/`sub`/memboard"):
            with self.assertRaises(hook.HookError):
                hook.command_line(bad, windows=False)
        with self.assertRaises(hook.HookError):
            hook.command_line("memboard", "/mem$ory", windows=False)

    def test_without_claude_dir_install_fails_safely(self):
        self.assertEqual(hook.status(self.home, self.env)["has_agent"], False)
        ok, msg = hook.install("memboard resume --hook", self.home, self.env)
        self.assertFalse(ok)
        self.assertIn("Claude Code config directory not found", msg)
        self.assertFalse((self.home / ".claude").exists())
        self.assertTrue(hook.uninstall(self.home, self.env)[0])

    def test_install_preserves_other_hooks_and_uninstall_restores(self):
        path = self.claude_settings()
        before = path.read_bytes()
        line = hook.command_line("memboard", windows=False)
        self.assertFalse(hook.status(self.home, self.env)["installed"])

        ok, msg = hook.install(line, self.home, self.env)
        self.assertTrue(ok, msg)
        self.assertIn("Installed Memboard hook in ~/.claude/settings.json", msg)
        self.assertEqual((self.home / ".claude" / "settings.json.memboard-before").read_bytes(), before)
        current = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual({k: v for k, v in current.items() if k != "hooks"}, {k: v for k, v in SETTINGS.items() if k != "hooks"})
        self.assertEqual(current["hooks"]["PreToolUse"], SETTINGS["hooks"]["PreToolUse"])
        self.assertEqual(current["hooks"]["SessionStart"][0], SETTINGS["hooks"]["SessionStart"][0])
        self.assertEqual(
            current["hooks"]["SessionStart"][1],
            {"hooks": [{"type": "command", "command": line, "timeout": hook.TIMEOUT}]},
        )
        self.assertNotIn("matcher", current["hooks"]["SessionStart"][1])
        st = hook.status(self.home, self.env)
        self.assertEqual((st["installed"], st["command"], st["file"]), (True, line, "~/.claude/settings.json"))

        written = path.read_bytes()
        ok, msg = hook.install(line, self.home, self.env)
        self.assertTrue(ok)
        self.assertIn("Already installed", msg)
        self.assertEqual(path.read_bytes(), written)

        other = hook.command_line("~/mb/bin/memboard", windows=False)
        ok, msg = hook.install(other, self.home, self.env)
        self.assertTrue(ok)
        self.assertIn("Updated existing", msg)
        groups = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        self.assertEqual(sum(hook.MARKER in h["command"] for g in groups for h in g["hooks"]), 1)
        self.assertEqual(hook.status(self.home, self.env)["command"], other)

        ok, msg = hook.uninstall(self.home, self.env)
        self.assertTrue(ok, msg)
        self.assertIn("Removed", msg)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), SETTINGS)
        self.assertIn("was not installed", hook.uninstall(self.home, self.env)[1])

    def test_removes_own_hook_shared_inside_third_party_group(self):
        mixed = json.loads(json.dumps(SETTINGS))
        mixed["hooks"]["SessionStart"][0]["hooks"].append({"type": "command", "command": "memboard resume --hook"})
        path = self.claude_settings(mixed)
        self.assertTrue(hook.status(self.home, self.env)["installed"])
        self.assertTrue(hook.uninstall(self.home, self.env)[0])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), SETTINGS)

    def test_creates_settings_when_absent_and_cleans_empty_hooks(self):
        path = self.claude_settings(None)
        line = hook.command_line("memboard", windows=False)
        ok, msg = hook.install(line, self.home, self.env)
        self.assertTrue(ok, msg)
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": line, "timeout": 10}]}]}},
        )
        self.assertTrue(hook.uninstall(self.home, self.env)[0])
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {})

    def test_corrupt_settings_never_modified(self):
        for broken in ("{not json", "[1, 2]", json.dumps({"hooks": []}), json.dumps({"hooks": {"SessionStart": {}}})):
            path = self.claude_settings(None)
            path.write_text(broken, encoding="utf-8")
            ok, msg = hook.install("memboard resume --hook", self.home, self.env)
            self.assertFalse(ok, broken)
            self.assertIn("untouched", msg)
            self.assertEqual(path.read_text(encoding="utf-8"), broken)
            self.assertFalse(hook.status(self.home, self.env)["installed"])
            self.assertFalse(hook.uninstall(self.home, self.env)[0])
            self.assertEqual(path.read_text(encoding="utf-8"), broken)

    def test_respects_claude_config_dir_env(self):
        custom = self.root / "claude-custom"
        custom.mkdir()
        env = {"CLAUDE_CONFIG_DIR": str(custom)}
        self.assertTrue(hook.install("memboard resume --hook", self.home, env)[0])
        self.assertTrue((custom / "settings.json").is_file())
        self.assertFalse((self.home / ".claude").exists())

    def test_installed_command_uses_full_path_in_hook(self):
        self.claude_settings()
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        # Windows finds commands by the extensions in PATHEXT, so there the launcher is `memboard.cmd`.
        name = "memboard.cmd" if os.name == "nt" else "memboard"
        (bin_dir / name).write_bytes(b"#!/bin/sh\n")
        os.chmod(str(bin_dir / name), 0o755)
        with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}):
            os.environ.pop("MEMBOARD_COMMAND", None)
            os.environ.pop("MEMBOARD_COMANDO", None)
            code, out = run_cli("hook", "--home", str(self.home))
        self.assertEqual(code, 0, out)
        if os.name == "nt":
            full = '"%s/.local/bin/memboard.cmd"' % self.home.as_posix()
            self.assertIn(("test -f %s && %s resume --hook" % (full, full)).lower(), out.lower())
        else:
            self.assertIn('test -x "$HOME/.local/bin/memboard" && "$HOME/.local/bin/memboard" resume --hook', out)
        self.assertNotIn("command -v", out)

    def test_hook_cli_shows_installs_and_removes(self):
        path = self.claude_settings()
        before = path.read_bytes()
        home_arg = ("--home", str(self.home))
        with mock.patch.dict(os.environ, {"PATH": str(self.root / "no-bin")}):
            os.environ.pop("MEMBOARD_COMMAND", None)
            os.environ.pop("MEMBOARD_COMANDO", None)
            code, out = run_cli("hook", *home_arg)
        self.assertEqual(code, 1)
        code, out = run_cli("hook", "--command", "memboard", *home_arg)
        self.assertEqual(code, 0, out)
        self.assertIn("&& memboard resume --hook --agent claude-code; true", out)
        self.assertEqual(path.read_bytes(), before)

        code, out = run_cli("hook", "--apply", "--command", "memboard", *home_arg, interactive=False)
        self.assertEqual(code, 0, out)
        self.assertIn("Installed", out)
        self.assertIn("next Claude Code session", out)
        code, out = run_cli("hook", "--command", "memboard", *home_arg)
        self.assertIn("already has this hook", out)
        code, out = run_cli("hook", "--command", "~/other/memboard", *home_arg)
        self.assertIn("Proposed:", out)
        self.assertIn("other/memboard", out)
        code, out = run_cli("hook", "--remove", *home_arg)
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), SETTINGS)

        code, out = run_cli("hook", "--command", "memboard", "--memory", str(self.memory), *home_arg)
        # The hook line is `sh` code on every system, so a Windows path is written with `/`.
        self.assertIn('--memory "%s"' % self.memory.as_posix(), out)

        empty_home = self.root / "no-claude"
        empty_home.mkdir()
        code, out = run_cli("hook", "--command", "memboard", "--home", str(empty_home))
        self.assertEqual(code, 1)
        self.assertIn("Claude Code was not found", out)

    def test_resume_in_hook_prints_handoff_and_never_fails(self):
        self.leave(day=9)
        m = ("--memory", str(self.memory))
        payload = json.dumps({"cwd": str(self.repo), "source": "startup", "session_id": "x"})
        code, out = run_cli("resume", "--hook", "--agent", "claude-code", *m, stdin_text=payload, interactive=False)
        self.assertEqual(code, 0)
        self.assertIn("resuming ongoing work", out)
        self.assertIn("Next: wire payment webhook.", out)
        self.assertIn("--author claude-code", out)

        other = self.home / "Developer" / "other"
        other.mkdir()
        for sent in (json.dumps({"cwd": str(other), "source": "startup"}), "{broken", "[1]", ""):
            with mock.patch("memboard.handoff.current_dir", return_value=other):
                self.assertEqual(
                    run_cli("resume", "--hook", *m, stdin_text=sent, interactive=False),
                    (0, ""),
                    sent,
                )
        self.assertEqual(run_cli("resume", "--hook", stdin_text=payload, interactive=False), (0, ""))
        self.assertEqual(
            run_cli("resume", "--hook", "--memory", str(self.root / "missing"), stdin_text=payload, interactive=False),
            (0, ""),
        )
        with mock.patch("memboard.hook.on_start", side_effect=RuntimeError("boom")):
            self.assertEqual(run_cli("resume", "--hook", *m, stdin_text=payload, interactive=False), (0, ""))


if __name__ == "__main__":
    unittest.main()

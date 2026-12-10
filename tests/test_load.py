"""Tests for measuring startup context payload across agents (`load.py`)."""
import json
import tempfile
import unittest
from pathlib import Path

from memboard import extensions, load
from memboard.extensions import CLAUDE, CODEX, GEMINI
from tests.test_extensions import SECRET, make_fake_home, write_text


class LoadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = make_fake_home(self.root)

    def get_parts(self, env=None):
        merged = dict(env or {}, PATH="")
        return load.parts(extensions.scan(self.home, merged), self.home, merged)

    def get_one(self, agent, key, env=None):
        return next((p for p in self.get_parts(env)[agent] if p["key"] == key), None)

    def test_builtin_prompts_are_listed_without_fabricated_sizes(self):
        for agent in (CLAUDE, CODEX, GEMINI):
            prompt = self.get_one(agent, "prompt")
            self.assertEqual((prompt["group"], prompt["bytes"], prompt["text"]), ("builtin", None, ""))
            self.assertTrue(prompt["commands"])
        self.assertNotIn(SECRET, json.dumps(self.get_parts(), ensure_ascii=False))

    def test_enabled_skills_with_sizes(self):
        skills = self.get_one(CLAUDE, "skills")
        self.assertEqual([s["name"] for s in skills["items"]], ["summarize", "1 skill(s) from advisor"])
        self.assertEqual(skills["bytes"], sum(s["bytes"] for s in skills["items"]))
        self.assertGreater(skills["bytes"], 0)
        self.assertIn("1 disabled", skills["points"][0])
        self.assertEqual([s["name"] for s in self.get_one(CODEX, "skills")["items"]], ["summarize"])
        self.assertEqual(len(self.get_one(GEMINI, "skills")["items"]), 2)

    def test_mcps_listed_without_weights_or_secret_values(self):
        mcps = self.get_one(CLAUDE, "mcps")
        self.assertIsNone(mcps["bytes"])
        self.assertEqual([c["name"] for c in mcps["items"]], ["local", "notes"])
        self.assertEqual([c["name"] for c in self.get_one(CODEX, "mcps")["items"]], ["reader"])

    def test_claude_style_auto_memory_subagents_and_hooks(self):
        self.assertIsNone(self.get_one(CLAUDE, "style"))
        self.assertIsNone(self.get_one(CLAUDE, "auto-memory")["bytes"])
        cfg = self.home / ".claude" / "settings.json"
        data = json.loads(cfg.read_text(encoding="utf-8"))
        data["outputStyle"] = "Brief"
        data["autoMemoryDirectory"] = "~/notes"
        data["hooks"]["SessionStart"] = [{"hooks": [{"type": "command", "command": "echo " + SECRET}]}]
        cfg.write_text(json.dumps(data), encoding="utf-8")
        write_text(self.home / ".claude" / "output-styles" / "brief.md", "---\nname: Brief\n---\n\nAnswer concisely.\n")
        write_text(
            self.home / "notes" / "MEMORY.md",
            "".join("- line %d\n" % n for n in range(300)) + "secret: sk-ant-" + "a" * 40 + "\n",
        )
        write_text(
            self.home / ".claude" / "agents" / "reviewer.md",
            "---\nname: reviewer\ndescription: Reviews a diff.\n---\n\nBody.\n",
        )

        style = self.get_one(CLAUDE, "style")
        self.assertEqual((style["where"], style["group"]), ("~/.claude/output-styles/brief.md", "builtin"))
        self.assertIn("Answer concisely.", style["text"])
        mem = self.get_one(CLAUDE, "auto-memory")
        self.assertEqual(mem["where"], "~/notes/MEMORY.md")
        self.assertIn("301 lines", mem["warning"])
        self.assertNotIn("sk-ant-" + "a" * 40, mem["text"])
        self.assertEqual([s["name"] for s in self.get_one(CLAUDE, "subagents")["items"]], ["reviewer"])
        hooks = self.get_one(CLAUDE, "session-start")
        self.assertEqual([x["name"] for x in hooks["items"]], ["User settings"])
        self.assertNotIn(SECRET, json.dumps(self.get_parts(), ensure_ascii=False))

    def test_plugin_session_start_hook_and_path_traversal_guard(self):
        plugin = self.home / ".claude" / "plugins" / "cache" / "advisor"
        write_text(plugin / ".claude-plugin" / "plugin.json", json.dumps({"name": "advisor", "hooks": "./tools/hooks.json"}))
        write_text(plugin / "tools" / "hooks.json", json.dumps({"hooks": {"SessionStart": [{"command": SECRET}]}}))
        self.assertEqual([x["name"] for x in self.get_one(CLAUDE, "session-start")["items"]], ["Plugin advisor"])
        write_text(plugin / ".claude-plugin" / "plugin.json", json.dumps({"name": "advisor", "hooks": "../../../../settings.json"}))
        self.assertIsNone(self.get_one(CLAUDE, "session-start"))

    def test_codex_custom_prompt_and_extra_instructions(self):
        cfg = self.home / ".codex" / "config.toml"
        cfg.write_text(
            'model_instructions_file = "my-prompt.md"\ndeveloper_instructions = "Answer concisely."\n\n'
            + cfg.read_text(encoding="utf-8") + "\n[features]\nmemories = true\n",
            encoding="utf-8",
        )
        write_text(self.home / ".codex" / "my-prompt.md", "# My prompt\n\nYou are an agent.\n")
        prompt = self.get_one(CODEX, "prompt")
        self.assertEqual((prompt["where"], prompt["note"]), ("~/.codex/my-prompt.md", "Replaces built-in prompt"))
        self.assertIn("You are an agent.", prompt["text"])
        self.assertEqual(self.get_one(CODEX, "extra")["text"], "Answer concisely.")
        self.assertIsNone(self.get_one(CODEX, "auto-memory")["bytes"])

    def write_session(self, day, fname, first_record, rest=""):
        write_text(self.home / ".codex" / "sessions" / day / fname, first_record + "\n" + rest)

    def test_codex_shows_latest_session_prompt_only_when_opted_in(self):
        meta = {
            "type": "session_meta",
            "payload": {
                "cli_version": "0.172.0",
                "cwd": "/private/project/path",
                "session_id": "abc",
                "base_instructions": {
                    "text": "You are Codex.\nkey: sk-ant-" + "b" * 40 + "\n",
                    "provenance": {"type": "model", "model": "model-x"},
                },
            },
        }
        chat = json.dumps({"type": "response_item", "payload": {"role": "user", "content": SECRET}}) + "\n"
        older = dict(meta, payload=dict(meta["payload"], base_instructions={"text": "Older prompt."}))
        self.write_session("2026/10/02", "rollout-2026-10-02T09-00-00-aaa.jsonl", json.dumps(older))
        self.write_session("2026/11/30", "rollout-2026-11-30T10-00-00-bbb.jsonl", json.dumps(meta), chat)

        def codex_res(enabled):
            env = {"PATH": ""}
            all_p = load.parts(extensions.scan(self.home, env), self.home, env, codex_session=enabled)
            return next(p for p in all_p[CODEX] if p["key"] == "prompt"), json.dumps(all_p, ensure_ascii=False)

        off, dump = codex_res(False)
        self.assertEqual((off["bytes"], off["text"], off["go_to"]), (None, "", "settings"))
        self.assertNotIn("You are Codex.", dump)

        on, dump = codex_res(True)
        self.assertIn("You are Codex.", on["text"])
        self.assertEqual(on["bytes"], len(meta["payload"]["base_instructions"]["text"].encode("utf-8")))
        self.assertIn("2026-11-30 · model-x · Codex 0.172.0", on["description"])
        self.assertNotIn("sk-ant-" + "b" * 40, dump)
        for leak in (SECRET, "/private/project/path", "abc\"", "Older prompt."):
            self.assertNotIn(leak, dump)

    def test_codex_missing_session_meta_never_reads_messages(self):
        self.write_session(
            "2026/11/30", "rollout-2026-11-30T10-00-00-bbb.jsonl",
            json.dumps({"type": "response_item", "payload": {"role": "user", "content": SECRET}}),
            json.dumps({"type": "session_meta", "payload": {"base_instructions": {"text": "Must stay unread."}}}) + "\n",
        )
        env = {"PATH": ""}
        all_p = load.parts(extensions.scan(self.home, env), self.home, env, codex_session=True)
        prompt = next(p for p in all_p[CODEX] if p["key"] == "prompt")
        self.assertEqual((prompt["bytes"], prompt["text"]), (None, ""))
        self.assertIn("no matching session header", prompt["points"][-1])
        self.assertNotIn("Must stay unread.", json.dumps(all_p, ensure_ascii=False))
        self.assertNotIn(SECRET, json.dumps(all_p, ensure_ascii=False))

    def test_gemini_saved_and_override_prompts_and_extensions(self):
        # Bytes, not text mode: on Windows text mode would write `\r\n`, and the size on disk is what is reported.
        write_text(self.home / ".gemini" / "system.md", "").write_bytes(b"You are Gemini.\n")
        saved = self.get_one(GEMINI, "prompt")
        self.assertEqual((saved["note"], saved["bytes"]), ("Inactive", None))
        active = self.get_one(GEMINI, "prompt", {"GEMINI_SYSTEM_MD": "~/.gemini/system.md"})
        self.assertEqual((active["note"], active["bytes"]), ("Replaces built-in prompt", len("You are Gemini.\n")))
        write_text(
            self.home / ".gemini" / "extensions" / "maps" / "gemini-extension.json",
            json.dumps({"name": "maps", "contextFileName": "MAPS.md"}),
        )
        write_text(self.home / ".gemini" / "extensions" / "maps" / "MAPS.md", "Use maps.\n")
        self.assertEqual(self.get_one(GEMINI, "extensions")["items"][0]["name"], "maps")

    def test_empty_home_returns_empty(self):
        empty = self.root / "empty"
        empty.mkdir()
        env = {"PATH": ""}
        self.assertEqual(load.parts(extensions.scan(empty, env), empty, env), {})


if __name__ == "__main__":
    unittest.main()

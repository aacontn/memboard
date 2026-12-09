"""Unit tests for scanning coding agent instruction files (`instructions.py`)."""
import os
import tempfile
import unittest
from pathlib import Path

from memboard import improvements
from memboard.instructions import discover_projects, read_file, scan


def write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class InstructionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name).resolve() / "home"
        self.global_file = write_file(
            self.home / ".agents" / "AGENTS.md",
            "# Rules\n\n## Style\n\nRespond concisely.\n\n## Git\n\n"
            "Never force-push or push commits to any remote repository owned by this user or any client unless explicitly asked to do so in chat.\n",
        )
        write_file(self.home / ".claude" / "CLAUDE.md", "@~/.agents/AGENTS.md\n")
        for folder, filename in ((".codex", "AGENTS.md"), (".gemini", "GEMINI.md")):
            (self.home / folder).mkdir(parents=True)
            try:
                os.symlink(str(self.global_file), str(self.home / folder / filename))
            except OSError:
                self.skipTest("symlinks require elevated privileges on this OS")
        self.workspace = self.home / "workspace"
        self.workspace.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def make_project(self, name: str, **files: str) -> Path:
        folder = self.workspace / name
        folder.mkdir()
        for fname, text in files.items():
            write_file(folder / fname.replace("_", "."), text)
        return folder

    def test_all_three_agents_resolve_to_shared_global_file(self):
        res = scan(home=self.home, folders=[self.workspace], env={"PATH": ""})
        installed = {a.id: a for a in res.agents if a.installed}
        self.assertEqual(set(installed), {"claude-code", "codex", "gemini-cli"})
        real_global = str(self.global_file)
        for agent in installed.values():
            self.assertEqual(agent.personal.files[-1].real, real_global)
        claude_files = installed["claude-code"].personal.files
        self.assertTrue(claude_files[0].pointer_only)
        self.assertEqual(installed["codex"].personal.files[0].symlink_to, real_global)

    def test_sections_and_code_blocks(self):
        path = write_file(
            self.home / "x.md",
            "# One\n\n## Two\n\ntext\n\n```\n## not a heading\n@./ignored.md\n```\n\nUse `@./also-ignored.md` like this.\n",
        )
        info = read_file(path, self.home)
        self.assertEqual([s.title for s in info.sections], ["One", "Two"])
        self.assertEqual(info.imports, [])
        self.assertEqual(info.broken_imports, [])

    def test_broken_import_ignores_emails_and_scoped_packages(self):
        path = write_file(self.home / "y.md", "Email ana@example.test or install @types/node.\n\n@./missing.md\n")
        info = read_file(path, self.home)
        self.assertEqual(info.broken_imports, ["./missing.md"])

    def test_project_instruction_resolution_per_agent(self):
        self.make_project("only-agents", AGENTS_md="# A\n\nProject rules.\n")
        self.make_project("with-bridge", AGENTS_md="# B\n\nRules.\n", CLAUDE_md="@AGENTS.md\n")
        self.make_project("both", AGENTS_md="# C\n\nRead CLAUDE.md.\n", CLAUDE_md="# C\n\nReal rules.\n")
        res = scan(home=self.home, folders=[self.workspace], env={"PATH": ""})
        by_name = {p.name: p for p in res.projects}
        names = lambda p, a: [Path(x.path).name for x in by_name[p].loads[a].files]
        self.assertEqual(names("only-agents", "claude-code"), ["AGENTS.md"])
        self.assertEqual(names("with-bridge", "claude-code"), ["CLAUDE.md", "AGENTS.md"])
        self.assertEqual(names("both", "claude-code"), ["CLAUDE.md"])
        self.assertEqual(names("both", "codex"), ["AGENTS.md"])
        self.assertEqual(names("both", "gemini-cli"), [])

    def test_respects_user_agent_settings_overrides(self):
        self.make_project("p", AGENTS_md="# P\n\n" + "x" * 3000 + "\n")
        write_file(self.home / ".gemini" / "settings.json", '{"key": "ignored", "context": {"fileName": ["GEMINI.md", "AGENTS.md"]}}')
        write_file(
            self.home / ".codex" / "config.toml",
            'model = "x"\nproject_doc_max_bytes = 2048 # comment\n\n[other]\nproject_doc_max_bytes = 9\n',
        )
        res = scan(home=self.home, folders=[self.workspace], env={"PATH": ""})
        codex = next(a for a in res.agents if a.id == "codex")
        self.assertEqual(codex.max_bytes, 2048)
        proj = next(p for p in res.projects if p.name == "p")
        self.assertEqual([Path(f.path).name for f in proj.loads["gemini-cli"].files], ["AGENTS.md"])

    def test_discover_projects_treats_git_or_md_root_as_project(self):
        direct = self.home / "single-proj"
        write_file(direct / "README.md", "# Hi\n")
        self.assertEqual(discover_projects([direct]), [direct])

    def test_codex_byte_limit_duplicates_long_and_missing(self):
        repeated = (
            "Never force-push or push commits to any remote repository owned by this user "
            "or any client unless explicitly asked to do so in chat.\n"
        )
        self.make_project("heavy", AGENTS_md="# H\n\n" + repeated + "\n" + ("padding " * 20 + "\n") * 300)
        self.make_project("empty")
        res = scan(home=self.home, folders=[self.workspace], env={"PATH": ""})
        imps = {m.key: m for m in improvements.propose(res)}
        self.assertIn("heavy", imps["truncated"].where[0])
        self.assertEqual(imps["duplicates"].where, ["heavy: 1 paragraph"])
        self.assertIn("heavy: 304 lines", imps["long"].where[0])
        self.assertEqual(imps["no-instructions"].where, ["empty"])

    def test_personal_file_also_checked_against_byte_limit(self):
        write_file(self.home / ".codex" / "config.toml", "project_doc_max_bytes = 100\n")
        res = scan(home=self.home, folders=[self.workspace], env={"PATH": ""})
        imps = {m.key: m for m in improvements.propose(res)}
        self.assertIn("personal instruction file:", imps["truncated"].where[0])
        self.assertNotIn("memboard shorten", imps["truncated"].suggestion)

    def test_scan_never_writes_files(self):
        self.make_project("p", AGENTS_md="# P\n")
        before = sorted((str(p), p.stat().st_mtime_ns) for p in self.home.rglob("*"))
        scan(home=self.home, folders=[self.workspace], env={"PATH": ""})
        self.assertEqual(before, sorted((str(p), p.stat().st_mtime_ns) for p in self.home.rglob("*")))


if __name__ == "__main__":
    unittest.main()

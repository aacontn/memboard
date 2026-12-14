"""Tests for exporting a memory into native agent formats (`export.py`)."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from memboard import export

NOW = datetime(2026, 12, 6, 10, 30, 0)
SECRET_VAL = "Q7" + "xYz4" * 6

INDEX = """# Index

One line per page.

## Projects

- [[garden]] — Community garden · External drive · Projects/garden
- [[garden-old]] — Previous garden plan

## Always read

- [[how-to-work]] — Tone and rules
- [[tools]] — Tooling stack
"""

PAGES = {
    "how-to-work": """---
summary: Tone and rules
updated: 2026-11-01
authors: [codex]
---

# How to work

Respond concisely in English. See [[tools]].

## Before

- Until 2025-12-01: responded in Spanish.
""",
    "tools": """---
summary: Tooling stack
updated: 2026-11-01
authors: [claude-code]
---

# Tools

Use a plain text editor. Test credential: API_KEY=%s
""" % SECRET_VAL,
    "garden": """---
summary: Community garden
updated: 2026-11-02
authors: [codex]
locations:
  - External drive · Projects/garden
---

# Garden

Water on Tuesdays. Old notes live in [[garden-old]]. See [[missing]].

```
[[how-to-work]] inside code
```
""",
    "garden-old": """---
summary: Previous garden plan
updated: 2026-10-01
authors: [codex]
superseded-by: garden
---

# Old Garden

Water daily.
""",
    "loose": """---
summary: An unindexed note%s
updated: 2026-11-03
authors: [codex]
---

# Loose note

Unindexed. See [[garden]].
""" % (" with extra words" * 25),
}


def fake_specs(max_bytes=None):
    cfg = {"format": "instructions", "file": "GUIDE.md"}
    if max_bytes is not None:
        cfg["max_bytes"] = max_bytes
    return [
        {"id": "agent-a", "name": "Agent A", "signals": ["~/.agent-a"], "export": cfg},
        {"id": "agent-b", "name": "Agent B", "signals": ["${AGENT_B_HOME:~/.agent-b}"]},
    ]


def snapshot_dir(folder: Path) -> dict:
    return {
        p.relative_to(folder).as_posix(): (p.read_bytes() if p.is_file() else None)
        for p in folder.rglob("*")
    }


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.memory = self.base / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        (self.memory / "index.md").write_text(INDEX, encoding="utf-8")
        for name, txt in PAGES.items():
            (self.memory / "pages" / (name + ".md")).write_bytes(txt.encode("utf-8"))
        self.output = self.base / "output"

    def tearDown(self):
        self.tmp.cleanup()

    def run_export(self, output=None, **kwargs):
        kwargs.setdefault("specs", fake_specs())
        return export.export_memory(
            self.memory, output or self.output, home=self.home, env={}, now=NOW, **kwargs
        )

    def read_out(self, rel: str, output=None) -> str:
        return ((output or self.output) / rel).read_bytes().decode("utf-8")

    def marker_lines(self, output=None):
        return self.read_out(export.MARKER, output).splitlines()

    def test_instructions_format(self):
        res = self.run_export(fmt="instructions")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.files[0], "AGENTS.md")
        self.assertEqual(sorted(res.files[1:]), sorted("pages/%s.md" % n for n in PAGES))
        self.assertIn("AGENTS.md (", res.message)
        self.assertIn("5 pages in pages/", res.message)
        self.assertIn(str(self.output), res.message)

        text = self.read_out("AGENTS.md")
        self.assertTrue(text.startswith("# Memory\n\nExported snapshot generated on 2026-12-06."))
        self.assertIn("`pages/`", text)
        self.assertIn(
            "## Always read\n\n### How to work\n\nRespond concisely in English. See [[tools]].\n\n"
            "#### Before\n\n- Until 2025-12-01: responded in Spanish.",
            text,
        )
        self.assertIn("### Tools", text)
        self.assertIn(
            "### Projects\n\n- **Garden** (`pages/garden.md`) — Community garden · External drive · Projects/garden",
            text,
        )
        self.assertIn("### Other pages\n\n- **Loose note** (`pages/loose.md`)", text)
        self.assertNotIn("Old Garden", text)
        self.assertNotIn("(`pages/how-to-work.md`)", text)
        self.assertLess(text.index("### How to work"), text.index("### Projects"))

        self.assertEqual(self.read_out("pages/garden.md"), PAGES["garden"])
        self.assertEqual(self.read_out("pages/garden-old.md"), PAGES["garden-old"])
        m = self.marker_lines()
        self.assertIn("instructions", m[0])
        self.assertIn("2026-12-06", m[0])
        self.assertEqual(m[1:], res.files)
        self.assertEqual(res.bytes, sum((self.output / r).stat().st_size for r in res.files))

    def test_agent_flag_uses_agent_filename(self):
        res = self.run_export(agent="agent-a")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.files[0], "GUIDE.md")
        self.assertFalse((self.output / "AGENTS.md").exists())

    def test_size_limit_trims_index_and_warns(self):
        full = self.run_export(output=self.base / "measure", fmt="instructions")
        self.assertTrue(full.ok, full.message)
        full_size = (self.base / "measure" / "AGENTS.md").stat().st_size
        limit = full_size - 1

        res = self.run_export(agent="agent-a", specs=fake_specs(limit))
        self.assertTrue(res.ok, res.message)
        self.assertLessEqual((self.output / "GUIDE.md").stat().st_size, limit)
        txt = self.read_out("GUIDE.md")
        self.assertIn("**Garden**", txt)
        self.assertNotIn("Loose note", txt)
        self.assertIn("### How to work", txt)
        self.assertIn("1 page were omitted", txt)
        self.assertTrue(any("1 page omitted" in w for w in res.warnings), res.warnings)
        self.assertTrue((self.output / "pages" / "loose.md").is_file())

    def test_refuses_if_always_read_exceeds_limit(self):
        res = self.run_export(agent="agent-a", specs=fake_specs(200))
        self.assertFalse(res.ok)
        self.assertIn("exceeding", res.message)
        self.assertIn("Agent A", res.message)
        self.assertFalse(self.output.exists())

    def test_single_file_format(self):
        res = self.run_export(fmt="single-file")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.files, ["memory.md"])
        self.assertIn("memory.md (", res.message)
        txt = self.read_out("memory.md")
        self.assertTrue(txt.startswith("# Memory\n\nExported snapshot generated on 2026-12-06."))
        self.assertIn("## How to work\n\nTone and rules\n\nRespond concisely in English. See Tools.\n\n### Before", txt)
        self.assertIn(
            "## Garden\n\nCommunity garden\n\nWater on Tuesdays. Old notes live in Old Garden. "
            "See missing.\n\n```\n[[how-to-work]] inside code\n```",
            txt,
        )
        self.assertIn(
            "## Old Garden\n\nPrevious garden plan\n\nThis page has been superseded by Garden.\n\nWater daily.",
            txt,
        )
        self.assertIn("## Loose note", txt)
        positions = [txt.index(t) for t in ("## How to work", "## Tools", "## Garden\n", "## Old Garden", "## Loose note")]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(self.marker_lines()[1:], ["memory.md"])

    def test_claude_memory_format(self):
        res = self.run_export(fmt="claude-memory")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.files[0], "MEMORY.md")
        self.assertEqual(sorted(res.files[1:]), sorted(n + ".md" for n in PAGES))

        idx = self.read_out("MEMORY.md")
        self.assertFalse(idx.startswith("---"))
        self.assertIn(
            "## Always read\n\n- [How to work](how-to-work.md) — Tone and rules\n- [Tools](tools.md) — Tooling stack\n",
            idx,
        )
        self.assertIn(
            "## Projects\n\n- [Garden](garden.md) — Community garden\n"
            "- [Old Garden](garden-old.md) — Previous garden plan\n",
            idx,
        )
        self.assertIn("## Other pages\n\n- [Loose note](loose.md) — An unindexed note", idx)
        self.assertLess(idx.index("Always read\n"), idx.index("Projects\n"))

        self.assertEqual(
            self.read_out("garden.md"),
            "---\nname: garden\ndescription: Community garden\nmetadata:\n  type: reference\n---\n\n"
            "# Garden\n\nWater on Tuesdays. Old notes live in [[garden-old]]. See [[missing]].\n\n"
            "```\n[[how-to-work]] inside code\n```\n",
        )
        self.assertEqual(
            self.read_out("garden-old.md"),
            "---\nname: garden-old\ndescription: Previous garden plan\nmetadata:\n  type: reference\n---\n\n"
            "This page has been superseded by Garden.\n\n# Old Garden\n\nWater daily.\n",
        )

    def test_refuses_non_empty_unrelated_folder(self):
        self.output.mkdir()
        (self.output / "unrelated.txt").write_text("other content", encoding="utf-8")
        before = snapshot_dir(self.output)
        res = self.run_export(fmt="single-file")
        self.assertFalse(res.ok)
        self.assertIn("not empty", res.message)
        self.assertEqual(snapshot_dir(self.output), before)

    def test_replaces_previous_export_without_touching_unrelated_files(self):
        self.assertTrue(self.run_export(fmt="instructions").ok)
        unrelated = self.output / "unrelated.txt"
        unrelated.write_text("other content", encoding="utf-8")

        res = self.run_export(fmt="single-file")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "other content")
        self.assertFalse((self.output / "AGENTS.md").exists())
        self.assertFalse((self.output / "pages").exists())
        self.assertTrue((self.output / "memory.md").is_file())
        self.assertIn("single-file", self.marker_lines()[0])
        self.assertEqual(self.marker_lines()[1:], ["memory.md"])

        (self.output / "MEMORY.md").write_text("mine", encoding="utf-8")
        before = snapshot_dir(self.output)
        other = self.run_export(fmt="claude-memory")
        self.assertFalse(other.ok)
        self.assertIn("MEMORY.md", other.message)
        self.assertEqual(snapshot_dir(self.output), before)

    def test_refuses_exporting_inside_memory(self):
        before = snapshot_dir(self.memory)
        for dest in (self.memory, self.memory / "copy", self.memory / "pages"):
            res = self.run_export(output=dest, fmt="single-file")
            self.assertFalse(res.ok, dest)
            self.assertIn("memory", res.message)
        self.assertEqual(snapshot_dir(self.memory), before)
        self.assertFalse(self.run_export(output=self.base, fmt="single-file").ok)

    def test_refuses_exporting_into_agent_config_dir(self):
        for dest in (self.home / ".agent-a", self.home / ".agent-a" / "copy", self.home / ".agent-b" / "x"):
            res = self.run_export(output=dest, fmt="instructions")
            self.assertFalse(res.ok, dest)
            self.assertIn("instead of installing", res.message)
            self.assertFalse(dest.exists())
        self.assertIn("Agent A", self.run_export(output=self.home / ".agent-a", fmt="single-file").message)
        self.assertTrue(self.run_export(output=self.home / "portable", fmt="single-file").ok)

    def test_redacts_secrets_in_all_formats(self):
        for fmt, main_file in (("instructions", "AGENTS.md"), ("single-file", "memory.md"), ("claude-memory", "tools.md")):
            out = self.base / ("out-" + fmt)
            res = self.run_export(output=out, fmt=fmt)
            self.assertTrue(res.ok, res.message)
            self.assertIn("API_KEY=[secret redacted]", self.read_out(main_file, out))
            self.assertTrue(any("secret" in w.lower() for w in res.warnings), res.warnings)
            self.assertFalse(any(SECRET_VAL in w for w in res.warnings + [res.message]))
            for fpath in out.rglob("*"):
                if fpath.is_file():
                    self.assertNotIn(SECRET_VAL, fpath.read_bytes().decode("utf-8", errors="replace"), fpath.name)

    def test_error_messages_list_valid_choices(self):
        res = self.run_export(fmt="pdf")
        self.assertFalse(res.ok)
        self.assertIn("instructions", res.message)
        res = self.run_export(agent="nobody")
        self.assertFalse(res.ok)
        self.assertIn("agent-a", res.message)
        res = self.run_export(agent="agent-b")
        self.assertFalse(res.ok)
        self.assertIn("agent-a", res.message)
        res = self.run_export()
        self.assertFalse(res.ok)
        self.assertIn("claude-memory", res.message)
        res = export.export_memory(
            self.base / "missing", self.output, fmt="single-file",
            home=self.home, env={}, now=NOW, specs=fake_specs(),
        )
        self.assertFalse(res.ok)
        self.assertFalse(self.output.exists())

    def test_for_agent_specs(self):
        self.assertEqual(
            export.for_agent("agent-a", fake_specs(100)),
            {"format": "instructions", "file": "GUIDE.md", "max_bytes": 100},
        )
        self.assertIsNone(export.for_agent("agent-b", fake_specs()))
        self.assertIsNone(export.for_agent("nobody", fake_specs()))
        self.assertEqual(export.for_agent("codex"), {"format": "instructions", "file": "AGENTS.md", "max_bytes": 32768})
        self.assertEqual(export.for_agent("claude-code"), {"format": "claude-memory"})
        self.assertEqual(export.for_agent("gemini-cli")["file"], "GEMINI.md")
        self.assertEqual(export.for_agent("antigravity"), {"format": "instructions", "file": "GEMINI.md", "max_bytes": 24000})
        for fmt in (export.for_agent(a)["format"] for a in ("opencode", "copilot")):
            self.assertIn(fmt, export.FORMATS)


if __name__ == "__main__":
    unittest.main()

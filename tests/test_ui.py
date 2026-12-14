"""Static, ES5, palette, and CSP integrity checks for the single-file Web UI (all 9 UI tests from `test_pagina.py`)."""
import colorsys
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from memboard import guard, handoff, serve, view

VIEWS_DIR = Path(view.__file__).parent / "views"
VIEWS = ("home", "pages", "map", "rules", "connectors", "proposals", "health", "activity", "settings")
FORBIDDEN_JS = (
    (r"\binnerHTML\b|\bouterHTML\b|\binsertAdjacentHTML\b|document\.write\(", "builds HTML from strings"),
    (r"\beval\(|new Function\(", "evaluates dynamic code"),
    (r"=>", "uses arrow functions"),
    (r"^\s*(let|const)\s", "uses let or const"),
    (r"\basync\s+function\b|\bawait\s", "uses async/await"),
    (r"setAttribute\(\s*[\"']style[\"']|\.cssText\b", "sets inline styles via attribute/cssText"),
    (r"setAttribute\(\s*[\"']on[a-z]+[\"']", "sets inline event handler attribute"),
)


def _strip_comments_and_strings(code: str) -> str:
    out = []
    for line in code.splitlines():
        line = re.sub(r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'", '""', line)
        line = re.sub(r"/(?![/*])(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\n])+/[gimuy]*", "/x/", line)
        out.append(re.sub(r"//.*$", "", line))
    return "\n".join(out)


class UIPieces(unittest.TestCase):
    def test_every_view_has_its_assets_and_container(self):
        shell = (VIEWS_DIR.parent / "view.html").read_text(encoding="utf-8")
        for v in VIEWS:
            self.assertTrue((VIEWS_DIR / (v + ".js")).is_file(), v)
            self.assertTrue((VIEWS_DIR / (v + ".css")).is_file(), v)
            self.assertIn('data-view="%s"' % v, shell)
            self.assertRegex(shell, r'id="view-%s"' % v)
        for stem in view.SCRIPTS:
            self.assertTrue((VIEWS_DIR / (stem + ".js")).is_file(), stem)
        for stem in view.STYLES:
            self.assertTrue((VIEWS_DIR / (stem + ".css")).is_file(), stem)
        self.assertEqual({p.stem for p in VIEWS_DIR.glob("*.js")} - set(view.SCRIPTS), set())
        self.assertEqual({p.stem for p in VIEWS_DIR.glob("*.css")} - set(view.STYLES), set())

    def test_js_follows_es5_and_dom_safety_rules(self):
        for path in sorted(VIEWS_DIR.glob("*.js")):
            cleaned = _strip_comments_and_strings(path.read_text(encoding="utf-8"))
            for pattern, why in FORBIDDEN_JS:
                found = re.search(pattern, cleaned, re.M)
                self.assertIsNone(found, "%s %s: %r" % (path.name, why, found.group(0) if found else ""))
            self.assertNotIn("`", cleaned, "%s uses template literals" % path.name)

    def test_top_level_js_function_names_are_unique(self):
        seen = {}
        for path in sorted(VIEWS_DIR.glob("*.js")):
            for name in re.findall(r"^  function ([A-Za-z0-9_]+)\(", path.read_text(encoding="utf-8"), re.M):
                self.assertNotIn(name, seen, "%s appears in %s and %s" % (name, seen.get(name), path.name))
                seen[name] = path.name

    def test_css_avoids_saturated_green_and_yellow_hues(self):
        for path in sorted(VIEWS_DIR.glob("*.css")):
            for raw in re.findall(r"#([0-9a-fA-F]{6})\b", path.read_text(encoding="utf-8")):
                r, g, b = (int(raw[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
                hue, _, sat = colorsys.rgb_to_hls(r, g, b)
                if sat < 0.25:
                    continue
                deg = hue * 360
                self.assertFalse(20 <= deg <= 165, "%s contains forbidden hue #%s" % (path.name, raw))

    @unittest.skipUnless(shutil.which("node"), "node required for JS syntax check")
    def test_bundled_js_parses_cleanly_in_node(self):
        template = view._template()
        m = re.search(r'<script nonce="\{\{NONCE\}\}">\n?(.*)</script>', template, re.S)
        self.assertIsNotNone(m)
        with tempfile.TemporaryDirectory() as tmp:
            js_file = Path(tmp) / "bundle.js"
            js_file.write_text(m.group(1), encoding="utf-8")
            res = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr[-800:])


class RenderedOutput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.memory = root / "memory"
        self.home = root / "home"
        (self.memory / "pages").mkdir(parents=True)
        self.home.mkdir()
        (self.memory / "MEMORY.md").write_text("# Rules\n", encoding="utf-8")
        (self.memory / "index.md").write_text("# Index\n\n## Always read\n\n## Other\n", encoding="utf-8")
        (self.memory / "log.md").write_text("# Log\n", encoding="utf-8")
        guard.note(self.memory, "shop", "codex", "# Shop\n\nSells </script><script>alert(1)</script> coffee.\n",
                   summary="The shop")

    def tearDown(self):
        self.tmp.cleanup()

    def test_static_html_strips_placeholders_and_nonces(self):
        doc = view.generate(self.memory, self.home)
        self.assertNotIn("{{", doc.split('id="data"')[0])
        self.assertNotIn("nonce=", doc)
        self.assertEqual(doc.count("<script"), 2)
        payload = json.loads(re.search(r'id="data"[^>]*>(.*?)</script>', doc, re.S).group(1))
        self.assertIn("alert(1)", payload["pages"][0]["body"])
        self.assertIsNone(payload["live"])

    def test_served_html_carries_csp_nonce_and_no_inline_handlers(self):
        doc = view.generate(self.memory, self.home, live={"token": "x"}, nonce="abc123")
        self.assertEqual(doc.count('<script nonce="abc123">'), 1)
        self.assertEqual(doc.count('<style nonce="abc123">'), 1)
        shell_part = doc.split('id="data"')[0]
        self.assertNotIn(' style="', shell_part)
        self.assertNotRegex(shell_part, r'\son[a-z]+="')
        policy = serve.csp_policy("abc123")
        self.assertIn("script-src 'nonce-abc123'", policy)
        self.assertIn("style-src 'nonce-abc123'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-inline", serve.csp_policy())

    def test_view_data_includes_every_panel_contract(self):
        d = view.data(self.memory, self.home)
        self.assertEqual(d["updates"]["total"], 1)
        self.assertEqual(d["updates"]["items"][0]["author"], "codex")
        for field in ("has_git", "remote", "ahead", "behind", "uncommitted", "last_sync"):
            self.assertIn(field, d["sync"])
        for field in ("exists", "pages", "vectors", "semantic"):
            self.assertIn(field, d["search_index"])
        self.assertEqual(d["conversations"], {"read": False, "last": None})
        self.assertEqual(d["version"]["memory_format"], 0)
        self.assertEqual(d["expiring"], [])
        self.assertEqual(d["handoffs"], [])
        json.dumps(d)

    def test_handoffs_reach_page_with_secrets_redacted(self):
        secret = "ghp_" + "FakeToken0123456789abcdefghijklmnop"
        self.assertTrue(handoff.leave(self.memory, "codex", "Next: one.", work="shop").ok)
        self.assertTrue(handoff.leave(self.memory, "claude-code", "Next: two.", work="shop").ok)
        with (self.memory / "handoffs" / "site.jsonl").open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "id": "20200101-000000-aaaa", "when": "2020-01-01 00:00",
                "author": "codex", "text": "Next: use %s" % secret,
            }) + "\n")
        d = view.data(self.memory, self.home)
        self.assertEqual([h["work"] for h in d["handoffs"]], ["shop", "site"])
        self.assertEqual(d["handoffs"][0]["count"], 2)
        self.assertEqual(set(d["handoffs"][0]), {"work", "author", "when", "text", "folder", "count"})
        self.assertNotIn(secret, json.dumps(d))
        self.assertIn("homRenderHandoffs", view.generate(self.memory, self.home))


if __name__ == "__main__":
    unittest.main()

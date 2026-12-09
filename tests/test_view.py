"""Full test suite for `memboard.view` matching all 17 tests in `test_ver.py`."""
import json
import os
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import config, view

from .test_graph import PAGE, sample_memory, write_file

SAMPLE_LOG = """# Log

Append-only.

```
## [YYYY-MM-DD HH:MM] note | Example Title
By <agent>: example.
```

## [2026-01-01 10:00] note | Title a
By agent-one: first edit.

## [2026-01-02 11:30] replace | Title b
By agent-two: second edit.
Second line.
"""

MALICIOUS = "Hello </script><script>alert(1)</script> and <!-- nothing -->."
_DATA_RE = re.compile(r'<script id="data" type="application/json">(.*?)</script>', re.S)


def make_proposal(**overrides) -> dict:
    prop = {
        "id": "20260101-100000-ab12",
        "when": "2026-01-01 10:00",
        "from": "agent-one",
        "kind": "other",
        "title": "Review page a",
        "why": "Test reason.",
        "pages": ["a"],
        "changes": [],
        "digests": {},
        "key": "other-a",
        "status": "pending",
        "resolved": None,
    }
    prop.update(overrides)
    return prop


def save_proposal(memory: Path, prop: dict) -> Path:
    return write_file(memory / "proposals" / (prop["id"] + ".json"), json.dumps(prop, ensure_ascii=False, indent=1))


def without_generated(payload: dict) -> dict:
    copy = dict(payload)
    del copy["generated"]
    return copy


class TestView(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = sample_memory(self.root)
        write_file(self.memory / "MEMORY.md", "# How this memory works\n")
        write_file(self.memory / "log.md", SAMPLE_LOG)

    def tearDown(self):
        self.tmp.cleanup()

    def test_static_view_redacts_secrets_while_live_keeps_real_text(self):
        secret = "sk-ant-" + "a" * 40
        pfile = next((self.memory / "pages").glob("*.md"))
        pfile.write_text(pfile.read_text(encoding="utf-8") + "\nkey: %s\n" % secret, encoding="utf-8")
        static_dump = json.dumps(view.data(self.memory, self.home), ensure_ascii=False)
        self.assertNotIn(secret, static_dump)
        live_dump = json.dumps(view.data(self.memory, self.home, live={"token": "x"}), ensure_ascii=False)
        self.assertIn(secret, live_dump)

    def test_payload_schema_and_graph_fields(self):
        d = view.data(self.memory, self.home)
        self.assertEqual(set(d), {
            "name", "generated", "pages", "sections", "graph", "health", "sources", "log", "pulse",
            "sessions", "origins", "history", "plugs", "proposals", "manual_edits", "has_snapshot",
            "settings", "owner", "review", "machine", "rules", "profile", "cloud_imports", "extensions",
            "index_sections", "updates", "expiring", "handoffs", "hook", "sync", "search_index",
            "conversations", "version", "live",
        })
        self.assertEqual(d["hook"], {"has_agent": False, "installed": False})
        self.assertEqual(d["name"], "memory")
        self.assertRegex(d["generated"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")

        a = next(p for p in d["pages"] if p["name"] == "a")
        self.assertEqual((a["title"], a["section"], a["always_read"]), ("Title a", "Always read", True))
        self.assertIn("[[ghost]]", a["body"])
        self.assertNotIn("summary:", a["body"])
        self.assertEqual((a["outgoing"], a["incoming"]), (["b", "c"], ["b"]))
        self.assertEqual(d["sections"], [
            {"title": "Always read", "pages": ["a"], "always_read": True},
            {"title": "Topics", "pages": ["b", "c", "f"], "always_read": False},
            {"title": "Unindexed", "pages": ["d", "e"], "always_read": False},
        ])
        self.assertEqual(d["graph"], {"broken": [{"page": "a", "target": "ghost"}], "orphans": ["f"], "islands": 3})
        self.assertFalse(d["health"]["ok"])
        self.assertEqual(d["health"]["unindexed"], ["d", "e"])
        self.assertEqual(d["health"]["pages"], 6)
        self.assertIsNone(d["sources"])
        self.assertEqual((d["history"], d["plugs"]), ([], []))
        json.dumps(d)

    def test_log_newest_first_ignoring_code_fence_examples(self):
        log_entries = view.data(self.memory, self.home)["log"]
        self.assertEqual(log_entries, [
            {"when": "2026-01-02 11:30", "action": "replace", "title": "Title b",
             "text": "By agent-two: second edit.\nSecond line."},
            {"when": "2026-01-01 10:00", "action": "note", "title": "Title a",
             "text": "By agent-one: first edit."},
        ])

    def test_log_keeps_only_latest_sixty_entries(self):
        entries = "".join("## [2026-02-%02d 09:00] note | Note %d\nBy agent-one: ok.\n\n" % (1 + n % 28, n)
                          for n in range(75))
        write_file(self.memory / "log.md", "# Log\n\n" + entries)
        log_entries = view.data(self.memory, self.home)["log"]
        self.assertEqual(len(log_entries), 60)
        self.assertEqual((log_entries[0]["title"], log_entries[-1]["title"]), ("Note 74", "Note 15"))

    def test_pulse_counts_entire_log_by_day(self):
        entries = "".join("## [2026-02-10 09:%02d] note | Note %d\nBy agent-one: ok.\n\n" % (n % 60, n)
                          for n in range(75))
        entries += "## [2026-02-12 08:00] review | Review\nBy agent-one: ok.\n\n"
        entries += "## [2025-11-01 08:00] note | Very old\nBy agent-one: ok.\n\n"
        write_file(self.memory / "log.md", "# Log\n\n" + entries)
        pulse = view.data(self.memory, self.home, now=datetime(2026, 2, 12, 12, 0))["pulse"]
        self.assertEqual(len(pulse), 30)
        self.assertEqual((pulse[0]["day"], pulse[-1]["day"]), ("2026-01-14", "2026-02-12"))
        by_day = {p["day"]: p for p in pulse}
        self.assertEqual(by_day["2026-02-10"], {"day": "2026-02-10", "total": 75, "actions": {"note": 75}})
        self.assertEqual(by_day["2026-02-12"]["actions"], {"review": 1})
        self.assertEqual(by_day["2026-02-11"], {"day": "2026-02-11", "total": 0, "actions": {}})
        self.assertEqual(sum(p["total"] for p in pulse), 76)

    def test_sessions_group_consecutive_edits_by_same_author(self):
        write_file(
            self.memory / "log.md",
            "# Log\n\n"
            "## [2026-03-01 09:00] note | One\nBy agent-one: first.\n\n"
            "## [2026-03-01 09:20] note | Two\nBy agent-one: second.\n\n"
            "## [2026-03-01 09:25] note | Three\nBy agent-two: third.\n\n"
            "## [2026-03-01 12:00] review | Review\nBy agent-two: left 2.\n\n",
        )
        sess = view.data(self.memory, self.home)["sessions"]
        self.assertEqual([(s["who"], s["count"]) for s in sess], [("agent-two", 1), ("agent-two", 1), ("agent-one", 2)])
        first = sess[-1]
        self.assertEqual((first["start"], first["end"]), ("2026-03-01 09:00", "2026-03-01 09:20"))
        self.assertEqual(first["titles"], ["One", "Two"])
        self.assertEqual(first["actions"], {"note": 2})

    def test_origins_grouped_by_location_and_page(self):
        write_file(
            self.memory / "sources.md",
            "# Sources\n\n## Tracked locations\n\n- `~/notes`\n\n## Read\n\n"
            "- `~/notes/one.md` · [[a]], [[b]]\n"
            "- `~/notes/two.md` · skip: just a list\n"
            "- `~/other/three.md` · [[a]]\n",
        )
        orig = view.data(self.memory, self.home)["origins"]
        self.assertEqual(orig["locations"][0], {"location": "~/notes", "sources": 1, "skipped": 1, "pages": ["a", "b"]})
        self.assertEqual(orig["locations"][1]["pages"], ["a"])
        self.assertEqual([x["source"] for x in orig["by_page"]["a"]], ["~/notes/one.md", "~/other/three.md"])
        self.assertEqual([x["source"] for x in orig["by_page"]["b"]], ["~/notes/one.md"])

    def test_generate_assembles_all_stylesheets_and_scripts(self):
        doc = view.generate(self.memory, self.home)
        for mark in (view.STYLES_MARK, view.SCRIPTS_MARK):
            self.assertNotIn(mark, doc)
        self.assertEqual(doc.count("<script>"), 1)
        self.assertIn("function booStart()", doc)
        self.assertIn(":root", doc)

    def test_sources_history_and_plugs_loaded_resiliently(self):
        write_file(self.home / "notes/one.md", "Rule one.\n")
        write_file(
            self.memory / "sources.md",
            "# Sources\n\n## Tracked locations\n\n- `~/notes`\n\n## Read\n\n- `~/notes/one.md` · [[a]]\n",
        )
        write_file(
            self.memory / "history/log.jsonl",
            '{"id": "one", "page": "a"}\n\nnot json\n{"id": "two", "page": "b"}\n',
        )
        write_file(
            self.memory / "plugs/log.json",
            json.dumps([{"file": "~/AGENTS.md", "when": "2026-01-01 10:00"}]),
        )
        d = view.data(self.memory, self.home)
        s = d["sources"]
        self.assertEqual(s["locations"], ["~/notes"])
        self.assertEqual(s["unstamped"], ["~/notes/one.md"])
        self.assertEqual(s["unread"], [])
        self.assertTrue(s["ok"])
        self.assertIn("up_to_date", s)
        self.assertEqual([h["id"] for h in d["history"]], ["one", "two"])
        self.assertEqual(d["plugs"][0]["file"], "~/AGENTS.md")

    def test_rules_redacts_secrets_and_gates_codex_session(self):
        write_file(self.memory / "MEMORY.md", "# Rules\n\nkey: sk-ant-0123456789abcdefghijABCDEFGHIJ\n")
        write_file(self.home / ".claude" / "settings.json", "{}\n")
        d = view.data(self.memory, self.home)
        claude = next(a for a in d["rules"]["agents"] if a["id"] == "claude-code")
        self.assertEqual(claude["parts"][0]["key"], "prompt")
        self.assertTrue(all(isinstance(a["parts"], list) for a in d["rules"]["agents"]))
        write_file(self.home / ".codex" / "config.toml", "")
        write_file(
            self.home / ".codex" / "sessions" / "2026" / "11" / "30" / "rollout-x.jsonl",
            json.dumps({"type": "session_meta", "payload": {"base_instructions": {"text": "You are Codex."}}}) + "\n",
        )
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.home / ".config"),
                                          "APPDATA": str(self.home / ".config")}):
            self.assertNotIn("You are Codex.", json.dumps(view.data(self.memory, self.home)["rules"]))
            self.assertTrue(config.set_value(self.memory, "rules.codex_session", "yes", self.home)[0])
            self.assertIn("You are Codex.", json.dumps(view.data(self.memory, self.home)["rules"]))
        self.assertIn("# Rules", d["rules"]["memory"]["text"])
        self.assertNotIn("sk-ant-0123456789", d["rules"]["memory"]["text"])
        self.assertGreater(d["rules"]["index"]["bytes"], 0)
        self.assertEqual(sorted(d["extensions"]), ["agents", "items", "projects", "warnings"])

    def test_generate_single_offline_html_with_no_external_references(self):
        doc = view.generate(self.memory, self.home)
        self.assertTrue(doc.startswith("<!doctype html>"))
        lower = doc.lower()
        for bad in ("<script src", "<link ", "@import", "url(http"):
            self.assertNotIn(bad, lower)
        self.assertNotIn(view.DATA_MARK, doc)
        self.assertNotIn(view.NAME_MARK, doc)

    def test_embedded_json_matches_view_data(self):
        doc = view.generate(self.memory, self.home)
        found = _DATA_RE.findall(doc)
        self.assertEqual(len(found), 1)
        embedded = json.loads(found[0])
        self.assertEqual(without_generated(embedded), without_generated(view.data(self.memory, self.home)))

    def test_page_body_cannot_close_embedded_json_script_tag(self):
        write_file(self.memory / "pages/evil.md", PAGE.format(s="Evil", t="Evil", b=MALICIOUS))
        doc = view.generate(self.memory, self.home)
        self.assertEqual(doc.count('id="data"'), 1)
        self.assertNotIn("</script><script>alert(1)</script>", doc)
        self.assertNotIn("<!-- nothing", doc)
        found = _DATA_RE.findall(doc)
        self.assertEqual(len(found), 1)
        evil = next(p for p in json.loads(found[0])["pages"] if p["name"] == "evil")
        self.assertIn(MALICIOUS, evil["body"])

    def test_editing_and_review_metadata_present(self):
        save_proposal(self.memory, make_proposal())
        d = view.data(self.memory, self.home, now=datetime(2026, 1, 10, 9, 0))
        self.assertEqual([p["id"] for p in d["proposals"]], ["20260101-100000-ab12"])
        first = d["proposals"][0]
        self.assertEqual((first["status"], first["kind"], first["pages"]), ("pending", "other", ["a"]))
        self.assertIsInstance(d["manual_edits"], list)
        self.assertIsInstance(d["has_snapshot"], bool)
        keys = [s["key"] for s in d["settings"]]
        self.assertIn("owner", keys)
        self.assertIn("review.every_days", keys)
        self.assertEqual(d["owner"], "owner")
        self.assertEqual(d["review"], {"last": None, "every_days": 7, "due": True})
        self.assertEqual(set(d["machine"]), {"agents", "improvements"})
        self.assertEqual(d["index_sections"], ["Always read", "Topics"])
        self.assertIsNone(d["live"])
        self.assertEqual(d["generated"], "2026-01-10 09:00")
        json.dumps(d)

    def test_proposals_sorted_pending_first_newest_first(self):
        save_proposal(self.memory, make_proposal(
            id="20260103-100000-cc33", when="2026-01-03 10:00", key="other-c", status="rejected",
            resolved={"when": "2026-01-04 10:00", "by": "owner", "note": "", "ids": []}))
        save_proposal(self.memory, make_proposal())
        save_proposal(self.memory, make_proposal(
            id="20260102-100000-bb22", when="2026-01-02 10:00", key="other-b"))
        ids = [p["id"] for p in view.data(self.memory, self.home)["proposals"]]
        self.assertEqual(ids, ["20260102-100000-bb22", "20260101-100000-ab12", "20260103-100000-cc33"])

    def test_live_meta_only_present_when_supplied_by_server(self):
        live_data = json.loads(_DATA_RE.findall(view.generate(self.memory, self.home, live={"token": "abc"}))[0])
        self.assertEqual(live_data["live"], {"token": "abc"})
        static_data = json.loads(_DATA_RE.findall(view.generate(self.memory, self.home))[0])
        self.assertIsNone(static_data["live"])

    def test_proposal_fields_cannot_break_script_tag(self):
        save_proposal(self.memory, make_proposal(title=MALICIOUS, why="Says <b>this</b>."))
        doc = view.generate(self.memory, self.home)
        self.assertEqual(doc.count('id="data"'), 1)
        self.assertNotIn("</script><script>alert(1)</script>", doc)
        self.assertNotIn("<b>this</b>", doc)
        embedded = json.loads(_DATA_RE.findall(doc)[0])
        self.assertEqual(embedded["proposals"][0]["title"], MALICIOUS)
        self.assertEqual(embedded["proposals"][0]["why"], "Says <b>this</b>.")


if __name__ == "__main__":
    unittest.main()

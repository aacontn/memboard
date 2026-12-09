"""Full stdio MCP connector test suite matching all 34 tests in `test_conector.py`."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from memboard import connector, guard
from memboard.connector import Server, serve_stdio

INDEX = """# Index

One line per page.

## Always read

- [[how-to-work]] — Tone and language

## Other

- [[quotes]] — Quote validity rules
"""

HOW_TO_WORK = """---
summary: Tone and language
updated: 2026-01-01
authors: [codex]
---

# How to work

Reply in plain English.
"""

QUOTES = """---
summary: Quote validity rules
updated: 2026-01-01
authors: [codex]
---

# Quotes

Valid for ten days.
"""

ALL_TOOLS = {
    "memboard_start",
    "memboard_search",
    "memboard_read",
    "memboard_note",
    "memboard_propose",
    "memboard_undo",
    "memboard_resume",
    "memboard_handoff",
}


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# How it works\n\nRead the index.\n", encoding="utf-8")
        (self.memory / "index.md").write_text(INDEX, encoding="utf-8")
        (self.memory / "log.md").write_text("# Log\n\nAppend only.\n", encoding="utf-8")
        (self.memory / "pages" / "how-to-work.md").write_bytes(HOW_TO_WORK.encode("utf-8"))
        (self.memory / "pages" / "quotes.md").write_bytes(QUOTES.encode("utf-8"))
        self.server = Server(self.memory, "claude-app")

    def tearDown(self):
        self.tmp.cleanup()

    def request(self, method, params=None, req_id=1):
        msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        return json.loads(self.server.handle(json.dumps(msg)))

    def call_tool(self, name, arguments=None):
        resp = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        self.assertIn("result", resp, resp)
        res = resp["result"]
        self.assertEqual(res["content"][0]["type"], "text")
        return res["content"][0]["text"], res["isError"]

    def err_code(self, resp):
        self.assertIn("error", resp, resp)
        return resp["error"]["code"]

    # --- Protocol ---

    def test_initialize_known_version(self):
        resp = self.request(
            "initialize",
            {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        )
        res = resp["result"]
        self.assertEqual(resp["id"], 1)
        self.assertEqual(res["protocolVersion"], "2025-03-26")
        self.assertEqual(res["capabilities"], {"tools": {}})
        self.assertEqual(res["serverInfo"]["name"], "memboard")
        self.assertTrue(res["serverInfo"]["version"])
        self.assertIn("memboard_start", res["instructions"])

    def test_initialize_unknown_version_falls_back(self):
        self.assertEqual(self.request("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.request("initialize", {})["result"]["protocolVersion"], "2025-06-18")

    def test_notifications_return_no_response(self):
        self.assertIsNone(self.server.handle('{"jsonrpc":"2.0","method":"notifications/initialized"}'))
        self.assertIsNone(self.server.handle('{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":3}}'))
        self.assertIsNone(self.server.handle('{"jsonrpc":"2.0","method":"custom/unknown"}'))
        self.assertIsNone(self.server.handle("   \n"))

    def test_ping(self):
        self.assertEqual(self.request("ping", req_id="a")["result"], {})
        self.assertEqual(self.request("ping", req_id="a")["id"], "a")

    def test_lists_all_eight_tools_with_valid_schemas(self):
        tools = self.request("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, ALL_TOOLS)
        for tool in tools:
            self.assertTrue(tool["description"].strip())
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertIsInstance(tool["inputSchema"]["required"], list)
            self.assertIsInstance(tool["inputSchema"]["properties"], dict)

    def test_broken_json_returns_parse_error(self):
        resp = json.loads(self.server.handle('{"jsonrpc": "2.0", "id": 1, "method": '))
        self.assertEqual(self.err_code(resp), -32700)
        self.assertIsNone(resp["id"])

    def test_unknown_method_returns_method_not_found(self):
        resp = self.request("resources/list", req_id=7)
        self.assertEqual(self.err_code(resp), -32601)
        self.assertEqual(resp["id"], 7)

    def test_malformed_request_returns_invalid_request(self):
        for raw in (
            '{"jsonrpc":"2.0","id":1}',
            '{"id":1,"method":"ping"}',
            "[1, 2]",
            '"hello"',
            '{"jsonrpc":"2.0","id":true,"method":"ping"}',
            '{"jsonrpc":"2.0","id":1,"method":5}',
        ):
            resp = json.loads(self.server.handle(raw))
            self.assertEqual(self.err_code(resp), -32600, raw)
        bad_params = json.loads(self.server.handle('{"jsonrpc":"2.0","id":4,"method":"ping","params":[1]}'))
        self.assertEqual(self.err_code(bad_params), -32602)

    def test_oversized_line_rejected(self):
        resp = json.loads(self.server.handle("x" * (connector.LINE_CAP + 1)))
        self.assertEqual(self.err_code(resp), -32600)

    def test_invalid_tool_arguments(self):
        cases = [
            ("memboard_search", {}),
            ("memboard_search", {"query": 5}),
            ("memboard_search", {"query": "x", "limit": 0}),
            ("memboard_search", {"query": "x", "limit": 21}),
            ("memboard_search", {"query": "x", "limit": "3"}),
            ("memboard_search", {"query": "x", "limit": True}),
            ("memboard_search", {"query": "x", "extra": 1}),
            ("memboard_read", {}),
            ("memboard_note", {"page": "x", "append": "yes"}),
            ("memboard_note", {"page": "x", "locations": ["a", 2]}),
            ("memboard_propose", {"proposals": []}),
            ("memboard_propose", {"proposals": ["text"]}),
            ("memboard_undo", {}),
            ("missing_tool", {}),
        ]
        for name, arguments in cases:
            resp = self.request("tools/call", {"name": name, "arguments": arguments})
            self.assertEqual(self.err_code(resp), -32602, (name, arguments))
        self.assertEqual(self.err_code(self.request("tools/call", {"name": "memboard_read", "arguments": ["how-to-work"]})), -32602)
        self.assertEqual(self.err_code(self.request("tools/call", {"arguments": {}})), -32602)

    # --- Read tools ---

    def test_start_loads_rules_index_and_always_read(self):
        text, err = self.call_tool("memboard_start")
        self.assertFalse(err)
        self.assertIn("# How it works", text)
        self.assertIn("## Always read", text)
        self.assertIn("Reply in plain English.", text)
        self.assertNotIn("Valid for ten days.", text)

    def test_start_without_memory_returns_error(self):
        (self.memory / "MEMORY.md").unlink()
        text, err = self.call_tool("memboard_start")
        self.assertTrue(err)
        self.assertIn("MEMORY.md", text)

    def test_search_finds_matching_page_or_reports_none(self):
        text, err = self.call_tool("memboard_search", {"query": "quotes"})
        self.assertFalse(err)
        self.assertIn("quotes", text)
        self.assertIn("Quote validity rules", text)
        self.assertNotIn("how-to-work", text)
        text, err = self.call_tool("memboard_search", {"query": "zzzz"})
        self.assertFalse(err)
        self.assertIn("No matches found", text)

    def test_search_respects_limit(self):
        limited, _ = self.call_tool("memboard_search", {"query": "language quotes", "limit": 1})
        self.assertIn("1 matching page", limited)

    def test_read_page_with_or_without_extension(self):
        text, err = self.call_tool("memboard_read", {"page": "how-to-work"})
        self.assertFalse(err)
        self.assertEqual(text, HOW_TO_WORK)
        self.assertEqual(self.call_tool("memboard_read", {"page": "how-to-work.md"})[0], HOW_TO_WORK)

    def test_read_missing_page_suggests_search(self):
        missing, err = self.call_tool("memboard_read", {"page": "does-not-exist"})
        self.assertTrue(err)
        self.assertIn("memboard_search", missing)

    def test_read_blocks_path_traversal(self):
        (self.memory.parent / "x.md").write_text("MUST-NOT-LEAK", encoding="utf-8")
        (self.memory / "x.md").write_text("MUST-NOT-LEAK", encoding="utf-8")
        for slug in ("../x", "../../x", "/etc/passwd", "pages/../x", "How To Work", ""):
            txt, err = self.call_tool("memboard_read", {"page": slug})
            self.assertTrue(err, slug)
            self.assertNotIn("MUST-NOT-LEAK", txt)

    def test_read_and_search_redact_secrets(self):
        secret = "ghp_" + "a1B2" * 9
        (self.memory / "pages" / "accounts.md").write_text(
            "---\nsummary: Accounts\n---\n\n# Accounts\n\nToken is %s.\n" % secret, encoding="utf-8",
        )
        txt, _ = self.call_tool("memboard_read", {"page": "accounts"})
        self.assertNotIn(secret, txt)
        self.assertIn("[secret redacted]", txt)
        txt, _ = self.call_tool("memboard_search", {"query": "token"})
        self.assertNotIn(secret, txt)

    # --- Write, propose & undo tools ---

    def test_note_forwards_all_arguments_to_gate(self):
        done = guard.NoteResult(
            True, "Created new page 'Email'.", page="email", id="20261206-103000-ab12",
            created=True, warnings=["Broken link [[other]]."],
        )
        with mock.patch("memboard.connector.gate.note", return_value=done) as note_fn:
            txt, err = self.call_tool("memboard_note", {
                "page": "email", "text": "# Email\n\nGoes to shared inbox.\n",
                "summary": "Shared inbox location", "section": "Other",
                "why": "Owner said so", "requested": True, "locations": ["Email · team"],
            })
        self.assertFalse(err)
        self.assertIn("Created new page 'Email'.", txt)
        self.assertIn("20261206-103000-ab12", txt)
        self.assertIn("[[other]]", txt)
        pos, kw = note_fn.call_args
        self.assertEqual(pos, (self.memory, "email", "claude-app"))
        self.assertEqual(kw, {
            "body": "# Email\n\nGoes to shared inbox.\n", "append": None,
            "summary": "Shared inbox location", "locations": ["Email · team"],
            "section": "Other", "superseded_by": None, "why": "Owner said so",
            "requested": True, "replace": None, "with_line": None, "until": None,
            "aliases": None, "home": None,
        })

    def test_note_replace_line_and_aliases(self):
        done = guard.NoteResult(True, "Updated 'Price'.", id="20261206-103000-ef56")
        with mock.patch("memboard.connector.gate.note", return_value=done) as note_fn:
            txt, err = self.call_tool("memboard_note", {
                "page": "price", "replace": "Costs 10", "with_line": "- Costs 12.",
                "until": "2026-12-01", "aliases": ["Rate"],
            })
        self.assertFalse(err, txt)
        kw = note_fn.call_args[1]
        self.assertIsNone(kw["body"])
        self.assertEqual((kw["replace"], kw["with_line"], kw["until"], kw["aliases"]),
                         ("Costs 10", "- Costs 12.", "2026-12-01", ["Rate"]))
        for bad in ({"page": "price", "with_line": "- Costs 12."},
                    {"page": "price", "replace": "Costs 10", "text": "# Price\n\nX.\n"}):
            with mock.patch("memboard.connector.gate.note") as note_fn:
                _, err = self.call_tool("memboard_note", bad)
            self.assertTrue(err, bad)
            note_fn.assert_not_called()

    def test_note_append_mode_passes_home(self):
        done = guard.NoteResult(True, "Updated 'Quotes'.", id="20261206-103000-cd34")
        home = Path(self.tmp.name) / "home"
        self.server = Server(self.memory, "claude-app", home=home)
        with mock.patch("memboard.connector.gate.note", return_value=done) as note_fn:
            _, err = self.call_tool("memboard_note", {"page": "quotes", "text": "Sent via email.", "append": True})
        self.assertFalse(err)
        kw = note_fn.call_args[1]
        self.assertIsNone(kw["body"])
        self.assertEqual(kw["append"], "Sent via email.")
        self.assertEqual(kw["why"], "")
        self.assertFalse(kw["requested"])
        self.assertEqual(kw["home"], home)

    def test_note_failure_returns_tool_error(self):
        bad = guard.NoteResult(False, "New page needs a summary.")
        with mock.patch("memboard.connector.gate.note", return_value=bad):
            txt, err = self.call_tool("memboard_note", {"page": "new-page", "text": "# New\n"})
        self.assertTrue(err)
        self.assertIn("summary", txt)

    def test_note_oversized_text_rejected(self):
        with mock.patch("memboard.connector.gate.note") as note_fn:
            resp = self.request("tools/call", {"name": "memboard_note", "arguments": {
                "page": "x", "text": "a" * (connector.TEXT_CAP + 1)}})
        self.assertEqual(self.err_code(resp), -32602)
        note_fn.assert_not_called()

    def test_internal_exception_does_not_crash_server_or_leak_detail(self):
        with mock.patch("memboard.connector.gate.note", side_effect=RuntimeError("internal secret detail")):
            txt, err = self.call_tool("memboard_note", {"page": "x", "text": "# X\n"})
        self.assertTrue(err)
        self.assertNotIn("internal secret detail", txt)
        self.assertEqual(self.request("ping")["result"], {})

    def test_undo_forwards_to_gate(self):
        done = guard.NoteResult(True, "Reverted 20261206-103000-ab12.", id="20261206-103100-ef56")
        with mock.patch("memboard.connector.gate.undo", return_value=done) as undo_fn:
            txt, err = self.call_tool("memboard_undo", {"id": "20261206-103000-ab12"})
        self.assertFalse(err)
        self.assertIn("Reverted", txt)
        undo_fn.assert_called_once_with(self.memory, "20261206-103000-ab12", "claude-app", home=None)

    def test_undo_failure_returns_error(self):
        bad = guard.NoteResult(False, "No entry found with id 1.")
        with mock.patch("memboard.connector.gate.undo", return_value=bad):
            txt, err = self.call_tool("memboard_undo", {"id": "1"})
        self.assertTrue(err)
        self.assertIn("No entry found", txt)

    def test_propose_saves_valid_items_and_reports_discarded(self):
        props = [
            {"kind": "outdated", "title": "Quotes are now valid for fifteen days",
             "why": "Page says ten; owner stated fifteen.", "pages": ["quotes"],
             "changes": [{"page": "quotes", "body": "# Quotes\n\nValid for fifteen days.\n"}]},
            {"kind": "other", "why": "Missing title."},
        ]
        txt, err = self.call_tool("memboard_propose", {"proposals": props})
        self.assertFalse(err)
        self.assertIn("Saved 1 proposal", txt)
        self.assertIn("Quotes are now valid for fifteen days", txt)
        saved = list((self.memory / "proposals").glob("*.json"))
        self.assertEqual(len(saved), 1)
        self.assertIn(saved[0].stem, txt)
        self.assertEqual(json.loads(saved[0].read_text(encoding="utf-8"))["from"], "claude-app")
        self.assertEqual((self.memory / "pages" / "quotes.md").read_text(encoding="utf-8"), QUOTES)

    def test_propose_with_all_invalid_returns_error(self):
        txt, err = self.call_tool("memboard_propose", {"proposals": [{"title": "Something"}]})
        self.assertTrue(err)
        self.assertIn("No proposals saved", txt)

    # --- Handoffs & stdio loop ---

    def test_handoff_and_resume(self):
        txt, err = self.call_tool("memboard_resume")
        self.assertFalse(err)
        self.assertIn("No open handoffs found", txt)

        txt, err = self.call_tool("memboard_handoff", {"work": "My Shop", "text": "Goal: checkout.\nNext: webhook."})
        self.assertFalse(err, txt)
        self.assertIn("'my-shop'", txt)
        row = json.loads((self.memory / "handoffs" / "my-shop.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(row["author"], "claude-app")
        self.assertNotIn("folder", row)

        txt, err = self.call_tool("memboard_resume", {"work": "my-shop"})
        self.assertFalse(err)
        self.assertIn("by claude-app", txt)
        self.assertIn("Next: webhook.", txt)
        self.assertIn("verify before relying on it", txt)

        self.assertIn("my-shop — claude-app, today: Goal: checkout.", self.call_tool("memboard_resume")[0])
        txt, err = self.call_tool("memboard_resume", {"work": "other"})
        self.assertFalse(err)
        self.assertIn("No handoffs found for 'other'", txt)
        self.assertIn("my-shop", txt)

        txt, err = self.call_tool("memboard_start")
        self.assertFalse(err)
        self.assertIn("Open handoffs", txt)
        self.assertIn("my-shop — claude-app", txt)
        self.assertFalse((self.memory / "history" / "log.jsonl").exists())

    def test_close_handoff_via_connector(self):
        self.call_tool("memboard_handoff", {"work": "my-shop", "text": "Next: webhook."})
        txt, err = self.call_tool("memboard_handoff", {"work": "my-shop", "close": True, "note": "Shipped to prod."})
        self.assertFalse(err, txt)
        self.assertIn("marked closed", txt)
        self.assertNotIn("Open handoffs", self.call_tool("memboard_start")[0])
        self.assertIn("No open handoffs found", self.call_tool("memboard_resume")[0])
        txt, err = self.call_tool("memboard_resume", {"work": "my-shop"})
        self.assertFalse(err)
        self.assertIn("was marked closed", txt)
        self.assertIn("Shipped to prod.", txt)
        self.assertIn("Next: webhook.", txt)
        self.call_tool("memboard_handoff", {"work": "my-shop", "text": "Next: round two."})
        self.assertIn("my-shop — claude-app", self.call_tool("memboard_resume")[0])

    def test_invalid_handoff_arguments_rejected(self):
        self.assertTrue(self.call_tool("memboard_handoff", {"work": "!!", "text": "x"})[1])
        self.assertTrue(self.call_tool("memboard_handoff", {"work": "shop2", "text": "   "})[1])
        self.assertTrue(self.call_tool("memboard_handoff", {"work": "shop2", "text": "x" * 7000})[1])
        self.assertTrue(self.call_tool("memboard_handoff", {"work": "shop2"})[1])
        self.assertTrue(self.call_tool("memboard_handoff", {"work": "shop2", "close": True})[1])
        for args in ({}, {"text": "x"}, {"work": "shop2", "text": "x", "author": "other"}, {"work": "shop2", "close": "yes"}):
            self.assertEqual(self.err_code(self.request("tools/call", {"name": "memboard_handoff", "arguments": args})), -32602, args)
        self.assertEqual(self.err_code(self.request("tools/call", {"name": "memboard_resume", "arguments": {"count": 9}})), -32602)
        self.assertFalse((self.memory / "handoffs").exists())

    def test_owner_author_blocked_from_handoff(self):
        owner_srv = Server(self.memory, "owner")
        msg = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "memboard_handoff", "arguments": {"work": "shop", "text": "Next: x."}},
        }
        res = json.loads(owner_srv.handle(json.dumps(msg)))["result"]
        self.assertTrue(res["isError"])
        self.assertFalse((self.memory / "handoffs").exists())

    def test_serve_stdio_line_by_line(self):
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            "",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memboard_read", "arguments": {"page": "how-to-work"}}}),
            "{broken",
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
        ]
        stdin = io.StringIO("\n".join(lines) + "\n")
        stdout = io.StringIO()
        self.assertEqual(serve_stdio(self.memory, "claude-app", stdin=stdin, stdout=stdout), 0)
        replies = [json.loads(ln) for ln in stdout.getvalue().splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, None, 3])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(replies[1]["result"]["content"][0]["text"], HOW_TO_WORK)
        self.assertEqual(replies[2]["error"]["code"], -32700)
        self.assertEqual(replies[3]["result"], {})
        self.assertTrue(stdout.getvalue().endswith("\n"))

    def test_serve_stdio_skips_oversized_line(self):
        stdin = io.StringIO("x" * (connector.LINE_CAP + 10) + "\n" + json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}) + "\n")
        stdout = io.StringIO()
        serve_stdio(self.memory, "claude-app", stdin=stdin, stdout=stdout)
        replies = [json.loads(ln) for ln in stdout.getvalue().splitlines()]
        self.assertEqual(len(replies), 2)
        self.assertEqual(resp_code := replies[0]["error"]["code"], -32600)
        self.assertEqual(replies[1], {"jsonrpc": "2.0", "id": 9, "result": {}})


if __name__ == "__main__":
    unittest.main()

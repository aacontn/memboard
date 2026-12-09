"""Full test suite for `memboard.serve` matching all 27 tests in `test_servir.py`."""
import json
import os
import re
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from memboard import guard, handoff, proposals, serve, view

from .test_graph import sample_memory, write_file
from .test_view import make_proposal, save_proposal

NEW_NOTE = {
    "page": "fresh",
    "body": "# Fresh Page\n\nSample body.\n",
    "summary": "A test page",
    "why": "Requested by test",
}
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class TestServe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = sample_memory(self.root)
        write_file(self.memory / "MEMORY.md", "# How this memory works\n")
        write_file(self.memory / "log.md", "# Log\n")
        self.server = serve.create_server(self.memory, home=self.home, minutes=1)
        self.thread = threading.Thread(target=self.server.serve, daemon=True)
        self.thread.start()
        self.base = self.server.url.rstrip("/")

    def tearDown(self):
        self.server.close()
        self.thread.join(5)
        self.tmp.cleanup()

    def request(self, method, route, body=None, token=True, headers=None, raw=None):
        data = None
        if method == "POST":
            data = raw if raw is not None else json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(self.base + route, data=data, method=method)
        if method == "POST":
            req.add_header("Content-Type", "application/json")
            if token is True:
                req.add_header(serve.TOKEN_HEADER, self.server.token)
            elif token:
                req.add_header(serve.TOKEN_HEADER, token)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with _OPENER.open(req, timeout=20) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as err:
            try:
                return err.code, err.headers, err.read()
            finally:
                err.close()

    def post(self, route, body=None, **opts):
        code, _, raw = self.request("POST", route, body, **opts)
        return code, json.loads(raw.decode("utf-8"))

    def fresh_path(self) -> Path:
        return self.memory / "pages" / "fresh.md"

    # --- Read routes ---

    def test_root_html_carries_session_token_and_security_headers(self):
        code, hdrs, raw = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertTrue(hdrs["Content-Type"].startswith("text/html"))
        self.assertEqual(hdrs["Cache-Control"], "no-store")
        self.assertIsNone(hdrs.get("Access-Control-Allow-Origin"))
        doc = raw.decode("utf-8")
        self.assertTrue(doc.startswith("<!doctype html>"))
        self.assertIn(self.server.token, doc)

    def test_get_data_returns_fresh_json(self):
        code, hdrs, raw = self.request("GET", "/data")
        self.assertEqual(code, 200)
        self.assertTrue(hdrs["Content-Type"].startswith("application/json"))
        d = json.loads(raw.decode("utf-8"))
        self.assertEqual(d["live"], {"token": self.server.token})
        self.assertIn("a", [p["name"] for p in d["pages"]])

    def test_listens_only_on_loopback(self):
        self.assertTrue(self.server.url.startswith("http://127.0.0.1:"))
        self.assertEqual(self.server.url, "http://127.0.0.1:%d/" % self.server.port)

    def test_unknown_route_returns_404(self):
        self.assertEqual(self.request("GET", "/nothing")[0], 404)
        code, resp = self.post("/nothing", {})
        self.assertEqual(code, 404)
        self.assertFalse(resp["ok"])

    def test_get_from_foreign_host_rejected_with_403(self):
        code, _, _ = self.request("GET", "/", headers={"Host": "other.example:%d" % self.server.port})
        self.assertEqual(code, 403)

    # --- Write routes & security ---

    def test_note_creates_page_and_returns_fresh_data(self):
        code, resp = self.post("/note", NEW_NOTE)
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertTrue(self.fresh_path().is_file())
        self.assertIn("authors: [owner]", self.fresh_path().read_text(encoding="utf-8"))
        self.assertIn("fresh", [p["name"] for p in resp["data"]["pages"]])
        self.assertEqual(resp["data"]["live"], {"token": self.server.token})

    def test_same_origin_header_accepted(self):
        code, resp = self.post("/note", NEW_NOTE, headers={"Origin": self.base})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])

    def test_rejects_missing_token_wrong_origin_host_or_content_type(self):
        port = self.server.port
        cases = {
            "missing token": {"token": None},
            "bad token": {"token": "wrong-token"},
            "foreign origin": {"headers": {"Origin": "http://other.example"}},
            "other port origin": {"headers": {"Origin": "http://127.0.0.1:%d" % (port + 1)}},
            "foreign host": {"headers": {"Host": "other.example:%d" % port}},
            "wrong content type": {"headers": {"Content-Type": "text/plain"}},
        }
        for label, opts in cases.items():
            with self.subTest(label):
                code, resp = self.post("/note", NEW_NOTE, **opts)
                self.assertIn(code, (403, 415))
                self.assertFalse(resp["ok"])
                self.assertNotIn("data", resp)
                self.assertFalse(self.fresh_path().exists())
        self.assertFalse((self.memory / "history" / "log.jsonl").exists())

    def test_non_json_or_non_object_body_returns_400(self):
        code, resp = self.post("/note", raw=b"not json")
        self.assertEqual(code, 400)
        self.assertFalse(resp["ok"])
        code, _ = self.post("/note", raw=b"[1, 2]")
        self.assertEqual(code, 400)
        self.assertFalse(self.fresh_path().exists())

    def test_undo_reverts_created_page(self):
        _, created = self.post("/note", NEW_NOTE)
        entry_id = next(h["id"] for h in created["data"]["history"] if h.get("page") == "fresh")
        code, resp = self.post("/undo", {"id": entry_id})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertFalse(self.fresh_path().exists())

    def test_setting_updates_resets_and_validates(self):
        def val(d):
            return next(s["value"] for s in d["settings"] if s["key"] == "review.every_days")

        code, resp = self.post("/setting", {"key": "review.every_days", "value": 3})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertEqual(val(resp["data"]), 3)
        self.assertEqual(json.loads((self.memory / "settings.json").read_text(encoding="utf-8")),
                         {"review.every_days": 3})

        code, resp = self.post("/setting", {"key": "review.every_days", "reset": True})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertEqual(val(resp["data"]), 7)

        code, resp = self.post("/setting", {"key": "review.every_days", "value": "many"})
        self.assertEqual(code, 200)
        self.assertFalse(resp["ok"])

    def test_cli_only_command_setting_blocked_from_web(self):
        for payload in ({"key": "review.command", "value": "evil --now"}, {"key": "review.command", "reset": True}):
            code, resp = self.post("/setting", payload)
            self.assertEqual(code, 200)
            self.assertFalse(resp["ok"])
            self.assertIn("only be changed from the CLI", resp["message"])
        item = next(s for s in resp["data"]["settings"] if s["key"] == "review.command")
        self.assertEqual(item["value"], "")
        self.assertTrue(item["cli_only"])
        self.assertEqual(list(self.home.rglob("settings.json")), [])

    def test_extension_toggled_from_web(self):
        cfg = write_file(self.home / ".codex" / "config.toml", '[plugins."leaves@shop"]\nenabled = true\n')

        def leaves(d):
            return next(e for e in d["extensions"]["items"] if e["name"] == "leaves@shop")

        with mock.patch.dict(os.environ, {"CODEX_HOME": "", "CLAUDE_CONFIG_DIR": ""}):
            _, _, raw = self.request("GET", "/")
            self.assertIn(b"leaves@shop", raw)
            ext_id = leaves(view.data(self.memory, self.home))["id"]

            self.assertEqual(self.post("/extension", {"id": ext_id, "enable": False}, token=False)[0], 403)
            self.assertEqual(self.post("/extension", {"id": ext_id, "enable": "no"})[0], 400)
            self.assertIn("enabled = true", cfg.read_text(encoding="utf-8"))

            code, resp = self.post("/extension", {"id": ext_id, "enable": False})
            self.assertEqual(code, 200)
            self.assertTrue(resp["ok"], resp["message"])
            self.assertFalse(leaves(resp["data"])["enabled"])
            self.assertIn("enabled = false", cfg.read_text(encoding="utf-8"))

            code, resp = self.post("/extension", {"id": "codex:plugin:g:missing", "enable": True})
            self.assertEqual(code, 200)
            self.assertFalse(resp["ok"])

    def test_configured_owner_signs_web_notes(self):
        self.post("/setting", {"key": "owner", "value": "ana"})
        _, resp = self.post("/note", NEW_NOTE)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertIn("authors: [ana]", self.fresh_path().read_text(encoding="utf-8"))

    def test_proposal_accepted(self):
        save_proposal(self.memory, make_proposal())
        code, resp = self.post("/proposal", {"id": "20260101-100000-ab12", "action": "accept"})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        prop = next(p for p in resp["data"]["proposals"] if p["id"] == "20260101-100000-ab12")
        self.assertEqual(prop["status"], "accepted")

    def test_proposal_with_options_applies_chosen_option_and_custom_body(self):
        rec = proposals.receive(self.memory, [{
            "kind": "contradiction", "title": "Choose", "why": "Mismatch.",
            "conflicts": [{"page": "d", "says": "See e."}, {"page": "e", "says": "No links."}],
            "options": [
                {"title": "Keep d", "changes": [{"page": "e", "body": "# Title e\n\nSee d.\n"}]},
                {"title": "Keep e", "changes": [{"page": "d", "body": "# Title d\n\nNo links.\n"}]},
            ],
        }], "agent")
        pid = rec.saved[0].id
        code, resp = self.post("/proposal", {"id": pid, "action": "accept"})
        self.assertEqual(code, 200)
        self.assertFalse(resp["ok"])
        self.assertIn("multiple options", resp["message"])
        self.assertEqual(self.post("/proposal", {"id": pid, "action": "accept", "option": "two"})[0], 400)
        self.assertEqual(self.post("/proposal", {"id": pid, "action": "accept", "option": 2, "bodies": ["bad"]})[0], 400)

        code, resp = self.post("/proposal", {
            "id": pid, "action": "accept", "option": 2,
            "bodies": {"d": "# Title d\n\nNo links, edited manually.\n"},
        })
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertIn("edited manually", (self.memory / "pages" / "d.md").read_text(encoding="utf-8"))
        self.assertIn("No links.", (self.memory / "pages" / "e.md").read_text(encoding="utf-8"))
        prop = next(p for p in resp["data"]["proposals"] if p["id"] == pid)
        self.assertEqual(prop["status"], "accepted")
        self.assertEqual(prop["resolved"]["option"], "Keep e")
        self.assertEqual(len(prop["options"]), 2)
        self.assertEqual(prop["conflicts"][0], {"page": "d", "says": "See e."})

    def test_origin_import_saves_unread_source(self):
        code, resp = self.post("/origin", {"origin": "chatgpt", "text": "- Prefers concise replies\n"})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        cg = resp["data"]["cloud_imports"][0]
        self.assertEqual((cg["id"], cg["unread"], len(cg["files"])), ("chatgpt", 1, 1))
        self.assertTrue((self.memory / cg["files"][0]["path"]).is_file())
        self.assertFalse(self.post("/origin", {"origin": "unknown", "text": "x"})[1]["ok"])
        self.assertFalse(self.post("/origin", {"origin": "chatgpt"})[1]["ok"])
        self.assertEqual(self.post("/origin", {"text": "x"})[0], 400)

    def test_seen_clears_unseen_updates_count(self):
        self.assertTrue(guard.note(self.memory, "by-codex", "codex", "# By codex\n\nA fact.\n", summary="By codex").ok)
        d = json.loads(self.request("GET", "/data")[2].decode("utf-8"))
        self.assertEqual(d["updates"]["total"], 1)
        self.assertEqual(self.request("POST", "/seen", {}, token=False)[0], 403)
        code, resp = self.post("/seen", {})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertEqual(resp["data"]["updates"]["total"], 0)

    def test_close_handoff_from_web(self):
        self.assertTrue(handoff.leave(self.memory, "codex", "Next: webhook.", work="shop").ok)
        d = json.loads(self.request("GET", "/data")[2].decode("utf-8"))
        self.assertEqual([h["work"] for h in d["handoffs"]], ["shop"])
        self.assertEqual(self.request("POST", "/handoff", {"action": "close", "work": "shop"}, token=False)[0], 403)
        self.assertEqual(self.post("/handoff", {"action": "leave", "work": "shop"})[0], 400)
        self.assertEqual(self.post("/handoff", {"action": "close"})[0], 400)
        code, resp = self.post("/handoff", {"action": "close", "work": "shop"})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertEqual(resp["data"]["handoffs"], [])
        self.assertEqual(handoff.closure_of(self.memory, "shop")["author"], "owner")
        self.assertFalse(self.post("/handoff", {"action": "close", "work": "missing"})[1]["ok"])

    def test_write_profile_from_web(self):
        d = json.loads(self.request("GET", "/data")[2].decode("utf-8"))
        self.assertFalse(d["profile"]["exists"])
        self.assertEqual(len(d["profile"]["guide"]), 5)
        parts = {"Who they are": "Ana Soto, engineer.", "How they work": "Concise."}
        self.assertEqual(self.request("POST", "/profile", {"parts": parts}, token=False)[0], 403)
        self.assertEqual(self.post("/profile", {"parts": parts, "always_read": "yes"})[0], 400)
        self.assertFalse(self.post("/profile", {"parts": {}})[1]["ok"])
        code, resp = self.post("/profile", {"parts": parts})
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"], resp["message"])
        self.assertTrue(resp["data"]["profile"]["exists"])
        self.assertTrue(resp["data"]["profile"]["always_read"])
        self.assertEqual(resp["data"]["profile"]["summary"], "Ana Soto, engineer.")
        self.assertFalse(self.post("/profile", {"parts": {"Who they are": "Other."}})[1]["ok"])

    def test_get_provenance_and_path_traversal_block(self):
        guard.note(self.memory, "by-codex", "codex", "# By codex\n\nOne fact.\n", summary="By codex")
        code, hdrs, raw = self.request("GET", "/provenance?page=by-codex")
        self.assertEqual(code, 200)
        self.assertIn("script-src 'none'", hdrs["Content-Security-Policy"])
        out = json.loads(raw.decode("utf-8"))
        self.assertEqual(out["page"], "by-codex")
        self.assertEqual(list(out["by_author"]), ["codex"])
        self.assertTrue(out["spans"])
        self.assertEqual(self.request("GET", "/provenance?page=missing")[0], 404)
        self.assertIn(self.request("GET", "/provenance?page=../MEMORY")[0], (400, 404))
        self.assertIn(self.request("GET", "/provenance")[0], (400, 404))

    def test_get_search_returns_hits(self):
        code, _, raw = self.request("GET", "/search?q=ghost")
        self.assertEqual(code, 200)
        out = json.loads(raw.decode("utf-8"))
        self.assertTrue(out["ok"])
        self.assertEqual([h["page"] for h in out["results"]], ["a"])
        self.assertEqual(json.loads(self.request("GET", "/search?q=")[2].decode("utf-8"))["results"], [])
        self.assertEqual(self.request("GET", "/search?q=a", headers={"Host": "other.example"})[0], 403)

    def test_csp_nonce_is_unique_per_request(self):
        nonces = []
        for _ in range(2):
            _, hdrs, raw = self.request("GET", "/")
            policy = hdrs["Content-Security-Policy"]
            nonce = re.search(r"script-src 'nonce-([^']+)'", policy).group(1)
            self.assertIn("style-src 'nonce-%s'" % nonce, policy)
            self.assertNotIn("unsafe-inline", policy)
            self.assertIn('<script nonce="%s">' % nonce, raw.decode("utf-8"))
            nonces.append(nonce)
        self.assertNotEqual(nonces[0], nonces[1])

    def test_sync_from_web(self):
        self.assertEqual(self.post("/sync", {"action": "delete"})[0], 400)
        self.assertEqual(self.post("/sync", {"action": "connect"})[0], 400)
        if not shutil.which("git"):
            self.skipTest("git required")
        (self.root / "gitconfig").write_bytes(b"")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.root / "gitconfig"),
                                          "GIT_CONFIG_NOSYSTEM": "1"}):
            code, resp = self.post("/sync", {})
            self.assertEqual(code, 200)
            self.assertIn("not connected", resp["message"].lower())
            code, resp = self.post("/sync", {"action": "connect", "remote": str(self.root / "replica")})
            self.assertEqual(code, 200)
            self.assertTrue(resp["ok"], resp["message"])
            self.assertTrue(resp["data"]["sync"]["remote"])
            self.assertTrue(self.post("/sync", {"action": "now"})[1]["ok"])
            code, resp = self.post("/sync", {"action": "disconnect"})
            self.assertTrue(resp["ok"], resp["message"])
            self.assertFalse(resp["data"]["sync"]["remote"])

    def test_proposal_unknown_action_returns_400(self):
        save_proposal(self.memory, make_proposal())
        code, resp = self.post("/proposal", {"id": "20260101-100000-ab12", "action": "delete"})
        self.assertEqual(code, 400)
        self.assertFalse(resp["ok"])

    def test_close_stops_server_idempotently(self):
        self.server.close()
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.server.close()

    def test_close_before_serve_returns_immediately(self):
        other = serve.create_server(self.memory, home=self.home, minutes=1)
        other.close()
        other.serve()


if __name__ == "__main__":
    unittest.main()

"""Local web server on 127.0.0.1 for live editing and inspection of a Memboard memory.

Binds strictly to loopback with a per-session secret header token, strict Host/Origin/Sec-Fetch-Site
checks, per-response CSP nonces, and an idle timeout. Never calls remote APIs on its own unless the
user explicitly clicks sync.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from . import (
    config,
    extensions,
    guard,
    handoff,
    layout,
    origins,
    profile,
    proposals,
    provenance,
    search,
    sync,
    view,
)

HOST = "127.0.0.1"
MAX_BODY = 2 * 1024 * 1024
POLL_WAIT = 0.25
CONN_TIMEOUT = 10
TOKEN_HEADER = "X-Memboard-Token"


def csp_policy(nonce: Optional[str] = None) -> str:
    script_src = "'nonce-%s'" % nonce if nonce else "'self'"
    style_src = "'nonce-%s'" % nonce if nonce else "'self'"
    return (
        "default-src 'none'; "
        "script-src %s; "
        "style-src %s; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "font-src 'none'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; "
        "form-action 'none'"
    ) % (script_src, style_src)


class _HTTP(HTTPServer):
    allow_reuse_address = os.name != "nt"


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _clean_opt(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip()
    return s if s else None


class Server:
    """Loopback HTTP server serving `view.generate` and live POST actions."""

    def __init__(self, memory: Path, home: Optional[Path] = None, port: int = 0, minutes: int = 30) -> None:
        self.memory = Path(memory)
        self.home = Path(home) if home is not None else Path.home()
        self.minutes = max(1, int(minutes))
        self.token = secrets.token_urlsafe(24)
        self._stop = threading.Event()
        self._touch_lock = threading.Lock()
        self._last_touch = time.monotonic()

        outer = self

        class _Handler(BaseHTTPRequestHandler):
            timeout = CONN_TIMEOUT

            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
                return

            def _send(self, code: int, body: bytes, ctype: str, nonce: Optional[str] = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                if nonce is not None:
                    self.send_header("Content-Security-Policy", csp_policy(nonce))
                elif ctype.startswith("application/json"):
                    self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'none'")
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, payload: Any) -> None:
                self._send(code, _json_bytes(payload), "application/json; charset=utf-8")

            def _valid_host(self) -> bool:
                host = (self.headers.get("Host") or "").strip().lower()
                expected = "%s:%d" % (HOST, outer.port)
                expected_lh = "localhost:%d" % outer.port
                return host in (expected, expected_lh)

            def _valid_origin(self) -> bool:
                origin = (self.headers.get("Origin") or "").strip().lower()
                if origin:
                    allowed = ("http://%s:%d" % (HOST, outer.port), "http://localhost:%d" % outer.port)
                    if origin not in allowed:
                        return False
                sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if sec_site and sec_site not in ("same-origin", "same-site", "none"):
                    return False
                return True

            def _read_json_body(self) -> Tuple[Optional[dict], Optional[Tuple[int, str]]]:
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    return None, (415, "Content-Type must be application/json.")
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    return None, (400, "Invalid Content-Length header.")
                if length <= 0 or length > MAX_BODY:
                    return None, (413 if length > MAX_BODY else 400, "Request body out of allowed size bounds.")
                raw = self.rfile.read(length)
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return None, (400, "Invalid JSON payload.")
                if not isinstance(parsed, dict):
                    return None, (400, "JSON payload must be an object.")
                return parsed, None

            def do_GET(self) -> None:  # noqa: N802
                outer._touch()
                if not self._valid_host():
                    self._send_json(403, {"ok": False, "message": "Forbidden Host header."})
                    return
                parsed = urlparse(self.path)
                route = parsed.path
                if route == "/":
                    nonce = secrets.token_urlsafe(16)
                    page_html = view.generate(outer.memory, home=outer.home, live=outer._live_meta(), nonce=nonce)
                    self._send(200, page_html.encode("utf-8"), "text/html; charset=utf-8", nonce=nonce)
                    return
                if route == "/data":
                    self._send_json(200, outer._data())
                    return
                if route == "/provenance":
                    qs = parse_qs(parsed.query)
                    name = (qs.get("page") or [""])[0].strip()
                    if not name or "/" in name or "\\" in name or ".." in name:
                        self._send_json(400, {"ok": False, "message": "Invalid page name."})
                        return
                    pfile = layout.pages_dir(outer.memory) / (name + ".md")
                    if not pfile.is_file():
                        self._send_json(404, {"ok": False, "message": "Page '%s' does not exist." % name})
                        return
                    info = provenance.page_summary(outer.memory, name)
                    self._send_json(200, {"ok": True, "page": name, **info})
                    return
                if route == "/search":
                    qs = parse_qs(parsed.query)
                    query = (qs.get("q") or [""])[0].strip()
                    if not query:
                        self._send_json(200, {"ok": True, "results": []})
                        return
                    hits = search.search(outer.memory, query, limit=15, home=outer.home)
                    rows = [
                        {
                            "page": h.page,
                            "title": h.title,
                            "summary": h.summary,
                            "snippet": h.snippet,
                            "current": h.current,
                        }
                        for h in hits
                    ]
                    self._send_json(200, {"ok": True, "results": rows})
                    return
                self._send_json(404, {"ok": False, "message": "Not found."})

            def do_POST(self) -> None:  # noqa: N802
                outer._touch()
                if not self._valid_host() or not self._valid_origin():
                    self._send_json(403, {"ok": False, "message": "Forbidden origin or host."})
                    return
                got_tok = (self.headers.get(TOKEN_HEADER) or "").strip()
                if not got_tok or not secrets.compare_digest(got_tok, outer.token):
                    self._send_json(403, {"ok": False, "message": "Invalid session token."})
                    return
                body, err = self._read_json_body()
                if err is not None:
                    code, msg = err
                    self._send_json(code, {"ok": False, "message": msg})
                    return
                assert body is not None
                route = urlparse(self.path).path
                handler = outer._post_routes().get(route)
                if handler is None:
                    self._send_json(404, {"ok": False, "message": "Unknown route."})
                    return
                ok, payload_err = handler(body)
                if payload_err is not None and isinstance(ok, int) and not isinstance(ok, bool):
                    self._send_json(ok, {"ok": False, "message": payload_err})
                    return
                self._send_json(200, {"ok": bool(ok), "message": payload_err, "data": outer._data()})

        self._httpd = _HTTP((HOST, int(port)), _Handler)
        self._httpd.timeout = POLL_WAIT
        self.port = int(self._httpd.server_address[1])
        self.url = "http://%s:%d/" % (HOST, self.port)

    def _live_meta(self) -> dict:
        return {"token": self.token}

    def _data(self) -> dict:
        return view.data(self.memory, home=self.home, live=self._live_meta())

    def _owner(self) -> str:
        return str(config.get(self.memory, "owner", self.home))

    def _touch(self) -> None:
        with self._touch_lock:
            self._last_touch = time.monotonic()

    def _idle_expired(self) -> bool:
        with self._touch_lock:
            return (time.monotonic() - self._last_touch) >= self.minutes * 60

    def _handle_note(self, body: dict) -> Tuple[bool, str]:
        page = _clean_opt(body.get("page")) or ""
        if not page:
            return False, "Missing page name."
        content = body.get("body")
        append_text = body.get("append")
        if not isinstance(content, str) and not isinstance(append_text, str):
            return False, "Provide `body` or `append` text."
        locs = body.get("locations")
        loc_list = [str(x).strip() for x in locs if str(x).strip()] if isinstance(locs, list) else None
        res = guard.note(
            self.memory,
            page,
            self._owner(),
            body=content if isinstance(content, str) else None,
            append=append_text if isinstance(append_text, str) else None,
            summary=body.get("summary") if isinstance(body.get("summary"), str) else None,
            locations=loc_list,
            section=_clean_opt(body.get("section")),
            superseded_by=_clean_opt(body.get("superseded_by")),
            why=_clean_opt(body.get("why")) or "",
        )
        return res.ok, res.message

    def _handle_undo(self, body: dict) -> Tuple[bool, str]:
        entry_id = _clean_opt(body.get("id"))
        res = guard.undo(self.memory, entry_id, self._owner())
        return res.ok, res.message

    def _handle_collect(self, body: dict) -> Tuple[bool, str]:  # noqa: ARG002
        res = guard.collect(self.memory, self._owner())
        return res.ok, res.message

    def _handle_proposal(self, body: dict) -> Tuple[bool, str]:
        pid = _clean_opt(body.get("id")) or ""
        action = (_clean_opt(body.get("action")) or "").lower()
        if not pid:
            return False, "Missing proposal ID."
        if action in ("accept", "aceptar"):
            opt = body.get("option")
            if opt is not None:
                if isinstance(opt, bool) or not isinstance(opt, int):
                    return 400, "Invalid option index."
            bodies = body.get("bodies")
            if bodies is not None and not isinstance(bodies, dict):
                return 400, "`bodies` must be an object mapping page names to text."
            bases = body.get("bases")
            if bases is not None and not isinstance(bases, dict):
                return 400, "`bases` must be an object mapping page names to text."
            res = proposals.accept(self.memory, pid, self._owner(), option=opt, bodies=bodies, bases=bases)
            return res.ok, res.message
        if action in ("reject", "rechazar"):
            note = body.get("note") if isinstance(body.get("note"), str) else ""
            res = proposals.reject(self.memory, pid, self._owner(), note=note)
            return res.ok, res.message
        return 400, "Action must be `accept` or `reject`."

    def _handle_setting(self, body: dict) -> Tuple[bool, str]:
        key = _clean_opt(body.get("key")) or ""
        if not key:
            return False, "Missing setting key."
        if body.get("reset"):
            return config.reset_value(self.memory, key, home=self.home, from_web=True)
        if "value" not in body:
            return False, "Missing `value`."
        return config.set_value(self.memory, key, body["value"], home=self.home, from_web=True)

    def _handle_extension(self, body: dict) -> Tuple[Any, str]:
        ext_id = _clean_opt(body.get("id")) or ""
        if not ext_id or "enable" not in body or not isinstance(body["enable"], bool):
            return 400, "Provide extension `id` and boolean `enable`."
        return extensions.toggle(ext_id, body["enable"], home=self.home)

    def _handle_origin(self, body: dict) -> Tuple[Any, str]:
        origin = _clean_opt(body.get("origin")) or ""
        if not origin:
            return 400, "Missing `origin`."
        text = body.get("text") if isinstance(body.get("text"), str) else ""
        res = origins.import_origin(self.memory, origin, text, self._owner())
        return res.ok, res.message

    def _handle_seen(self, body: dict) -> Tuple[Any, str]:  # noqa: ARG002
        return provenance.mark_seen(self.memory, self._owner())

    def _handle_sync(self, body: dict) -> Tuple[Any, str]:
        action = (_clean_opt(body.get("action")) or "now").lower()
        if action == "now":
            res = sync.sync(self.memory, self._owner())
            return res.ok, res.message
        if action == "connect":
            remote = _clean_opt(body.get("remote")) or ""
            if not remote:
                return 400, "Missing `remote`."
            res = sync.connect(self.memory, remote)
            return res.ok, res.message
        if action == "disconnect":
            res = sync.disconnect(self.memory)
            return res.ok, res.message
        return 400, "Unknown sync action."

    def _handle_handoff(self, body: dict) -> Tuple[Any, str]:
        action = (_clean_opt(body.get("action")) or "").lower()
        if action != "close":
            return 400, "Only `close` is supported from the web UI."
        work = _clean_opt(body.get("work")) or ""
        if not work:
            return 400, "Missing `work` name."
        note = body.get("note") if isinstance(body.get("note"), str) else None
        res = handoff.close(self.memory, self._owner(), work, note=note)
        return res.ok, res.message

    def _handle_profile(self, body: dict) -> Tuple[Any, str]:
        parts = body.get("parts")
        if parts is not None and not isinstance(parts, dict):
            return 400, "`parts` must be an object."
        always_read = body.get("always_read", True)
        if not isinstance(always_read, bool):
            return 400, "`always_read` must be a boolean."
        return profile.write_profile(self.memory, self._owner(), parts, always_read=always_read)

    def _post_routes(self) -> Dict[str, Callable[[dict], Tuple[bool, str]]]:
        return {
            "/note": self._handle_note,
            "/undo": self._handle_undo,
            "/collect": self._handle_collect,
            "/proposal": self._handle_proposal,
            "/setting": self._handle_setting,
            "/extension": self._handle_extension,
            "/origin": self._handle_origin,
            "/seen": self._handle_seen,
            "/sync": self._handle_sync,
            "/handoff": self._handle_handoff,
            "/profile": self._handle_profile,
        }

    def serve(self) -> None:
        try:
            while not self._stop.is_set() and not self._idle_expired():
                self._httpd.handle_request()
        finally:
            self.close()

    def close(self) -> None:
        self._stop.set()
        try:
            self._httpd.server_close()
        except OSError:
            pass


def create_server(memory: Path, home: Optional[Path] = None, port: int = 0, minutes: int = 30) -> Server:
    return Server(memory, home=home, port=port, minutes=minutes)

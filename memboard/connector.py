"""Stdio JSON-RPC 2.0 MCP server exposing Memboard tools to desktop & IDE agents.

Tools exposed:
- `memboard_start`
- `memboard_search`
- `memboard_read`
- `memboard_note`
- `memboard_propose`
- `memboard_undo`
- `memboard_resume`
- `memboard_handoff`

Every output passes through the secret redactor, and writes go through `gate.py` / `proposals.py`.
"""
from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO, Tuple

from . import __version__ as VERSION
from . import gate, guard, handoff, layout, proposals
from . import page as pg
from . import search as _search
from .redact import redact

VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LINE_CAP = 2 * 1024 * 1024
TEXT_CAP = 1024 * 1024
HANDOFF_LIMIT = 6
NAME_CAP = 80

INVALID_JSON = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = (
    "This is the owner's shared Memboard memory. Always start each conversation with `memboard_start` once "
    "before working. Search with `memboard_search` before answering or writing. When uncertain or touching "
    "`Always read` pages, use `memboard_propose`."
)

ON_START_INTRO = (
    "This is the owner's shared memory accessed via MCP tools: where `MEMORY.md` mentions CLI subcommands, "
    "use `memboard_search`, `memboard_read`, `memboard_note`, `memboard_propose`, `memboard_undo`, "
    "`memboard_resume`, and `memboard_handoff`. Your author signature is injected automatically."
)

TOO_LARGE = "Message exceeds the 2 MB line limit."

_TYPE_NAMES = {
    "string": "a string",
    "integer": "an integer",
    "boolean": "a boolean",
    "array": "a list",
    "object": "an object",
}


class BadArguments(Exception):
    """Raised when tool arguments violate the declared JSON schema."""


@dataclass
class _Tool:
    name: str
    description: str
    schema: Dict[str, Any]
    handler: Callable[[Dict[str, Any]], Tuple[str, bool]]


def _log_err(text: str) -> None:
    try:
        sys.stderr.write("memboard: %s\n" % text)
        sys.stderr.flush()
    except Exception:
        pass


def _short(text: str) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= NAME_CAP else flat[:NAME_CAP] + "…"


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None


def _parse_date(val: Any) -> date:
    try:
        return date.fromisoformat(str(val).strip())
    except ValueError:
        raise BadArguments("`as_of` must be an ISO date YYYY-MM-DD, e.g. 2026-03-01.")


def _section_block(title: str, text: str) -> str:
    return "===== %s =====\n\n%s" % (title, text.strip("\n"))


def _tool_result(text: str, is_error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def _json_line(msg: Dict[str, Any]) -> str:
    return json.dumps(msg, ensure_ascii=False, separators=(",", ":"))


def _response(req_id: Any, result: Dict[str, Any]) -> str:
    return _json_line({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id: Any, code: int, message: str) -> str:
    return _json_line({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _valid_id(req_id: Any) -> bool:
    return isinstance(req_id, str) or (isinstance(req_id, int) and not isinstance(req_id, bool))


def _matches_type(val: Any, typ: str) -> bool:
    if typ == "string":
        return isinstance(val, str)
    if typ == "integer":
        return isinstance(val, int) and not isinstance(val, bool)
    if typ == "boolean":
        return isinstance(val, bool)
    if typ == "array":
        return isinstance(val, list)
    if typ == "object":
        return isinstance(val, dict)
    return True


def _validate_args(tool: _Tool, args: Any) -> Dict[str, Any]:
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise BadArguments("Arguments to %s must be a JSON object." % tool.name)
    props = tool.schema.get("properties", {})
    for k in args:
        if k not in props:
            allowed = ", ".join(props) or "none"
            raise BadArguments("%s does not accept `%s`. Allowed: %s." % (tool.name, _short(k), allowed))
    cleaned = {k: v for k, v in args.items() if v is not None}
    for req in tool.schema.get("required", []):
        if req not in cleaned:
            raise BadArguments("%s requires `%s`." % (tool.name, req))
    for k, v in cleaned.items():
        rule = props[k]
        typ = rule.get("type", "")
        if not _matches_type(v, typ):
            raise BadArguments("`%s` must be %s." % (k, _TYPE_NAMES.get(typ, typ)))
        if typ == "integer":
            lo, hi = rule.get("minimum"), rule.get("maximum")
            if (lo is not None and v < lo) or (hi is not None and v > hi):
                raise BadArguments("`%s` must be between %s and %s." % (k, lo, hi))
        if typ == "array":
            item_type = rule.get("items", {}).get("type", "")
            if any(not _matches_type(elem, item_type) for elem in v):
                raise BadArguments("Each item in `%s` must be %s." % (k, _TYPE_NAMES.get(item_type, item_type)))
            min_items = rule.get("minItems")
            if min_items is not None and len(v) < min_items:
                raise BadArguments("`%s` must have at least %d item(s)." % (k, min_items))
    return cleaned


class Server:
    """Line-oriented JSON-RPC 2.0 handler for Memboard MCP calls."""

    def __init__(self, memory: Path, author: str, home: Optional[Path] = None):
        self.memory = Path(memory)
        self.author = author
        self.home = home
        self.tools: Dict[str, _Tool] = {t.name: t for t in self._build_tools()}

    def handle(self, line: Optional[str]) -> Optional[str]:
        try:
            return self._dispatch(line)
        except Exception as err:
            _log_err("internal failure (%s)" % type(err).__name__)
            return _error(None, INTERNAL_ERROR, "Internal MCP server error.")

    def _dispatch(self, line: Optional[str]) -> Optional[str]:
        if line is None:
            return None
        if isinstance(line, bytes):
            line = line.decode("utf-8", errors="replace")
        if len(line) > LINE_CAP or len(line.encode("utf-8")) > LINE_CAP:
            return _error(None, INVALID_REQUEST, TOO_LARGE)
        if not line.strip():
            return None
        try:
            msg = json.loads(line)
        except ValueError:
            return _error(None, INVALID_JSON, "Invalid JSON payload.")
        if isinstance(msg, list):
            return _error(None, INVALID_REQUEST, "Batch requests unsupported; send one message per line.")
        if not isinstance(msg, dict):
            return _error(None, INVALID_REQUEST, "Message must be a JSON-RPC 2.0 object.")

        method = msg.get("method")
        has_id = "id" in msg
        if not has_id and isinstance(method, str):
            return None
        if method is None and has_id and ("result" in msg or "error" in msg):
            return None
        req_id = msg.get("id")
        if not _valid_id(req_id):
            return _error(None, INVALID_REQUEST, "Request requires a string or integer `id`.")
        if msg.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(req_id, INVALID_REQUEST, "Missing `\"jsonrpc\": \"2.0\"` or string `method`.")

        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(req_id, INVALID_PARAMS, "`params` must be an object.")
        handlers = {
            "initialize": self._initialize,
            "ping": self._ping,
            "tools/list": self._list_tools,
            "tools/call": self._call_tool,
        }
        fn = handlers.get(method)
        if fn is None:
            return _error(req_id, METHOD_NOT_FOUND, "Unknown method '%s'." % _short(method))
        try:
            return _response(req_id, fn(params))
        except BadArguments as err:
            return _error(req_id, INVALID_PARAMS, str(err))

    def _initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        requested = params.get("protocolVersion")
        ver = requested if isinstance(requested, str) and requested in VERSIONS else VERSIONS[0]
        return {
            "protocolVersion": ver,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "memboard", "version": VERSION},
            "instructions": INSTRUCTIONS,
        }

    def _ping(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    def _list_tools(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "tools": [
                {"name": t.name, "description": t.description, "inputSchema": t.schema}
                for t in self.tools.values()
            ]
        }

    def _call_tool(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise BadArguments("Missing tool `name`.")
        tool = self.tools.get(name)
        if tool is None:
            raise BadArguments("Unknown tool '%s'. Available: %s." % (_short(name), ", ".join(self.tools)))
        args = _validate_args(tool, params.get("arguments"))
        try:
            text, is_err = tool.handler(args)
        except BadArguments:
            raise
        except Exception as err:
            _log_err("tool %s failed (%s)" % (name, type(err).__name__))
            return _tool_result(
                "Error executing %s. Inspect the target page with `memboard_read` before retrying." % name, True
            )
        return _tool_result(text, is_err)

    # --- Tool definitions ---

    def _build_tools(self) -> List[_Tool]:
        str_schema = {"type": "string"}
        return [
            _Tool(
                "memboard_start",
                "Call once at the start of every conversation. Returns `MEMORY.md` rules, `index.md`, all "
                "`Always read` pages, optional working-folder context, and open work handoffs.",
                {
                    "type": "object",
                    "properties": {
                        "folder": dict(str_schema, description="Optional working directory path to load folder context."),
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                self._start,
            ),
            _Tool(
                "memboard_search",
                "Search memory pages by keyword prefix or semantic index. Always search before answering or writing.",
                {
                    "type": "object",
                    "properties": {
                        "query": dict(str_schema, description="Search keywords, e.g. 'quotes email'."),
                        "limit": {
                            "type": "integer", "minimum": 1, "maximum": 20, "default": 8,
                            "description": "Maximum results to return (1-20, default 8).",
                        },
                        "as_of": dict(str_schema, description="Optional YYYY-MM-DD date to search historical state."),
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                self._search,
            ),
            _Tool(
                "memboard_read",
                "Read the full Markdown contents of a memory page by slug (without `.md`).",
                {
                    "type": "object",
                    "properties": {
                        "page": dict(str_schema, description="Page slug, e.g. `how-to-work`."),
                        "as_of": dict(str_schema, description="Optional YYYY-MM-DD date to read historical snapshot."),
                    },
                    "required": ["page"],
                    "additionalProperties": False,
                },
                self._read,
            ),
            _Tool(
                "memboard_note",
                "Write or update a memory page safely through the agent gate. Secrets are redacted and every change "
                "records full undo history. `Always read` pages automatically queue a proposal for owner review.",
                {
                    "type": "object",
                    "properties": {
                        "page": dict(str_schema, description="Lowercase ASCII hyphenated slug, e.g. `how-to-work`."),
                        "text": dict(str_schema, description="Full Markdown body (with `# Title`, no YAML header), or appended text when `append` is true."),
                        "append": {"type": "boolean", "default": False, "description": "Set true to append `text` to the end of an existing page."},
                        "summary": dict(str_schema, description="One-line page summary (required for new pages)."),
                        "section": dict(str_schema, description="Index section title for this page."),
                        "why": dict(str_schema, description="Brief explanation of what changed."),
                        "requested": {"type": "boolean", "default": False, "description": "True if explicitly requested by the owner."},
                        "superseded_by": dict(str_schema, description="Replacement page slug if retiring this page; empty string clears it."),
                        "locations": {"type": "array", "items": str_schema, "description": "Folders or URLs described by this page."},
                        "aliases": {"type": "array", "items": str_schema, "description": "Alternate names or nicknames for search."},
                        "replace": dict(str_schema, description="Snippet of an existing line to retire into `## Before`."),
                        "with_line": dict(str_schema, description="Replacement line paired with `replace`."),
                        "until": dict(str_schema, description="YYYY-MM-DD end date for the retired line (default today)."),
                    },
                    "required": ["page"],
                    "additionalProperties": False,
                },
                self._note,
            ),
            _Tool(
                "memboard_propose",
                "Queue human-reviewed proposals when merging duplicates, resolving contradictions, or proposing "
                "`Always read` edits. Proposals never modify pages until the owner accepts them.",
                {
                    "type": "object",
                    "properties": {
                        "proposals": {
                            "type": "array",
                            "minItems": 1,
                            "description": "List of concrete proposals.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "kind": {"type": "string", "enum": list(proposals.KINDS)},
                                    "title": dict(str_schema, description="One-line proposal summary."),
                                    "why": dict(str_schema, description="Evidence-based explanation."),
                                    "pages": {"type": "array", "items": str_schema},
                                    "changes": {"type": "array", "items": {"type": "object"}},
                                    "options": {"type": "array", "items": {"type": "object"}},
                                },
                                "required": ["title", "why"],
                            },
                        },
                    },
                    "required": ["proposals"],
                    "additionalProperties": False,
                },
                self._propose,
            ),
            _Tool(
                "memboard_undo",
                "Undo an earlier write by history entry ID (returned by `memboard_note`).",
                {
                    "type": "object",
                    "properties": {"id": dict(str_schema, description="History entry ID, e.g. 20261206-103000-ab12.")},
                    "required": ["id"],
                    "additionalProperties": False,
                },
                self._undo,
            ),
            _Tool(
                "memboard_resume",
                "Read latest handoff(s) for an ongoing work, or list all open works when `work` is omitted.",
                {
                    "type": "object",
                    "properties": {
                        "work": dict(str_schema, description="Work slug, e.g. `my-app`."),
                        "count": {"type": "integer", "minimum": 1, "maximum": 5, "default": 1},
                    },
                    "required": [],
                    "additionalProperties": False,
                },
                self._resume,
            ),
            _Tool(
                "memboard_handoff",
                "Record a short task handoff before finishing or close a completed work without altering memory pages.",
                {
                    "type": "object",
                    "properties": {
                        "work": dict(str_schema, description="Work slug, e.g. `my-app`."),
                        "text": dict(str_schema, description="Concise Goal / Done / Next / Watch / Files summary (max %d chars)." % handoff.MAX_CHARS),
                        "close": {"type": "boolean", "default": False, "description": "True to mark the work closed."},
                        "note": dict(str_schema, description="Optional one-line note when closing a work."),
                    },
                    "required": ["work"],
                    "additionalProperties": False,
                },
                self._handoff,
            ),
        ]

    def _check_mem(self) -> Optional[str]:
        return guard.check_memory(self.memory)

    def _start(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        err = self._check_mem()
        if err:
            return err, True
        rules_file = layout.rules_path(self.memory)
        idx_file = layout.index_path(self.memory)
        pdir = layout.pages_dir(self.memory)
        parts = [ON_START_INTRO, _section_block(rules_file.name, _read_text(rules_file) or "")]
        idx_raw = _read_text(idx_file)
        parts.append(_section_block(idx_file.name, idx_raw if idx_raw is not None else "Index not created yet."))

        idx = pg.read_index(self.memory)
        always_names: List[str] = []
        for title, _ in idx.sections:
            if pg.is_always_read(title):
                for n in idx.names(title):
                    if n not in always_names:
                        always_names.append(n)
        if not always_names:
            parts.append("Index currently has no pages under '%s'." % pg.ALWAYS_READ)
        for name in always_names:
            label = "%s/%s.md (%s)" % (pdir.name, name, pg.ALWAYS_READ)
            txt = _read_text(pdir / (name + ".md")) if pg.valid_name(name) else None
            parts.append(_section_block(label, txt if txt is not None else "Listed in index, but file does not exist."))

        folder = str(args.get("folder") or "").strip()
        if folder:
            try:
                from . import context
                ctx = context.build(self.memory, folder=Path(folder).expanduser(), home=self.home)
                if ctx.text:
                    parts.append(_section_block("Context for %s" % folder, ctx.text))
            except Exception:
                pass
        open_works = handoff.works(self.memory)[:HANDOFF_LIMIT]
        if open_works:
            parts.append(_section_block(
                "Open handoffs",
                "Latest handoff per work (call `memboard_resume` to inspect):\n\n"
                + "\n".join("- " + handoff.format_one_line(w) for w in open_works),
            ))
        return redact("\n\n".join(parts))[0], False

    def _search(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        err = self._check_mem()
        if err:
            return err, True
        q = args["query"]
        if args.get("as_of"):
            from . import when
            d = _parse_date(args["as_of"])
            hits = when.search_as_of(self.memory, q, d, args.get("limit", 8))
            return redact(when.format_search_as_of(q, d, hits))[0], False
        hits = _search.search(self.memory, q, args.get("limit", 8), home=self.home)
        if not hits:
            return "No matches found for '%s'. Try broader terms or call `memboard_start` to inspect the index." % _short(q), False
        label = "1 matching page" if len(hits) == 1 else "%d matching pages" % len(hits)
        lines = ["%s for '%s' (open with `memboard_read`):" % (label, _short(q)), ""]
        for h in hits:
            row = "- %s — %s: %s" % (h.page, h.title, h.summary)
            if h.snippet and h.snippet != h.summary:
                row += "\n  %s" % h.snippet
            lines.append(row)
        return redact("\n".join(lines))[0], False

    def _read(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        err = self._check_mem()
        if err:
            return err, True
        name = args["page"].strip()
        if name.endswith(".md"):
            name = name[:-3]
        if not pg.valid_name(name):
            return (
                "Invalid page slug '%s': use lowercase ASCII letters, digits, and hyphens (e.g. `how-to-work`). "
                "Search with `memboard_search`." % _short(name),
                True,
            )
        if args.get("as_of"):
            from . import when
            d = _parse_date(args["as_of"])
            snap = when.as_of(self.memory, name, d)
            return redact(when.format_as_of(name, d, snap))[0], snap is None
        fpath = layout.pages_dir(self.memory) / (name + ".md")
        text = _read_text(fpath)
        if text is None:
            return "Page '%s' not found. Try `memboard_search` or inspect the index via `memboard_start`." % name, True
        return redact(text)[0], False

    def _note(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        text = args.get("text")
        if text is not None and len(text.encode("utf-8")) > TEXT_CAP:
            raise BadArguments("`text` exceeds the 1 MB page size limit; split into multiple pages.")
        append_flag = bool(args.get("append", False))
        if append_flag and text is None:
            return "`append=true` requires `text` to append.", True
        replace = args.get("replace")
        if args.get("with_line") is not None and replace is None:
            return "`with_line` requires `replace`.", True
        if replace is not None and (text is not None or append_flag):
            return "`replace` cannot be combined with `text` or `append`.", True
        res = gate.note(
            self.memory,
            args["page"],
            self.author,
            body=None if append_flag else text,
            append=text if append_flag else None,
            summary=args.get("summary"),
            locations=args.get("locations"),
            section=args.get("section"),
            superseded_by=args.get("superseded_by"),
            why=args.get("why", ""),
            requested=bool(args.get("requested", False)),
            replace=replace,
            with_line=args.get("with_line"),
            until=args.get("until"),
            aliases=args.get("aliases"),
            home=self.home,
        )
        lines = [res.message]
        entry_id = getattr(res, "id", None)
        if entry_id:
            lines.append("History ID (for undo): %s" % entry_id)
        warnings = list(getattr(res, "warnings", None) or [])
        if warnings:
            lines += ["", "Warnings:"] + ["- %s" % w for w in warnings]
        return "\n".join(lines), not res.ok

    def _propose(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        received = proposals.receive(self.memory, args["proposals"], self.author)
        saved, discarded = received.saved, received.discarded
        lines: List[str] = []
        if len(saved) == 1:
            lines.append("Saved 1 proposal for owner review:")
        elif saved:
            lines.append("Saved %d proposals for owner review:" % len(saved))
        else:
            lines.append("No proposals saved.")
        lines += ["- %s · %s" % (p.id, p.title) for p in saved]
        if discarded:
            lines += ["", "Rejected:"] + ["- %s" % r for r in discarded]
        return "\n".join(lines), not saved

    def _undo(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        entry_id = args["id"].strip()
        if not entry_id:
            return "Missing history entry ID.", True
        res = gate.undo(self.memory, entry_id, self.author, home=self.home)
        lines = [res.message]
        warnings = list(getattr(res, "warnings", None) or [])
        if warnings:
            lines += ["", "Warnings:"] + ["- %s" % w for w in warnings]
        return "\n".join(lines), not res.ok

    def _resume(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        err = self._check_mem()
        if err:
            return err, True
        all_works = handoff.works(self.memory)
        requested = (args.get("work") or "").strip()
        if not requested:
            if not all_works:
                return "No open handoffs found.", False
            lines = ["Open works (newest first; call `memboard_resume` with `work` to read):", ""]
            lines += ["- " + handoff.format_one_line(w) for w in all_works[:HANDOFF_LIMIT * 2]]
            return redact("\n".join(lines))[0], False
        work = handoff.slug_of(requested)
        if work is None:
            return "Invalid work name '%s': use lowercase ASCII letters, digits, and hyphens." % _short(requested), True
        entries = handoff.for_work(self.memory, work, args.get("count", 1))
        if not entries:
            others = ", ".join(str(w["work"]) for w in all_works[:HANDOFF_LIMIT * 2])
            return "No handoffs found for '%s'.%s" % (work, " Available: %s." % others if others else ""), False
        closed = handoff.closure_of(self.memory, work)
        prefix = handoff.format_closure(closed) + " Previous handoff:\n\n" if closed else ""
        return redact(prefix + "\n\n---\n\n".join(handoff.format_handoff(e) for e in entries))[0], False

    def _handoff(self, args: Dict[str, Any]) -> Tuple[str, bool]:
        requested = args["work"].strip()
        work = handoff.slug_of(requested)
        if work is None:
            return "Invalid work name '%s': use lowercase ASCII letters, digits, and hyphens." % _short(requested), True
        err = gate.check_author(self.memory, self.author, home=self.home)
        if err:
            return err, True
        if args.get("close") is True:
            res = handoff.close(self.memory, self.author, work, args.get("note"))
            return res.message, not res.ok
        res = handoff.leave(self.memory, self.author, args.get("text"), work=work)
        return res.message, not res.ok


# --- Stdio transport loop ---

def _discard_rest(stream: TextIO) -> None:
    while True:
        chunk = stream.readline(LINE_CAP)
        if not chunk or chunk.endswith("\n"):
            return


def _utf8_stream(stream: TextIO, **opts: Any) -> TextIO:
    try:
        stream.reconfigure(encoding="utf-8", errors="replace", **opts)  # type: ignore[attr-defined]
    except Exception:
        pass
    return stream


def serve_stdio(memory: Path, author: str, stdin: Optional[TextIO] = None,
                stdout: Optional[TextIO] = None, home: Optional[Path] = None) -> int:
    own_out = stdout is None
    if stdin is None:
        stdin = _utf8_stream(sys.stdin)
    if stdout is None:
        stdout = _utf8_stream(sys.stdout, newline="\n")
    prev_stdout = sys.stdout
    if own_out:
        sys.stdout = sys.stderr
    srv = Server(Path(memory), author, home=home)
    try:
        while True:
            line = stdin.readline(LINE_CAP + 1)
            if not line:
                break
            if len(line) > LINE_CAP and not line.endswith("\n"):
                _discard_rest(stdin)
                reply: Optional[str] = _error(None, INVALID_REQUEST, TOO_LARGE)
            else:
                reply = srv.handle(line)
            if reply is not None:
                stdout.write(reply + "\n")
                stdout.flush()
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:
        return 1
    finally:
        if own_out:
            sys.stdout = prev_stdout
    return 0

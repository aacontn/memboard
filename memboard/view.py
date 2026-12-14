"""Generate the standalone local web view (single HTML file) and assemble its live data payload.

Read-only: inspects memory pages, index, history, proposals, handoffs, health, sources, agent rules,
installed extensions, and local search index without mutating any files.
"""
from __future__ import annotations

import dataclasses
import html
import json
import os
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import (
    FORMAT_VERSION,
    __version__,
    config,
    extensions,
    gate,
    graph,
    guard,
    handoff,
    health,
    hook,
    improvements,
    index,
    instructions,
    layout,
    load,
    origins,
    plug,
    profile,
    proposals,
    provenance,
    redact,
    review,
    sessions,
    sources,
    sync,
)
from . import page as pg

UNINDEXED = "Unindexed"
PAGE_LIMIT = 60
PROPOSAL_LIMIT = 80
REVIEW_EVERY_DAYS = 7
PULSE_DAYS = 30
SESSION_GAP_MIN = 45
SESSION_LIMIT = 20
UNSEEN_LIMIT = 60
HANDOFF_LIMIT = 12

DATA_MARK = "{{DATA}}"
NAME_MARK = "{{NAME}}"
STYLES_MARK = "{{STYLES}}"
SCRIPTS_MARK = "{{SCRIPT}}"
NONCE_MARK = ' nonce="{{NONCE}}"'

STYLES = (
    "base",
    "pages",
    "home",
    "palette",
    "map",
    "rules",
    "connectors",
    "health",
    "activity",
    "proposals",
    "settings",
    "final",
)
SCRIPTS = (
    "base",
    "pages",
    "map",
    "rules",
    "connectors",
    "health",
    "activity",
    "proposals",
    "settings",
    "home",
    "palette",
    "boot",
)

_BASE = Path(__file__).parent
_LOG_RE = re.compile(r"^## \[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] ([^|]+?) \| (.*)$")
_BY_RE = re.compile(r"^(?:By|Por) ([a-z0-9-]+): (.*)$")
_LINK_RE = re.compile(r"\[\[([^\]|#]+)")

# Maps legacy Spanish health/improvement issues in case any tool emits or expects consistent structure.


def _clean(text: str, strip_secrets: bool) -> str:
    return redact.redact(text)[0] if strip_secrets else text


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def _parse_dt(text: str) -> Optional[datetime]:
    try:
        return datetime.strptime(text.strip()[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def _display_path(path: Path, home: Path) -> str:
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return path.as_posix()


def _parse_log(text: str, strip_secrets: bool) -> List[dict]:
    items: List[dict] = []
    cur: Optional[dict] = None
    body: List[str] = []
    for line in text.splitlines():
        m = _LOG_RE.match(line)
        if m:
            if cur is not None:
                cur["text"] = _clean("\n".join(body).strip(), strip_secrets)
                items.append(cur)
            cur = {
                "when": m.group(1),
                "action": layout.normalize_action_name(m.group(2).strip()),
                "title": _clean(m.group(3).strip(), strip_secrets),
                "text": "",
            }
            body = []
        elif cur is not None:
            body.append(line)
    if cur is not None:
        cur["text"] = _clean("\n".join(body).strip(), strip_secrets)
        items.append(cur)
    items.reverse()
    return items


def _pulse(items: List[dict], today: date) -> List[dict]:
    counts: Dict[str, int] = defaultdict(int)
    actions: Dict[str, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for item in items:
        day = item["when"][:10]
        counts[day] += 1
        actions[day][item["action"]] += 1
    out: List[dict] = []
    for offset in range(PULSE_DAYS - 1, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        out.append({"day": day, "total": counts[day], "actions": dict(actions[day])})
    return out


def _sessions(items: List[dict]) -> List[dict]:
    events = []
    for item in items:
        dt = _parse_dt(item["when"])
        if dt is None:
            continue
        match = _BY_RE.match(item.get("text", ""))
        who = match.group(1) if match else ""
        events.append((dt, who, item))
    events.sort(key=lambda e: e[0])
    groups: List[dict] = []
    gap = timedelta(minutes=SESSION_GAP_MIN)
    for dt, who, item in events:
        if groups and groups[-1]["who"] == who and dt - groups[-1]["_last"] <= gap:
            g = groups[-1]
            g["_last"] = dt
            g["end"] = dt.strftime("%Y-%m-%d %H:%M")
            g["count"] += 1
            act = item["action"]
            g["actions"][act] = g["actions"].get(act, 0) + 1
            if item["title"] and item["title"] not in g["titles"]:
                g["titles"].append(item["title"])
        else:
            groups.append({
                "who": who or "owner",
                "start": dt.strftime("%Y-%m-%d %H:%M"),
                "end": dt.strftime("%Y-%m-%d %H:%M"),
                "_last": dt,
                "count": 1,
                "actions": {item["action"]: 1},
                "titles": [item["title"]] if item["title"] else [],
                "note": item.get("text", "").splitlines()[0][:120] if item.get("text") else "",
            })
    for g in groups:
        g.pop("_last", None)
    groups.reverse()
    return groups[:SESSION_LIMIT]


def _origins(memory: Path, home: Path, page_names: set, strip_secrets: bool) -> dict:
    src_path = layout.sources_path(memory)
    if not src_path.is_file():
        return {"locations": [], "by_page": {}}
    reg = sources.read_registry(memory)
    by_loc: List[dict] = []
    seen_sources = set()
    by_page: Dict[str, List[dict]] = defaultdict(list)

    for loc in reg.locations:
        loc_dir = sources._resolve_path(loc, home, memory)
        matched = []
        for entry in reg.entries:
            resolved = sources._resolve_path(entry.source, home, memory)
            under = False
            try:
                resolved.resolve().relative_to(loc_dir.resolve())
                under = True
            except (ValueError, OSError):
                under = entry.source == loc or entry.source.startswith(loc.rstrip("/") + "/")
            if under:
                seen_sources.add(entry.source)
                matched.append(entry)
        used = [e for e in matched if not e.is_skipped()]
        skipped = [e for e in matched if e.is_skipped()]
        used_pages = sorted({p for e in used for p in e.pages() if p in page_names})
        by_loc.append({
            "location": _clean(loc, strip_secrets),
            "sources": len(used),
            "skipped": len(skipped),
            "pages": used_pages,
        })

    other = [e for e in reg.entries if e.source not in seen_sources]
    if other:
        used = [e for e in other if not e.is_skipped()]
        skipped = [e for e in other if e.is_skipped()]
        used_pages = sorted({p for e in used for p in e.pages() if p in page_names})
        by_loc.append({
            "location": "Other sources",
            "sources": len(used),
            "skipped": len(skipped),
            "pages": used_pages,
        })

    for entry in reg.entries:
        if entry.is_skipped():
            continue
        for p in entry.pages():
            if p in page_names:
                by_page[p].append({
                    "source": _clean(entry.source, strip_secrets),
                    "digest": entry.digest,
                    "stamped": bool(entry.digest),
                })

    return {"locations": by_loc, "by_page": dict(by_page)}


def _rules_agents(memory: Path, scan_result: instructions.ScanResult, parts: dict,
                  plug_by_real: Dict[str, dict], home: Path) -> dict:
    mem_rules_path = layout.rules_path(memory)
    mem_index_path = layout.index_path(memory)
    files: Dict[str, dict] = {}
    agents_out: List[dict] = []

    def _add_file(f: instructions.InstructionFile) -> str:
        key = f.real or f.path
        if key not in files:
            raw = _read_text(Path(key))
            files[key] = {
                "path": _display_path(Path(key), home),
                "bytes": f.bytes,
                "lines": f.lines,
                "pointer_only": f.pointer_only,
                "imports": [_display_path(Path(imp), home) for imp in f.imports],
                "sections": [dataclasses.asdict(s) for s in f.sections],
                "plugged": plug_by_real.get(key) or plug_by_real.get(f.path),
                "text": redact.redact(raw)[0],
            }
        return key

    spec_by_id = {s["id"]: s for s in scan_result.specs}
    for agent in scan_result.agents:
        if not agent.installed:
            continue
        spec = spec_by_id.get(agent.id, {})
        reads = [_add_file(f) for f in agent.personal.files]
        plugged = any(files[k].get("plugged") for k in reads)
        agents_out.append({
            "id": agent.id,
            "name": agent.name,
            "reads": reads,
            "bytes": agent.personal.bytes,
            "missing": agent.personal.missing,
            "max_bytes": agent.max_bytes,
            "max_file_bytes": agent.max_file_bytes,
            "recommended_lines": (spec.get("personal") or {}).get("recommended_lines"),
            "plugged": plugged,
            "doc_url": agent.doc_url,
            "parts": parts.get(agent.id, []),
        })

    mem_text = redact.redact(_read_text(mem_rules_path))[0]
    idx_text = redact.redact(_read_text(mem_index_path))[0]
    return {
        "memory": {"text": mem_text, "bytes": len(mem_text.encode("utf-8"))},
        "index": {"text": idx_text, "bytes": len(idx_text.encode("utf-8"))},
        "files": files,
        "agents": agents_out,
    }


def _handoffs(memory: Path, strip_secrets: bool) -> List[dict]:
    items = []
    for row in handoff.works(memory)[:HANDOFF_LIMIT]:
        items.append({
            "work": row.get("work", ""),
            "author": row.get("author", ""),
            "when": row.get("when", ""),
            "text": _clean(str(row.get("text") or ""), strip_secrets),
            "folder": _clean(str(row.get("folder") or ""), strip_secrets),
            "count": int(row.get("count") or 1),
        })
    return items


def _machine(scan_result: instructions.ScanResult, ext_state: extensions.ExtensionState,
             home: Path) -> dict:
    mem_agents = []
    present_ids = {a.id for a in scan_result.agents if a.installed}
    for agent in scan_result.agents:
        if not agent.installed:
            continue
        plug_ok = False
        msg = "No personal instruction file found."
        for f in agent.personal.files:
            key = f.real or f.path
            if key and plug.plugged_memory(Path(key)):
                plug_ok = True
                msg = "Connected via %s." % _display_path(Path(key), home)
                break
        if agent.personal.files and not plug_ok:
            msg = "Has instructions (%s) but not connected to this memory." % _display_path(
                Path(agent.personal.files[0].path), home)
        mem_agents.append({"agent": agent.name, "id": agent.id, "ok": plug_ok, "message": msg})
    for a in ext_state.agents:
        if a["id"] not in present_ids:
            mem_agents.append({"agent": a["name"], "id": a["id"], "ok": False, "message": "Detected on disk."})

    impr = [
        {"key": item.key, "issue": item.issue, "suggestion": item.suggestion, "where": item.where}
        for item in improvements.propose(scan_result, home)
    ]
    return {"agents": mem_agents, "improvements": impr}


def data(memory: Path, home: Optional[Path] = None, now: Optional[datetime] = None,
         live: Optional[dict] = None) -> dict:
    """Assemble the complete read-only view payload for `memory`."""
    memory = Path(memory)
    home = Path(home) if home is not None else Path.home()
    now = now or datetime.now()
    strip_secrets = live is None

    idx = pg.read_index(memory)
    section_of: Dict[str, Tuple[str, bool]] = {}
    sections: List[dict] = []
    for title, _ in idx.sections:
        always = pg.is_always_read(title)
        names = idx.names(title)
        sections.append({"title": title, "pages": names, "always_read": always})
        for name in names:
            section_of[name] = (title, always)

    page_dir = layout.pages_dir(memory)
    pages_by_name: Dict[str, dict] = {}
    page_files = sorted(page_dir.glob("*.md")) if page_dir.is_dir() else []
    page_files = [p for p in page_files if not p.name.startswith(".")]
    for path in page_files:
        name = path.stem
        try:
            loaded = pg.read(path)
            size = path.stat().st_size
        except (OSError, ValueError):
            continue
        sec_title, always = section_of.get(name, (UNINDEXED, False))
        summary = str(loaded.fields.get("summary") or "")
        if not summary:
            for line in loaded.body.splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    summary = s[:140]
                    break
        pages_by_name[name] = {
            "name": name,
            "title": loaded.title or name,
            "summary": _clean(summary, strip_secrets),
            "section": sec_title,
            "always_read": always,
            "updated": str(loaded.fields.get("updated") or ""),
            "authors": [str(a) for a in loaded.authors],
            "locations": [_clean(str(loc), strip_secrets) for loc in loaded.locations],
            "aliases": pg.aliases_of(loaded),
            "superseded_by": str(loaded.fields.get("superseded-by") or ""),
            "bytes": size,
            "body": _clean(loaded.body, strip_secrets),
            "outgoing": [],
            "incoming": [],
        }

    if any(p["section"] == UNINDEXED for p in pages_by_name.values()):
        unindexed_names = sorted(n for n, p in pages_by_name.items() if p["section"] == UNINDEXED)
        sections.append({"title": UNINDEXED, "pages": unindexed_names, "always_read": False})

    g = graph.build(memory)
    for name, page_dict in pages_by_name.items():
        node = g.nodes.get(name)
        if node is not None:
            page_dict["outgoing"] = sorted(t for t in node.outgoing if t in pages_by_name)
            page_dict["incoming"] = sorted(s for s in node.incoming if s in pages_by_name)

    pages = [pages_by_name[k] for k in sorted(pages_by_name)]
    graph_data = {
        "broken": [{"page": src, "target": dst} for src, dst in g.broken],
        "orphans": g.orphans(),
        "islands": len(g.islands()),
    }

    h = health.check(memory, now.date())
    health_data = dataclasses.asdict(h)
    health_data["ok"] = h.ok

    src_file = layout.sources_path(memory)
    if src_file.is_file():
        sc = sources.check(memory, home)
        reg = sources.read_registry(memory)
        sources_data: Optional[dict] = dataclasses.asdict(sc)
        sources_data["locations"] = [_clean(loc, strip_secrets) for loc in reg.locations]
        sources_data["ok"] = sc.ok
    else:
        sources_data = None

    all_logs = _parse_log(_read_text(layout.log_path(memory)), strip_secrets)
    log_items = all_logs[:PAGE_LIMIT]
    history_raw = guard.history(memory, limit=200, include_snapshots=False)
    history_items = [
        layout.normalize_history_entry({
            **entry,
            "title": _clean(str(entry.get("title") or ""), strip_secrets),
            "why": _clean(str(entry.get("why") or ""), strip_secrets),
        })
        for entry in reversed(history_raw)
    ]

    plug_entries = [layout.normalize_plug_entry(e) for e in plug.plug_log(memory)]
    plug_by_real: Dict[str, dict] = {}
    for e in plug_entries:
        if e.get("action") == "plug" and e.get("file"):
            plug_by_real[e["file"]] = e
        elif e.get("action") == "unplug" and e.get("file"):
            plug_by_real.pop(e["file"], None)

    raw_props = proposals.list_proposals(memory)
    pending_props = [p for p in raw_props if p.status == proposals.PENDING]
    resolved_props = [p for p in raw_props if p.status != proposals.PENDING]
    pending_props.sort(key=lambda p: p.when, reverse=True)
    resolved_props.sort(key=lambda p: ((p.resolved or {}).get("when") or p.when) if isinstance(p.resolved, dict) else p.when, reverse=True)
    all_props = (pending_props + resolved_props)[:PROPOSAL_LIMIT]
    props_out = []
    for p in all_props:
        d = p.to_dict()
        d["title"] = _clean(d.get("title", ""), strip_secrets)
        d["why"] = _clean(d.get("why", ""), strip_secrets)
        props_out.append(d)

    manual_edits = [
        {"page": m.page, "kind": m.kind}
        for m in guard.manual_changes(memory)
    ]

    settings = config.describe_all(memory, home)
    owner = str(config.get(memory, "owner", home))
    every_days = int(config.get(memory, "review.every_days", home))
    last_rev = review.latest(memory)
    review_due = False
    if last_rev and last_rev.get("when"):
        dt = _parse_dt(last_rev["when"])
        if dt is not None:
            review_due = (now - dt).days >= every_days
    elif pages:
        review_due = True

    scan_result = instructions.scan(home)
    ext_state = extensions.scan(home)
    codex_sess = bool(config.get(memory, "rules.codex_session", home))
    startup_parts = load.parts(ext_state, home, codex_session=codex_sess)
    ext_data = extensions.to_data(home)

    last_seen_marker = provenance.last_seen(memory)
    unseen_items = provenance.unseen(memory, owner)
    warn_days = int(config.get(memory, "expires.warn_days", home))
    expiring_items = [dataclasses.asdict(e) for e in provenance.expiring(memory, now.date(), warn_days)]

    sync_info = dict(sync.status(memory))
    idx_status = index.status(memory, home)
    search_cmd = str(config.get(memory, "search.command", home) or "").strip()

    hook_info = hook.status(home)
    sess_read = bool(config.get(memory, "sessions.read", home))
    last_sess = sessions.latest(memory)

    return {
        "name": memory.name,
        "generated": now.strftime("%Y-%m-%d %H:%M"),
        "pages": pages,
        "sections": sections,
        "graph": graph_data,
        "health": health_data,
        "sources": sources_data,
        "log": log_items,
        "pulse": _pulse(all_logs, now.date()),
        "sessions": _sessions(all_logs),
        "origins": _origins(memory, home, set(pages_by_name), strip_secrets),
        "history": history_items,
        "plugs": list(reversed(plug_entries)),
        "proposals": props_out,
        "manual_edits": manual_edits,
        "has_snapshot": guard.has_snapshot(memory),
        "settings": settings,
        "owner": owner,
        "review": {"last": last_rev, "every_days": every_days, "due": review_due},
        "machine": _machine(scan_result, ext_state, home),
        "rules": _rules_agents(memory, scan_result, startup_parts, plug_by_real, home),
        "profile": profile.status(memory),
        "cloud_imports": origins.status(memory, home),
        "extensions": ext_data,
        "index_sections": [title for title, _ in idx.sections],
        "updates": {
            "items": unseen_items[:UNSEEN_LIMIT],
            "total": len(unseen_items),
            "seen": last_seen_marker,
        },
        "expiring": expiring_items,
        "handoffs": _handoffs(memory, strip_secrets),
        "hook": {"has_agent": hook_info.get("has_agent", False), "installed": hook_info.get("installed", False)},
        "sync": sync_info,
        "search_index": {
            "exists": idx_status["exists"],
            "pages": idx_status["pages"],
            "vectors": idx_status["vectors"],
            "updated_at": idx_status["updated_at"],
            "semantic": bool(search_cmd),
        },
        "conversations": {"read": sess_read, "last": last_sess},
        "version": {
            "memboard": __version__,
            "format": FORMAT_VERSION,
            "memory_format": guard.memory_format(memory),
        },
        "live": live,
    }


def _bundle_styles() -> str:
    vdir = _BASE / "views"
    return "\n\n".join(_read_text(vdir / (name + ".css")) for name in STYLES)


def _bundle_scripts() -> str:
    vdir = _BASE / "views"
    inner = "\n\n".join(_read_text(vdir / (name + ".js")) for name in SCRIPTS)
    return '(function () {\n  "use strict";\n\n' + inner + "\n})();"


def _template() -> str:
    tpl = _read_text(_BASE / "view.html")
    tpl = tpl.replace(STYLES_MARK, _bundle_styles())
    tpl = tpl.replace(SCRIPTS_MARK, _bundle_scripts())
    return tpl


def _safe_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def generate(memory: Path, home: Optional[Path] = None, live: Optional[dict] = None,
             nonce: Optional[str] = None, now: Optional[datetime] = None) -> str:
    """Render the self-contained HTML view for `memory`."""
    memory = Path(memory)
    payload = data(memory, home=home, now=now, live=live)
    out = _template()
    out = out.replace(NAME_MARK, html.escape(payload["name"]))
    out = out.replace(DATA_MARK, _safe_json(payload))
    if nonce:
        out = out.replace(NONCE_MARK, ' nonce="%s"' % html.escape(nonce, quote=True))
    else:
        out = out.replace(NONCE_MARK, "")
    return out

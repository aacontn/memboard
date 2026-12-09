"""Cloud assistant origins: memories stored by ChatGPT, Claude, or Gemini in their cloud accounts.

Memboard never logs into any cloud account: the owner pastes the assistant's exported/stated memories and
Memboard redacts secrets and stores them under `origins/<origin>/` inside the memory as an unread source.
No memory page is modified directly; an agent can propose additions later for the owner to review.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import guard, layout, redact, sources

DIR_NAME = layout.ORIGINS_DIR
SIZE_CAP = 1024 * 1024
PROMPT = (
    "Write everything you remember about me across conversations: your saved memory, my preferences, and any "
    "facts you have noted. One item per line, verbatim as stored, without summarizing or grouping, with dates "
    "if you have them. Do not add anything from this conversation or assume anything new. If you have nothing "
    "stored, say so."
)


@dataclass
class ImportedOrigin:
    ok: bool
    message: str
    path: str = ""


def catalog() -> List[Dict[str, str]]:
    data = json.loads((Path(__file__).parent / "origins.json").read_text(encoding="utf-8"))
    return [d for d in data if isinstance(d, dict) and d.get("id")]


def _entry(origin: str) -> Optional[Dict[str, str]]:
    return next((e for e in catalog() if e["id"] == origin), None)


def status(memory: Path, home: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return per-origin import status without modifying disk."""
    memory = Path(memory)
    registry = sources.read_registry(memory)
    by_source = {e.source: e for e in registry.entries}
    odir = layout.origins_dir(memory)
    out = []
    for item in catalog():
        folder = odir / item["id"]
        files = []
        try:
            mds = sorted(folder.glob("*.md")) if folder.is_dir() else []
        except OSError:
            mds = []
        for fpath in mds:
            rel = "%s/%s/%s" % (odir.name, item["id"], fpath.name)
            legacy_rel = "%s/%s/%s" % (layout.LEGACY_ORIGINS_DIR, item["id"], fpath.name)
            en_rel = "%s/%s/%s" % (layout.ORIGINS_DIR, item["id"], fpath.name)
            entry = by_source.get(rel) or by_source.get(en_rel) or by_source.get(legacy_rel)
            try:
                size = fpath.stat().st_size
            except OSError:
                continue
            files.append({
                "path": rel,
                "day": fpath.stem[:10],
                "bytes": size,
                "read": entry is not None,
                "pages": entry.pages() if entry else [],
                "skipped": bool(entry and entry.is_skipped()),
            })
        out.append({
            "id": item["id"],
            "name": item["name"],
            "where": item.get("where", ""),
            "prompt": PROMPT,
            "files": files,
            "unread": sum(1 for f in files if not f["read"]),
        })
    return out


def _track(memory: Path, location: str) -> None:
    src_file = layout.sources_path(memory)
    if location in sources.read_registry(memory).locations:
        return
    line = "- `%s`" % location
    if not src_file.is_file():
        text = (
            "# Sources\n\nWhere facts in this memory came from.\n\n"
            "## Tracked locations\n\n%s\n\n## Read\n\n" % line
        )
    else:
        lines = src_file.read_text(encoding="utf-8").splitlines()
        start = next(
            (i for i, ln in enumerate(lines)
             if ln.startswith("## ") and (
                 ln[3:].strip().lower().startswith("tracked")
                 or ln[3:].strip().lower().startswith("lugares")
             )),
            None,
        )
        if start is None:
            lines += ["", "## Tracked locations", "", line]
        else:
            end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
            last = max([i for i in range(start + 1, end) if lines[i].strip()] or [start])
            lines.insert(last + 1, line)
            if not lines[last].startswith("- "):
                lines.insert(last + 1, "")
        text = "\n".join(lines) + "\n"
    guard.write_atomic(src_file, text)


def import_origin(memory: Path, origin: str, text: Optional[str], author: str,
                  now: Optional[datetime] = None) -> ImportedOrigin:
    """Save pasted cloud-assistant memories as an unread source without touching memory pages."""
    memory = Path(memory)
    now = now or datetime.now()
    item = _entry(str(origin).strip().lower())
    if item is None:
        return ImportedOrigin(
            False,
            "Unknown origin '%s'. Available origins: %s." % (origin, ", ".join(e["id"] for e in catalog())),
        )
    err = guard.check_memory(memory) or guard.check_author_slug(author)
    if err:
        return ImportedOrigin(False, err)
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if not cleaned:
        return ImportedOrigin(False, "No text provided: paste what %s answered." % item["name"])
    if len(cleaned.encode("utf-8")) > SIZE_CAP:
        return ImportedOrigin(False, "Text exceeds 1 MB: import it in smaller batches.")
    cleaned, redacted = redact.redact(cleaned)
    body = (
        "---\norigin: %s\nimported: %s\nauthor: %s\n---\n\n# What %s remembers\n\n%s\n"
        % (item["id"], now.strftime("%Y-%m-%d %H:%M"), author, item["name"], cleaned)
    )
    odir = layout.origins_dir(memory)
    folder = odir / item["id"]
    try:
        with guard.lock(memory):
            folder.mkdir(parents=True, exist_ok=True)
            sep = "\n---\n\n"
            for prev in folder.glob("*.md"):
                if prev.read_text(encoding="utf-8", errors="replace").partition(sep)[2] == body.partition(sep)[2]:
                    rel_prev = "%s/%s/%s" % (odir.name, item["id"], prev.name)
                    return ImportedOrigin(
                        True,
                        "That exact export was already imported (%s); not duplicated." % rel_prev,
                        rel_prev,
                    )
            day, idx = now.strftime("%Y-%m-%d"), 1
            dest = folder / (day + ".md")
            while dest.exists():
                idx += 1
                dest = folder / ("%s-%d.md" % (day, idx))
            guard.write_atomic(dest, body)
            rel_path = "%s/%s/%s" % (odir.name, item["id"], dest.name)
            _track(memory, "%s/%s" % (odir.name, item["id"]))
            guard.append_log(
                memory, "import", "What %s remembers" % item["name"],
                "By %s. Saved to `%s` as an unread source; no pages were changed." % (author, rel_path),
                now=now,
            )
    except guard.BusyError:
        return ImportedOrigin(False, guard.BUSY_MESSAGE)
    except OSError as err_os:
        return ImportedOrigin(False, "Could not save import: %s." % err_os)
    msg = "Imported from %s to %s as unread; no pages were changed." % (item["name"], rel_path)
    if redacted:
        msg += " Redacted %d secret-like item(s)." % len(redacted)
    return ImportedOrigin(True, msg, rel_path)


def prompt(memory: Path, path_str: str, command: str = "memboard") -> str:
    """Instructions asking an agent to review an imported source and propose changes."""
    return (
        "Read `%s` in full (inside the memory folder). It contains what another assistant remembered about the "
        "owner: it may be outdated or inaccurate, so do not treat it as ground truth.\n"
        "- Leave anything the memory already covers untouched.\n"
        "- Propose new facts or contradictions with `%s propose --from <your-slug> --file proposals.json`, "
        "noting the origin in `why`.\n"
        "- When finished, append a line in `sources.md` with the path and target pages, or `skip: <reason>`.\n"
        % (path_str, command)
    )

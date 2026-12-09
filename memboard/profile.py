"""Guided `profile` page describing the memory owner.

It behaves like any normal memory page (`pages/profile.md`, or legacy `paginas/perfil.md`): edited through
the standard write gates, surfaced in the UI overview, and checked for recommended sections.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import layout
from . import page as pg

PAGE_NAME = "profile"
LEGACY_PAGE_NAME = "perfil"

PARTS = (
    ("Who they are", "Name, role, and location in two or three sentences."),
    ("What they work on", "Companies, active projects, and studies, each linked to its own page."),
    ("People", "Key people in their work or life and how they relate, with links."),
    ("How they work", "Preferred tone, decision boundaries, and links to rule pages without duplicating them."),
    ("Priorities", "What matters most and what to avoid when known."),
)

FOR_OWNER = {
    "Who they are": ("Who you are", "Your name, what you work on, and where you are based, in 2–3 sentences."),
    "What they work on": ("What you work on", "Your projects, companies, teams, or studies."),
    "People": ("People", "Collaborators, stakeholders, or key contacts."),
    "How they work": ("How you work", "How agents should collaborate with you and what you decide yourself."),
    "Priorities": ("What matters to you", "Things to protect and things you want to avoid."),
}

_LEGACY_PART_MAP: Dict[str, str] = {
    "who they are": "Who they are",
    "quien es": "Who they are",
    "what they work on": "What they work on",
    "en que trabaja": "What they work on",
    "people": "People",
    "su gente": "People",
    "how they work": "How they work",
    "como trabaja": "How they work",
    "priorities": "Priorities",
    "lo que le importa": "Priorities",
}

TITLE = "Profile"
MAX_PART_CHARS = 4000
DEFAULT_SUMMARY = "Owner profile for this memory"
_H2_RE = re.compile(r"^##\s+(.*?)\s*#*\s*$", re.M)
_SENTENCE_RE = re.compile(r"(?<=[.!?…])\s")


def _active_page_name(memory: Path) -> str:
    pdir = layout.pages_dir(memory)
    if (pdir / (PAGE_NAME + ".md")).is_file():
        return PAGE_NAME
    if (pdir / (LEGACY_PAGE_NAME + ".md")).is_file():
        return LEGACY_PAGE_NAME
    return PAGE_NAME


def _pending(memory: Path) -> Optional[str]:
    try:
        from . import proposals
        targets = {PAGE_NAME, LEGACY_PAGE_NAME}
        for prop in proposals.list_proposals(memory, proposals.PENDING):
            if targets & set(prop.pages) or any(c.get("page") in targets for c in prop.changes):
                return prop.id
    except Exception:
        return None
    return None


def status(memory: Path) -> Dict[str, Any]:
    """Return status of the owner profile page without modifying disk."""
    memory = Path(memory)
    name = _active_page_name(memory)
    path = layout.pages_dir(memory) / (name + ".md")
    guide = [
        {"key": title, "title": FOR_OWNER[title][0], "question": FOR_OWNER[title][0], "hint": FOR_OWNER[title][1]}
        for title, _ in PARTS
    ]
    out: Dict[str, Any] = {
        "page": name,
        "exists": False,
        "summary": "",
        "updated": "",
        "bytes": 0,
        "always_read": False,
        "parts": [],
        "missing": [title for title, _ in PARTS],
        "pending": _pending(memory),
        "guide": guide,
    }
    if not path.is_file():
        return out
    try:
        loaded = pg.read(path)
        size = path.stat().st_size
    except OSError:
        return out
    found_parts = [t.strip() for t in _H2_RE.findall(pg.strip_code(loaded.body))]
    present = {_LEGACY_PART_MAP.get(pg.normalize(t), t) for t in found_parts}
    idx = pg.read_index(memory)
    always = any(pg.is_always_read(sec) and name in idx.names(sec) for sec, _ in idx.sections)
    out.update(
        exists=True,
        summary=loaded.summary,
        updated=loaded.updated,
        bytes=size,
        always_read=always,
        parts=found_parts,
        missing=[title for title, _ in PARTS if title not in present],
    )
    return out


def compose_body(parts: Dict[str, str]) -> str:
    blocks: List[str] = []
    for title, _ in PARTS:
        text = str(parts.get(title) or "").strip()
        if text:
            blocks.append("## %s\n\n%s" % (title, text))
    return ("# %s\n\n%s\n" % (TITLE, "\n\n".join(blocks))) if blocks else ""


def _summary_for(parts: Dict[str, str], limit: int) -> str:
    for title, _ in PARTS:
        text = " ".join(str(parts.get(title) or "").split())
        if text:
            first = _SENTENCE_RE.split(text, 1)[0].strip()
            return first if len(first) <= limit else first[:max(limit - 1, 1)].rstrip() + "…"
    return DEFAULT_SUMMARY


def write_profile(memory: Path, author: str, parts: Any, always_read: bool = True) -> Tuple[bool, str]:
    """Create the `profile` page from owner-submitted `parts`. Does not overwrite an existing profile."""
    from . import config, guard
    memory = Path(memory)
    if not isinstance(parts, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in parts.items()):
        return False, "Invalid profile payload."
    known = {title for title, _ in PARTS}
    if any(k not in known for k in parts):
        return False, "Unknown profile section key."
    if any(len(txt) > MAX_PART_CHARS for txt in parts.values()):
        return False, (
            "Section exceeds %d characters. Keep the profile concise and put details in dedicated pages."
            % MAX_PART_CHARS
        )
    pdir = layout.pages_dir(memory)
    if (pdir / (PAGE_NAME + ".md")).exists() or (pdir / (LEGACY_PAGE_NAME + ".md")).exists():
        return False, "Profile already exists: open and edit it like any page."
    body = compose_body(parts)
    if not body:
        return False, "Write at least one section before saving."
    try:
        max_summary = int(config.get(memory, "summary.max_chars"))
    except Exception:
        max_summary = 240
    res = guard.note(
        memory, PAGE_NAME, author, body,
        summary=_summary_for(parts, max_summary),
        section=pg.ALWAYS_READ if always_read else None,
        why="Written by owner from the profile view.",
        requested=True,
    )
    warnings = [str(w).strip() for w in (res.warnings or []) if str(w).strip()]
    if res.ok:
        head = "Profile saved. " + (
            "Agents will always read it." if always_read
            else "Not in '%s': agents will read it when searched." % pg.ALWAYS_READ
        )
    else:
        head = str(res.message or "").strip()
    return bool(res.ok), " ".join([head] + warnings).strip()


def prompt(memory: Path, command: str = "memboard") -> str:
    """Return instructions asking an agent to draft/update `profile` via a proposal."""
    st = status(memory)
    lines: List[str] = [
        "Draft the memory owner's profile page and submit it as a proposal (do not write it directly).",
        "",
        "- Read `index.md` and pages describing their work, projects, people, and rules.",
        "- State only what the memory already contains; never guess age, titles, or preferences.",
        "- Keep it concise enough to fit on one screen; link detailed pages with [[page-name]].",
        "- Never include secrets, credentials, client PII, or health records.",
        "",
        "Recommended sections (use `## Section`, omit empty ones):",
    ]
    lines += ["- %s: %s" % pair for pair in PARTS]
    lines += ["", "Target page name: `%s`." % st["page"]]
    if st["exists"]:
        missing = (" (missing: %s)" % ", ".join(st["missing"])) if st["missing"] else ""
        lines.append("It already exists: read it first and propose only updates%s." % missing)
    else:
        lines.append("It does not exist yet: submit a `missing` proposal with a one-line `summary` and full body.")
    lines += [
        "",
        "Submit via `%s propose --from <your-slug> --file proposals.json` with kind `missing` and the full body in "
        "`changes`. The owner decides whether to accept and whether to place it in '%s'." % (command, pg.ALWAYS_READ),
    ]
    return "\n".join(lines) + "\n"

"""Proposals: suggested memory changes queued until the human owner accepts or rejects them.

Produced by memory reviews, session capture, or agents unsure about a change (or edits targeting
`Always read`). Each proposal is stored as a JSON file in `proposals/` (or legacy `propuestas/`);
proposals are never deleted, only transitioned across statuses. Accepting applies changes via `guard.py`.
"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import facts, guard, layout
from . import page as pg
from .redact import redact

KINDS = ("duplicate", "contradiction", "outdated", "missing", "cleanup", "other")
PENDING, ACCEPTED, REJECTED, STALE = "pending", "accepted", "rejected", "stale"
STATUSES = (PENDING, ACCEPTED, REJECTED, STALE)
MAX_OPTIONS = 4
CHANGE_FIELDS = (
    "page",
    "body",
    "append",
    "summary",
    "section",
    "locations",
    "aliases",
    "superseded_by",
    "replace",
    "with_line",
    "until",
)

_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
_TITLE_RE = re.compile(r"^#\s+\S")


@dataclass
class Proposal:
    id: str
    when: str
    author: str                               # serialized as `"from"` in JSON
    kind: str
    title: str
    why: str
    pages: List[str]
    changes: List[dict]
    digests: Dict[str, Optional[str]]
    key: str
    status: str = PENDING
    resolved: Optional[dict] = None           # {"when", "by", "note", "ids", ...}
    options: List[dict] = field(default_factory=list)
    conflicts: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "when": self.when,
            "from": self.author,
            "kind": self.kind,
            "title": self.title,
            "why": self.why,
            "pages": list(self.pages),
            "changes": list(self.changes),
            "digests": dict(self.digests),
            "key": self.key,
            "status": self.status,
            "resolved": dict(self.resolved) if isinstance(self.resolved, dict) else None,
            "options": list(self.options),
            "conflicts": list(self.conflicts),
        }


@dataclass
class Received:
    saved: List[Proposal]
    discarded: List[str]


@dataclass
class Result:
    ok: bool
    message: str
    ids: List[str] = field(default_factory=list)


# --- Reading & saving ---

def _folder(memory: Path) -> Path:
    return layout.proposals_dir(Path(memory))


def _normalize_raw_input(raw: dict) -> dict:
    """Normalize incoming or stored proposal dictionaries from either English or legacy Spanish keys."""
    norm = layout.normalize_proposal_dict(raw)
    if "author" in norm and "from" not in norm:
        norm["from"] = norm["author"]
    if isinstance(norm.get("options"), list):
        fixed_opts = []
        for opt in norm["options"]:
            if isinstance(opt, dict):
                o2 = dict(opt)
                if "titulo" in o2 and "title" not in o2:
                    o2["title"] = o2.pop("titulo")
                if "label" in o2 and "title" not in o2:
                    o2["title"] = o2.pop("label")
                if "nota" in o2 and "note" not in o2:
                    o2["note"] = o2.pop("nota")
                fixed_opts.append(o2)
            else:
                fixed_opts.append(opt)
        norm["options"] = fixed_opts
    if isinstance(norm.get("conflicts"), list):
        fixed_conflicts = []
        for side in norm["conflicts"]:
            if isinstance(side, dict):
                s2 = {}
                for sk, sv in side.items():
                    msk = {"pagina": "page", "dice": "says"}.get(sk, sk)
                    if msk not in s2 or sk == msk:
                        s2[msk] = sv
                fixed_conflicts.append(s2)
            else:
                fixed_conflicts.append(side)
        norm["conflicts"] = fixed_conflicts
    return norm


def _from_dict(raw: object) -> Optional[Proposal]:
    if not isinstance(raw, dict):
        return None
    data = _normalize_raw_input(raw)
    req_strs = ("id", "when", "from", "kind", "title", "why", "key", "status")
    if not all(isinstance(data.get(k), str) for k in req_strs) or not _ID_RE.match(data["id"]):
        return None
    if data["status"] not in STATUSES:
        return None
    pages, changes, digests = data.get("pages"), data.get("changes"), data.get("digests")
    if not isinstance(pages, list) or not all(isinstance(p, str) for p in pages):
        return None
    if not isinstance(changes, list) or not all(isinstance(c, dict) for c in changes):
        return None
    if not isinstance(digests, dict):
        return None
    resolved = data.get("resolved")
    options = (
        [o for o in data.get("options") or [] if isinstance(o, dict) and isinstance(o.get("changes"), list)]
        if isinstance(data.get("options"), list)
        else []
    )
    conflicts = [c for c in data.get("conflicts") or [] if isinstance(c, dict)] if isinstance(data.get("conflicts"), list) else []
    return Proposal(
        id=data["id"],
        when=data["when"],
        author=data["from"],
        kind=data["kind"],
        title=data["title"],
        why=data["why"],
        pages=list(pages),
        changes=list(changes),
        digests=dict(digests),
        key=data["key"],
        status=data["status"],
        resolved=resolved if isinstance(resolved, dict) else None,
        options=options,
        conflicts=conflicts,
    )


def _read_file(path: Path) -> Optional[Proposal]:
    try:
        return _from_dict(json.loads(path.read_bytes().decode("utf-8")))
    except (OSError, ValueError):
        return None


def _save(memory: Path, proposal: Proposal) -> None:
    folder = _folder(memory)
    folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps(proposal.to_dict(), ensure_ascii=False, indent=1) + "\n"
    guard.write_atomic(folder / (proposal.id + ".json"), text)


def list_proposals(memory: Path, status: Optional[str] = None) -> List[Proposal]:
    """Return proposals sorted newest first, skipping corrupt files."""
    folder = _folder(memory)
    if not folder.is_dir():
        return []
    out: List[Proposal] = []
    for path in folder.glob("*.json"):
        if not _ID_RE.match(path.stem):
            continue
        prop = _read_file(path)
        if prop is not None and prop.id == path.stem and (status is None or prop.status == status):
            out.append(prop)
    out.sort(key=lambda p: (p.when, p.id), reverse=True)
    return out


def get_proposal(memory: Path, proposal_id: str) -> Optional[Proposal]:
    if not isinstance(proposal_id, str) or not _ID_RE.match(proposal_id):
        return None
    path = _folder(memory) / (proposal_id + ".json")
    if not path.is_file():
        return None
    prop = _read_file(path)
    return prop if prop is not None and prop.id == proposal_id else None


def is_section_move(proposal: Proposal, section: str = pg.ALWAYS_READ) -> Optional[str]:
    """If `proposal` only moves a single page into `section` without touching its text, return that page's slug."""
    if proposal.options or len(proposal.changes) != 1:
        return None
    change = proposal.changes[0]
    if set(change) != {"page", "section"} or not isinstance(change.get("section"), str):
        return None
    cleaned = " ".join(change["section"].split()).lstrip("# ").strip()
    same = (pg.is_always_read(cleaned) and pg.is_always_read(section)) or (pg.normalize(cleaned) == pg.normalize(section))
    if not same or not isinstance(change.get("page"), str):
        return None
    return change["page"]


def pending_always_read(memory: Path) -> Dict[str, Proposal]:
    """Map of page slug -> newest pending proposal that moves it into `Always read`."""
    out: Dict[str, Proposal] = {}
    for prop in list_proposals(memory, PENDING):
        name = is_section_move(prop)
        if name and name not in out:
            out[name] = prop
    return out


def key_for(kind: str, page_names: List[str]) -> str:
    return "%s:%s" % (kind, ",".join(sorted(set(page_names))))


def _new_id(memory: Path, now: datetime, used: set) -> str:
    folder = _folder(memory)
    while True:
        candidate = "%s-%s" % (now.strftime("%Y%m%d-%H%M%S"), secrets.token_hex(2))
        if candidate not in used and not (folder / (candidate + ".json")).exists():
            used.add(candidate)
            return candidate


# --- Receiving & validating ---

def _current_page_text(memory: Path, name: str) -> Optional[str]:
    memory = Path(memory)
    for folder in (memory / layout.PAGES_DIR, memory / layout.LEGACY_PAGES_DIR):
        path = folder / (name + ".md")
        if path.is_file():
            return guard.read_text_file(path)
    return None


def _validate_change(
    memory: Path,
    raw_change: object,
    prop_num: int,
    change_num: int,
    clean_fn,
    now: Optional[datetime] = None,
) -> Tuple[Optional[dict], str]:
    where = "Change %d of proposal %d" % (change_num, prop_num)
    if not isinstance(raw_change, dict):
        return None, "%s is not a valid change object." % where
    change = layout.normalize_change_dict(raw_change)
    unknown = [k for k in change if k not in CHANGE_FIELDS]
    if unknown:
        return None, "%s contains unknown field '%s'." % (where, unknown[0])
    name = change.get("page")
    if not isinstance(name, str) or not pg.valid_name(name):
        return None, "%s does not specify a valid page slug." % where
    if len(change) == 1:
        return None, "%s does not specify any edit for '%s'." % (where, name)
    if "body" in change and "append" in change:
        return None, "%s provides both `body` and `append`: pass only one." % where
    if "replace" in change and ("body" in change or "append" in change):
        return None, "%s combines `replace` with `body` or `append`: pass only the fact replacement." % where
    if "replace" not in change and ("with_line" in change or "until" in change):
        return None, "%s passes `with` or `until` without specifying `replace`." % where
    for field_name in ("body", "append", "summary", "section", "superseded_by", "replace", "with_line", "until"):
        if field_name in change and not isinstance(change[field_name], str):
            return None, "%s has invalid `%s`: expected text." % (where, field_name)
    for field_name in ("locations", "aliases"):
        if field_name in change and not (
            isinstance(change[field_name], list) and all(isinstance(x, str) for x in change[field_name])
        ):
            return None, "%s has invalid `%s`: expected a list of strings." % (where, field_name)
    superseded = change.get("superseded_by")
    if superseded and not pg.valid_name(superseded.strip()):
        return None, "%s sets `superseded_by` to '%s', which is not a valid page slug." % (where, superseded)

    if "replace" in change and not change["replace"].strip():
        return None, "%s has empty `replace`." % where
    if "with_line" in change and not change["with_line"].strip():
        return None, "%s has empty `with`: omit `with` to retire a fact without replacement." % where
    if "until" in change:
        try:
            facts.validate_date(change["until"])
        except ValueError as err:
            return None, "%s: %s" % (where, err)

    cleaned: dict = {"page": name}
    for field_name in ("body", "append", "summary", "section", "replace", "with_line"):
        if field_name in change:
            cleaned[field_name] = clean_fn(change[field_name])
    for field_name in ("locations", "aliases"):
        if field_name in change:
            cleaned[field_name] = [clean_fn(x) for x in change[field_name]]
    if "superseded_by" in change:
        cleaned["superseded_by"] = change["superseded_by"].strip()
    if "until" in change:
        cleaned["until"] = change["until"].strip()

    existing = _current_page_text(memory, name)
    if existing is not None and "replace" in cleaned:
        until_dt = cleaned.get("until") or (now or datetime.now()).strftime("%Y-%m-%d")
        try:
            facts.replace_fact(pg.read_text(name, existing).body, cleaned["replace"], cleaned.get("with_line"), until_dt)
        except ValueError as err:
            return None, "%s cannot be applied to '%s': %s" % (where, name, err)
    if existing is None:
        if "replace" in cleaned:
            return None, "%s replaces a fact on '%s', which does not exist." % (where, name)
        if "append" in cleaned:
            return None, "%s appends to '%s', which does not exist." % (where, name)
        if "body" not in cleaned:
            return None, "%s modifies '%s', which does not exist: creating it requires `body` and `summary`." % (where, name)
        if not cleaned.get("summary", "").strip():
            return None, "%s creates page '%s' without a summary." % (where, name)
        if not any(_TITLE_RE.match(line) for line in pg.strip_code(cleaned["body"]).splitlines()):
            return None, "%s creates page '%s' without a `# Title` heading." % (where, name)
    return cleaned, ""


def _validate_proposal(
    memory: Path,
    raw_prop: object,
    prop_num: int,
    now: Optional[datetime] = None,
) -> Tuple[Optional[dict], str]:
    if not isinstance(raw_prop, dict):
        return None, "Proposal %d is not a JSON object." % prop_num

    prop = _normalize_raw_input(raw_prop)

    def clean_fn(text: str) -> str:
        return redact(text)[0]

    title = prop.get("title")
    if not isinstance(title, str) or not title.strip():
        return None, "Proposal %d is missing a title." % prop_num
    why = prop.get("why")
    if not isinstance(why, str) or not why.strip():
        return None, "Proposal %d is missing `why`." % prop_num
    kind = prop.get("kind")
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    if kind not in KINDS:
        kind = "other"

    raw_changes = prop.get("changes")
    if raw_changes is None:
        raw_changes = []
    if not isinstance(raw_changes, list):
        return None, "Proposal %d has invalid `changes`: expected a list." % prop_num
    changes: List[dict] = []
    for idx, ch in enumerate(raw_changes, 1):
        cleaned, reason = _validate_change(memory, ch, prop_num, idx, clean_fn, now)
        if cleaned is None:
            return None, reason
        changes.append(cleaned)

    raw_options = prop.get("options")
    if raw_options is None:
        raw_options = []
    if not isinstance(raw_options, list):
        return None, "Proposal %d has invalid `options`: expected a list." % prop_num
    options: List[dict] = []
    for opt_idx, opt in enumerate(raw_options, 1):
        opt_title = opt.get("title") if isinstance(opt, dict) else None
        if not isinstance(opt_title, str) or not opt_title.strip():
            return None, "Option %d of proposal %d is missing a title." % (opt_idx, prop_num)
        opt_changes = opt.get("changes")
        if not isinstance(opt_changes, list) or not opt_changes:
            return None, "Option %d of proposal %d has no `changes`: selecting an option must apply concrete edits." % (opt_idx, prop_num)
        cleaned_opt_changes: List[dict] = []
        for idx, ch in enumerate(opt_changes, 1):
            cleaned, reason = _validate_change(memory, ch, prop_num, idx, clean_fn, now)
            if cleaned is None:
                return None, reason
            cleaned_opt_changes.append(cleaned)
        opt_note = opt.get("note")
        options.append({
            "title": " ".join(clean_fn(opt_title).split()),
            "note": clean_fn(opt_note).strip() if isinstance(opt_note, str) else "",
            "changes": cleaned_opt_changes,
        })
    if options and changes:
        return None, "Proposal %d provides both `changes` and `options`: provide either a single change set or options." % prop_num
    if len(options) == 1 or len(options) > MAX_OPTIONS:
        return None, "Proposal %d must provide between 2 and %d options." % (prop_num, MAX_OPTIONS)
    if not changes and not options:
        return None, (
            "Proposal %d is advisory-only with no edits. Include concrete `changes` or multi-choice `options`."
            % prop_num
        )
    conflicts: List[dict] = []
    raw_conflicts = prop.get("conflicts")
    for side in raw_conflicts if isinstance(raw_conflicts, list) else []:
        if isinstance(side, dict) and isinstance(side.get("says"), str) and side["says"].strip():
            side_page = side.get("page") if isinstance(side.get("page"), str) else ""
            conflicts.append({"page": side_page.strip(), "says": clean_fn(side["says"]).strip()})

    all_changes = changes + [c for o in options for c in o["changes"]]
    named_pages = prop.get("pages")
    if isinstance(named_pages, str):
        named_pages = [named_pages]
    if not isinstance(named_pages, list):
        named_pages = []
    new_pages = {c["page"] for c in all_changes if _current_page_text(memory, c["page"]) is None}
    pages: List[str] = []
    for name in named_pages:
        if not isinstance(name, str):
            continue
        name = name.strip()
        if pg.valid_name(name) and (_current_page_text(memory, name) is not None or name in new_pages):
            if name not in pages:
                pages.append(name)
    for ch in all_changes:
        if ch["page"] not in pages:
            pages.append(ch["page"])

    return {
        "kind": kind,
        "title": " ".join(clean_fn(title).split()),
        "why": clean_fn(why).strip(),
        "pages": pages,
        "changes": changes,
        "options": options,
        "conflicts": conflicts,
    }, ""


def _receive(
    memory: Path,
    raw_list: List[dict],
    from_author: str,
    now: Optional[datetime] = None,
    limit: Optional[int] = None,
    distinct: bool = False,
) -> Received:
    """Validate and save incoming proposals, returning saved proposals and rejection reasons."""
    memory = Path(memory)
    now = now or datetime.now()
    raw_list = list(raw_list) if isinstance(raw_list, list) else []
    err = guard.check_memory(memory)
    if err:
        return Received([], [err])
    if not isinstance(from_author, str) or not pg.valid_name(from_author):
        reason = "proposer '%s' is not a valid author slug (use lowercase ASCII letters, digits, hyphens)." % from_author
        return Received([], ["Proposal %d rejected: %s" % (n, reason) for n in range(1, len(raw_list) + 1)])

    existing = [p for p in list_proposals(memory) if p.status in (PENDING, REJECTED)]
    prev_status = {p.key: p.status for p in existing}
    advisory_pending = {p.key: p for p in existing if p.status == PENDING and not p.changes and not p.options}
    by_topic = {frozenset(p.pages): p for p in advisory_pending.values()}
    used_ids: set = set()
    saved: List[Proposal] = []
    discarded: List[str] = []

    for idx, raw in enumerate(raw_list, 1):
        cleaned, reason = _validate_proposal(memory, raw, idx, now)
        if cleaned is None:
            discarded.append(reason)
            continue
        key = key_for(cleaned["kind"], cleaned["pages"])
        if distinct:
            key += "#" + guard.digest(json.dumps([cleaned["changes"], cleaned["options"]], ensure_ascii=False, sort_keys=True))
        empty_match = advisory_pending.get(key) or next(
            (
                p
                for topic, p in by_topic.items()
                if p.kind == cleaned["kind"] and topic and topic <= frozenset(cleaned["pages"])
            ),
            None,
        )
        if empty_match is not None and empty_match.status == PENDING:
            digests_upd: Dict[str, Optional[str]] = {}
            for ch in cleaned["changes"] + [c for o in cleaned["options"] for c in o["changes"]]:
                txt = _current_page_text(memory, ch["page"])
                digests_upd[ch["page"]] = guard.digest(txt) if txt is not None else None
            empty_match.author, empty_match.when = from_author, now.strftime("%Y-%m-%d %H:%M")
            empty_match.title, empty_match.why, empty_match.pages = cleaned["title"], cleaned["why"], cleaned["pages"]
            empty_match.changes, empty_match.options, empty_match.conflicts, empty_match.digests = (
                cleaned["changes"],
                cleaned["options"],
                cleaned["conflicts"],
                digests_upd,
            )
            _save(memory, empty_match)
            advisory_pending.pop(empty_match.key, None)
            by_topic = {t: p for t, p in by_topic.items() if p is not empty_match}
            saved.append(empty_match)
            continue
        if prev_status.get(key) == PENDING:
            discarded.append("Proposal %d skipped: an identical proposal is already pending." % idx)
            continue
        if prev_status.get(key) == REJECTED:
            discarded.append("Proposal %d skipped: an identical proposal was previously rejected." % idx)
            continue
        if limit is not None and len(saved) >= limit:
            discarded.append("Proposal %d skipped: reached limit of %d proposals per review." % (idx, limit))
            continue

        digests: Dict[str, Optional[str]] = {}
        for ch in cleaned["changes"] + [c for o in cleaned["options"] for c in o["changes"]]:
            txt = _current_page_text(memory, ch["page"])
            digests[ch["page"]] = guard.digest(txt) if txt is not None else None
        prop = Proposal(
            id=_new_id(memory, now, used_ids),
            when=now.strftime("%Y-%m-%d %H:%M"),
            author=from_author,
            kind=cleaned["kind"],
            title=cleaned["title"],
            why=cleaned["why"],
            pages=cleaned["pages"],
            changes=cleaned["changes"],
            digests=digests,
            key=key,
            options=cleaned["options"],
            conflicts=cleaned["conflicts"],
        )
        _save(memory, prop)
        prev_status[key] = PENDING
        saved.append(prop)
    return Received(saved, discarded)


# --- Accepting & rejecting ---

def _require_pending(memory: Path, proposal_id: str, author: str) -> Tuple[Optional[Proposal], str]:
    err = guard.check_memory(Path(memory)) or guard.check_author_slug(author)
    if err:
        return None, err
    prop = get_proposal(memory, proposal_id)
    if prop is None:
        return None, "No proposal found with id %s." % proposal_id
    if prop.status != PENDING:
        return None, "Proposal '%s' is already %s." % (prop.title, prop.status)
    return prop, ""


def _resolve(
    memory: Path,
    prop: Proposal,
    status: str,
    author: str,
    note: str,
    ids: List[str],
    now: datetime,
    extra: Optional[dict] = None,
) -> None:
    prop.status = status
    prop.resolved = {"when": now.strftime("%Y-%m-%d %H:%M"), "by": author, "note": note, "ids": ids}
    prop.resolved.update(extra or {})
    _save(memory, prop)


def _accept(
    memory: Path,
    proposal_id: str,
    author: str,
    now: Optional[datetime] = None,
    option: Optional[int] = None,
    bodies: Optional[Dict[str, str]] = None,
    bases: Optional[Dict[str, str]] = None,
) -> Result:
    """Apply a pending proposal atomically change-by-change via `guard.note`, rolling back on failure.

    `bodies` holds what the person corrected before applying: per page, the body to write instead of the proposed
    one. `bases` holds the body they were looking at while correcting it: if the page changed meanwhile, nothing is
    overwritten. Without a base, a corrected page must still match the proposal's digest."""
    memory = Path(memory)
    now = now or datetime.now()
    prop, err = _require_pending(memory, proposal_id, author)
    if prop is None:
        return Result(False, err)

    changes, chosen_title = prop.changes, ""
    if prop.options:
        if not isinstance(option, int) or isinstance(option, bool) or not 1 <= option <= len(prop.options):
            choices = "; ".join("%d) %s" % (i, o.get("title", "")) for i, o in enumerate(prop.options, 1))
            return Result(False, "This proposal has multiple options. Choose one: %s." % choices)
        changes = prop.options[option - 1]["changes"]
        chosen_title = str(prop.options[option - 1].get("title", ""))

    # Only a change that carries the whole body depends on how the page looked: it would overwrite anything written
    # since. Appending a line or replacing one applies to today's page; otherwise accepting one of several proposals
    # for the same page left the others stale.
    whole = {c["page"] for c in changes if "body" in c}
    edited_pages: List[str] = []
    if bodies:
        changes = [dict(c) for c in changes]
        for ch in changes:
            override = bodies.get(ch["page"])
            if isinstance(override, str) and override.strip() and override.strip() != str(ch.get("body") or "").strip():
                ch["body"] = redact(override)[0]
                for k in ("append", "replace", "with_line", "until"):
                    ch.pop(k, None)
                edited_pages.append(ch["page"])
    for name in edited_pages:
        current, base = _current_page_text(memory, name), (bases or {}).get(name)
        if not isinstance(base, str):
            whole.add(name)
        elif current is not None and pg.read_text(name, current).body.strip() != base.strip():
            return Result(False, "Page '%s' changed while you were editing it, so nothing was applied. Reload and "
                                 "edit it again." % name)

    for name in sorted(n for n in whole if n in prop.digests):
        txt = _current_page_text(memory, name)
        if (guard.digest(txt) if txt is not None else None) != prop.digests[name]:
            msg = "Page '%s' changed after this proposal was created and can no longer be applied cleanly." % name
            _resolve(memory, prop, STALE, author, msg, [], now)
            return Result(False, msg)

    applied_ids: List[str] = []
    modified_pages: List[str] = []
    why = "Proposal %s: %s" % (prop.id, prop.title)
    if chosen_title:
        why += " — " + chosen_title

    for ch in changes:
        res = guard.note(
            memory,
            ch["page"],
            author,
            ch.get("body"),
            append=ch.get("append"),
            summary=ch.get("summary"),
            locations=ch.get("locations"),
            aliases=ch.get("aliases"),
            section=ch.get("section"),
            superseded_by=ch.get("superseded_by"),
            replace=ch.get("replace"),
            with_line=ch.get("with_line"),
            until=ch.get("until"),
            why=why,
            requested=True,
            now=now,
        )
        if not res.ok:
            for prev_id in reversed(applied_ids):
                guard.undo(memory, prev_id, author, now=now)
            return Result(False, "Could not apply proposal '%s': %s" % (prop.title, res.message))
        if res.id:
            applied_ids.append(res.id)
            if ch["page"] not in modified_pages:
                modified_pages.append(ch["page"])

    extra: dict = {}
    if chosen_title:
        extra["option"] = chosen_title
    if edited_pages:
        extra["edited"] = edited_pages
    _resolve(memory, prop, ACCEPTED, author, "", applied_ids, now, extra)
    if not changes:
        msg = "Reviewed: %s. No pages modified." % prop.title
    elif not modified_pages:
        msg = "Applied: %s. No pages changed (content was already identical)." % prop.title
    else:
        msg = "Applied: %s%s. Updated %d %s." % (
            prop.title,
            " ('%s')" % chosen_title if chosen_title else "",
            len(modified_pages),
            "page" if len(modified_pages) == 1 else "pages",
        )
    return Result(True, msg, ids=applied_ids)


def _reject(
    memory: Path,
    proposal_id: str,
    author: str,
    note: str = "",
    now: Optional[datetime] = None,
) -> Result:
    memory = Path(memory)
    now = now or datetime.now()
    prop, err = _require_pending(memory, proposal_id, author)
    if prop is None:
        return Result(False, err)
    note = " ".join(redact(note or "")[0].split())
    _resolve(memory, prop, REJECTED, author, note, [], now)
    line = "By %s. Rejected proposal %s." % (author, prop.id)
    if note:
        line += " " + note
    guard.append_log(memory, "reject", prop.title, line, now=now)
    return Result(True, "Rejected: %s." % prop.title)


# --- Serialized access ---

def _with_proposals_lock(memory: Path):
    return guard.lock(Path(memory), layout.proposals_lock_path(Path(memory)))


def receive(
    memory: Path,
    raw_list: List[dict],
    from_author: str,
    now: Optional[datetime] = None,
    limit: Optional[int] = None,
    distinct: bool = False,
) -> Received:
    try:
        with _with_proposals_lock(memory):
            return _receive(memory, raw_list, from_author, now=now, limit=limit, distinct=distinct)
    except guard.BusyError:
        return Received([], ["Skipped: another process is currently saving proposals; please try again."])


def accept(
    memory: Path,
    proposal_id: str,
    author: str,
    now: Optional[datetime] = None,
    option: Optional[int] = None,
    bodies: Optional[Dict[str, str]] = None,
    bases: Optional[Dict[str, str]] = None,
) -> Result:
    try:
        with _with_proposals_lock(memory):
            return _accept(memory, proposal_id, author, now=now, option=option, bodies=bodies, bases=bases)
    except guard.BusyError:
        return Result(False, "Could not apply: another process is updating proposals; please try again.")


def reject(
    memory: Path,
    proposal_id: str,
    author: str,
    note: str = "",
    now: Optional[datetime] = None,
) -> Result:
    try:
        with _with_proposals_lock(memory):
            return _reject(memory, proposal_id, author, note=note, now=now)
    except guard.BusyError:
        return Result(False, "Could not reject: another process is updating proposals; please try again.")


receive.__doc__ = _receive.__doc__
accept.__doc__ = _accept.__doc__
reject.__doc__ = _reject.__doc__

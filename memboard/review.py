"""Memory consolidation review: build a review prompt for an agent and ingest its JSON proposals.

Never calls an LLM directly. Either the owner pastes the prompt into an agent session manually, or
runs the configured `review.command` from the CLI (`memboard review --run`).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

from . import config, graph, guard, health, layout, proposals
from . import page as pg
from .proposals import KINDS, MAX_OPTIONS, Received
from .redact import redact

REVIEWS_LOG = "reviews.jsonl"
_BLOCK_RE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\r?\n(.*?)```", re.S)

_EXAMPLE = [{
    "kind": "duplicate",
    "title": "Merge 'Topic One' and 'Topic Two', which describe the same rule",
    "why": "topic-one states 'reports ship Mondays' and topic-two states 'reports are sent every Monday'.",
    "pages": ["topic-one", "topic-two"],
    "changes": [
        {"page": "topic-one", "body": "# Topic One\n\nReports ship Mondays.\n"},
        {"page": "topic-two", "superseded_by": "topic-one"},
    ],
}]


def _kb(num_bytes: int) -> str:
    return "%.1f" % (num_bytes / 1024.0)


def _names_list(names: List[str]) -> str:
    return ", ".join(names) if names else "none"


def _reviews_log_file(memory: Path) -> Path:
    preferred = layout.reviews_log_path(memory)
    if preferred.exists():
        return preferred
    legacy_suenos = layout.proposals_dir(memory) / "suenos.jsonl"
    if legacy_suenos.is_file():
        return legacy_suenos
    return preferred


def prompt(memory: Path, home: Optional[Path] = None, full: bool = False,
           now: Optional[datetime] = None) -> str:
    """Build the consolidation review prompt from `memory` contents only."""
    memory = Path(memory)
    now = now or datetime.now()
    limit = int(config.get(memory, "review.max_proposals", home))
    all_pages = pg.pages(memory)
    idx = pg.read_index(memory)
    net = graph.from_pages(memory, all_pages, idx)
    report = health.check(memory, today=now.date())
    rejected = [p.title for p in proposals.list_proposals(memory, proposals.REJECTED)]
    pending = [p.title for p in proposals.list_proposals(memory, proposals.PENDING)]

    rules_name = layout.rules_path(memory).name
    index_name = layout.index_path(memory).name
    pages_name = layout.pages_dir(memory).name

    lines = [
        "# Memory Review",
        "",
        "Review this shared plain-text memory and propose improvements. Never edit files directly: submit only "
        "concrete proposals for the owner to approve or reject.",
        "",
        "## Location",
        "",
        "Memory folder: %s" % memory,
        "",
        "Read `%s` first for rules, then `%s` for the map, and open pages under `%s/` to verify evidence."
        % (rules_name, index_name, pages_name),
        "",
        "## What to look for",
        "",
        "- duplicate: two pages state the same facts or cover the same subject. Propose merging into one (`body`), "
        "adding alternate names to `aliases`, and setting `superseded_by` on the retired page.",
        "- contradiction: two pages disagree. Cite exact quotes in `conflicts` (`page`, `says`). Provide clear "
        "updates in `changes`, or 2-%d choices in `options` (recommended option first)." % MAX_OPTIONS,
        "- outdated: stale facts, past dates, or tasks already marked complete elsewhere.",
        "- missing: recurring concepts referenced across pages without their own page, or pages missing basics.",
        "- cleanup: oversized pages to split, misplaced index sections, or vague summaries.",
        "- other: anything else worth improving.",
        "",
        "## Rules",
        "",
        "- Cite concrete evidence (page names and exact quotes) in every proposal.",
        "- Highest impact first, at most %d proposals." % limit,
        "- Avoid cosmetic rewrites; propose changes that increase accuracy or clarity.",
        "- Never include literal secrets, API keys, or passwords.",
        "- Do not repeat previously rejected or already pending proposals.",
        "  - Rejected: %s" % ("; ".join("'%s'" % t for t in rejected) if rejected else "none"),
        "  - Pending: %s" % ("; ".join("'%s'" % t for t in pending) if pending else "none"),
        "",
        "## Pages",
        "",
    ]
    if net.nodes:
        for name, node in sorted(net.nodes.items()):
            lines.append("- %s — %s · %s KB · updated %s · section: %s" % (
                name, node.summary or "(no summary)", _kb(node.bytes),
                node.updated or "(undated)", node.section or "(unindexed)",
            ))
    else:
        lines.append("Memory currently has no pages.")
    broken = sorted(set("%s -> [[%s]]" % pair for pair in net.broken))
    lines += [
        "",
        "## Structural findings",
        "",
        "- Broken wiki-links: %s" % _names_list(broken),
        "- Unindexed pages: %s" % _names_list(report.unindexed),
        "- Unreferenced pages (no incoming links): %s" % _names_list(net.unreferenced()),
        "",
        "## Response format",
        "",
        "Reply ONLY with a JSON array (no prose before or after). Each item is an object with:",
        "",
        "- `kind`: one of %s." % ", ".join(KINDS),
        "- `title`: one-line summary of the proposed change.",
        "- `why`: explanation citing evidence.",
        "- `pages`: affected page slugs (without `.md`).",
        "- `changes`: concrete edits ready to apply.",
        "- `options`: instead of `changes`, 2 to %d alternatives each with `title`, optional `note`, and `changes`." % MAX_OPTIONS,
        "- `conflicts`: optional list of `{\"page\": ..., \"says\": ...}` quotes when pages disagree.",
        "",
        "Each change carries `page` plus edits: `body` (full body starting at `# Title`, no frontmatter) or "
        "`append` (never both), `summary`, `section`, `locations`, `aliases`, and `superseded_by`.",
        "",
        "Example:",
        "",
        "```json",
        json.dumps(_EXAMPLE, ensure_ascii=False, indent=1),
        "```",
        "",
        "If nothing needs changing, reply `[]`.",
    ]
    if full:
        lines += ["", "## Full page contents", ""]
        pdir = layout.pages_dir(memory)
        for name in sorted(all_pages):
            fpath = pdir / (name + ".md")
            lines += ["===== %s/%s.md =====" % (pages_name, name), guard.read_text_file(fpath).rstrip("\n"), ""]
    return "\n".join(lines).rstrip("\n") + "\n"


def _parse_list(text: str) -> Optional[list]:
    try:
        val = json.loads(text)
    except ValueError:
        return None
    return val if isinstance(val, list) else None


def extract_json(text: str) -> Optional[list]:
    """Extract a JSON array from plain JSON, fenced code block, or surrounding prose."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    direct = _parse_list(text)
    if direct is not None:
        return direct
    for m in _BLOCK_RE.finditer(text):
        parsed = _parse_list(m.group(1).strip())
        if parsed is not None:
            return parsed
    start, end = text.find("["), text.rfind("]")
    if start != -1 and end > start:
        return _parse_list(text[start:end + 1])
    return None


def _log_review(memory: Path, from_author: str, received: Received, now: datetime) -> None:
    log_path = layout.reviews_log_path(memory)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "when": now.strftime("%Y-%m-%d %H:%M"),
        "from": from_author,
        "saved": len(received.saved),
        "discarded": len(received.discarded),
    }
    with open(str(log_path), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    n = len(received.saved)
    guard.append_log(
        memory, "review", "Memory review",
        "By %s. Memory review left %d proposal%s." % (from_author, n, "" if n == 1 else "s"),
        now=now,
    )


def receive_response(memory: Path, text: str, from_author: str, now: Optional[datetime] = None) -> Received:
    """Validate and save proposals from an agent review response, and log the review."""
    memory = Path(memory)
    now = now or datetime.now()
    err = guard.check_memory(memory)
    if err:
        return Received([], [err])
    raw_list = extract_json(text or "")
    if raw_list is None:
        received = Received([], ["Response did not contain a valid JSON proposal list."])
    else:
        limit = int(config.get(memory, "review.max_proposals"))
        received = proposals.receive(memory, raw_list, from_author, now=now, limit=limit)
    _log_review(memory, from_author, received, now)
    return received


def split_command(command: str) -> List[str]:
    if os.name != "nt":
        return shlex.split(command)
    parts = shlex.split(command, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]


def run(memory: Path, command: str, from_author: str = "review", timeout: int = 900,
        home: Optional[Path] = None, now: Optional[datetime] = None) -> Tuple[Optional[Received], str]:
    """Run the configured review agent command on the prompt via stdin without shell, and ingest its output."""
    memory = Path(memory)
    err = guard.check_memory(memory)
    if err:
        return None, err
    try:
        argv = split_command(command or "")
    except ValueError:
        return None, "Could not parse `review.command`: check quotes."
    if not argv:
        return None, "No review command configured (`review.command`). Pass the prompt to an agent manually instead."
    body = prompt(memory, home=home, now=now)
    try:
        proc = subprocess.run(
            argv, input=body, cwd=str(memory), timeout=timeout, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, universal_newlines=True, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        return None, "Review command '%s' not found; check `review.command`." % argv[0]
    except subprocess.TimeoutExpired:
        return None, "Review command timed out after %d seconds." % timeout
    except (OSError, ValueError) as run_err:
        return None, "Could not execute review command (%s)." % run_err.__class__.__name__
    if proc.returncode != 0:
        detail = redact((proc.stderr or "").strip()[:300])[0]
        msg = "Review command exited with code %d" % proc.returncode
        return None, msg + (": " + detail if detail else ".")
    received = receive_response(memory, proc.stdout or "", from_author, now=now)
    n, m = len(received.saved), len(received.discarded)
    msg = "Review left %d proposal%s." % (n, "" if n == 1 else "s")
    if m:
        msg += " %d rejected as invalid or duplicate." % m
    return received, msg


def _normalize_review_record(raw: dict) -> dict:
    return {
        "when": raw.get("when", raw.get("cuando", "")),
        "from": raw.get("from", raw.get("de", "")),
        "saved": raw.get("saved", raw.get("guardadas", 0)),
        "discarded": raw.get("discarded", raw.get("descartadas", 0)),
    }


def latest(memory: Path) -> Optional[dict]:
    """Return metadata from the most recent consolidation review, or `None`."""
    fpath = _reviews_log_file(Path(memory))
    if not fpath.is_file():
        return None
    found = None
    for line in guard.read_text_file(fpath).splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            found = _normalize_review_record(rec)
    return found

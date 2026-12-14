"""Update a single fact on a page without losing what used to be true.

The superseded line is not erased: it moves under `## Before` with the date it stopped applying
(`- Until YYYY-MM-DD: ...`), and the new line takes its place (or is omitted when retiring a fact
with no replacement). Pure string transformation; does not touch disk.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import List, Optional, Tuple

from . import page as pg

MAX_SAMPLES = 3
MAX_SAMPLE_CHARS = 70

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}(\s|$)")
_TOP_HEADING_RE = re.compile(r"^#{1,2}(\s|$)")
_BEFORE_RE = re.compile(r"^##\s+(?:before|antes)\s*#*\s*$")
_PREFIX_RE = re.compile(r"^(\s*)((?:[-*+]|\d+[.)])\s+)?")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_EXPIRES_RE = re.compile(
    r"\s*\(\s*(?:expires|until|vence|hasta)\s+(?:on\s+|el\s+)?(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4})\s*\)"
    r"\s*([.,;:]?)\s*$",
    re.IGNORECASE,
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class NoMatch(ValueError):
    """The snippet fails to uniquely identify a single candidate line (matches zero or multiple lines)."""


def _flat(text: str) -> str:
    return " ".join(pg.normalize(text).split())


def _shorten(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_SAMPLE_CHARS else text[:MAX_SAMPLE_CHARS - 1].rstrip() + "…"


def validate_date(until: str) -> None:
    """Raise `ValueError` if `until` is not a valid calendar date in `YYYY-MM-DD` format."""
    valid = isinstance(until, str) and bool(_DATE_RE.match(until.strip()))
    if valid:
        try:
            datetime.strptime(until.strip(), "%Y-%m-%d")
        except ValueError:
            valid = False
    if not valid:
        raise ValueError("Invalid date '%s': expected YYYY-MM-DD, for example 2026-12-07." % until)


def _scan_lines(lines: List[str]) -> Tuple[List[bool], List[Tuple[int, int]]]:
    """Identify matchable lines (outside code fences, outside `## Before`, not headings) and `## Before` spans."""
    candidates: List[bool] = []
    before_spans: List[Tuple[int, int]] = []
    in_code = False
    start: Optional[int] = None
    for idx, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_code = not in_code
            candidates.append(False)
            continue
        if in_code:
            candidates.append(False)
            continue
        if _TOP_HEADING_RE.match(line):
            if start is not None:
                before_spans.append((start, idx))
                start = None
            if _BEFORE_RE.match(pg.normalize(line.strip())):
                start = idx
        candidates.append(start is None and not _HEADING_RE.match(line) and bool(line.strip()))
    if start is not None:
        before_spans.append((start, len(lines)))
    return candidates, before_spans


def _find_unique(lines: List[str], candidates: List[bool], old_snippet: str) -> int:
    needle = _flat(old_snippet or "")
    if not needle:
        raise NoMatch("Missing text for the line to replace: pass a snippet that identifies it.")
    matches = [i for i, line in enumerate(lines) if candidates[i] and needle in _flat(line)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise NoMatch(
            "No line on the page matches '%s' (headings, code blocks, and 'Before' are excluded). "
            "Pass a snippet taken directly from the line as written on the page." % _shorten(old_snippet)
        )
    samples = "; ".join("'%s'" % _shorten(lines[i]) for i in matches[:MAX_SAMPLES])
    more = " and %d more" % (len(matches) - MAX_SAMPLES) if len(matches) > MAX_SAMPLES else ""
    raise NoMatch(
        "'%s' matches %d lines: %s%s. Pass a longer snippet that matches only one."
        % (_shorten(old_snippet), len(matches), samples, more)
    )


def _format_new_line(old_line: str, new_line: str) -> str:
    prefix_match = _PREFIX_RE.match(new_line)
    if prefix_match and prefix_match.group(0):
        return new_line.rstrip()
    old_prefix = _PREFIX_RE.match(old_line)
    return (old_prefix.group(0) if old_prefix else "") + new_line.strip()


def _format_before_entry(old_line: str, until: str) -> str:
    prefix = _PREFIX_RE.match(old_line)
    content = old_line[prefix.end() if prefix else 0:].strip()
    content = _EXPIRES_RE.sub(lambda m: m.group(1), content).rstrip()
    return "- Until %s: %s" % (until, content)


def _remove_line(lines: List[str], idx: int) -> None:
    del lines[idx]
    blank_above = idx == 0 or not lines[idx - 1].strip()
    blank_below = idx >= len(lines) or not lines[idx].strip()
    if blank_above and blank_below:
        if idx < len(lines):
            del lines[idx]
        elif idx > 0:
            del lines[idx - 1]


def _insert_into_before(lines: List[str], span: Tuple[int, int], entry: str) -> None:
    heading_idx, end_idx = span
    for idx in range(heading_idx + 1, end_idx):
        if _BULLET_RE.match(lines[idx]):
            lines.insert(idx, entry)
            return
    last_nonblank = heading_idx
    for idx in range(heading_idx + 1, end_idx):
        if lines[idx].strip():
            last_nonblank = idx
    inserted = ["", entry]
    if end_idx < len(lines):
        inserted.append("")
    lines[last_nonblank + 1:end_idx] = inserted


def replace_fact(body: str, old_snippet: str, new_line: Optional[str], until: str) -> str:
    """Replace the unique line matching `old_snippet` with `new_line` (or remove it if `None`) and prepend
    `- Until <until>: <old>` under `## Before` (creating `## Before` at the end if absent)."""
    validate_date(until)
    until = until.strip()
    if new_line is not None:
        new_line = new_line.strip("\r\n")
        if "\n" in new_line or "\r" in new_line:
            raise ValueError("Replacement line must be a single line without line breaks.")
        if not new_line.strip():
            raise ValueError(
                "Replacement line is empty. To retire a fact without a replacement, omit `--with`."
            )

    lines = body.splitlines()
    candidates, before_spans = _scan_lines(lines)
    target_idx = _find_unique(lines, candidates, old_snippet)
    old_line = lines[target_idx]
    entry = _format_before_entry(old_line, until)

    def _apply_line_change() -> None:
        if new_line is None:
            _remove_line(lines, target_idx)
        else:
            lines[target_idx] = _format_new_line(old_line, new_line)

    if before_spans:
        span = before_spans[0]
        if span[0] > target_idx:
            _insert_into_before(lines, span, entry)
            _apply_line_change()
        else:
            _apply_line_change()
            _, updated_spans = _scan_lines(lines)
            _insert_into_before(lines, updated_spans[0], entry)
    else:
        _apply_line_change()
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ([""] if lines else []) + ["## Before", "", entry]

    return "\n".join(lines) + ("\n" if body.endswith("\n") else "")

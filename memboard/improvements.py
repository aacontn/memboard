"""Deterministic, rule-based improvement suggestions from inspecting agent instruction files."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .instructions import AgentLoad, InstructionFile, ScanResult

SHORTEN_HINT = (
    " `memboard shorten` shows which sections are already in memory and prepares a safely shortened version "
    "with a backup and undo."
)


@dataclass
class Improvement:
    key: str
    issue: str
    suggestion: str
    where: List[str] = field(default_factory=list)


def _kb(num_bytes: int) -> str:
    return "%.1f KB" % (num_bytes / 1024)


_EMPTY_LOAD = AgentLoad()


def _with_text(files: Dict[str, InstructionFile]) -> Dict[str, InstructionFile]:
    return {name: f for name, f in files.items() if f.exists and not f.pointer_only and f.bytes > 0}


def _is_plugged(f: InstructionFile) -> bool:
    from .plug import plugged_memory
    return bool(f.real and plugged_memory(Path(f.real)))


def propose(scan_result: ScanResult, home: Optional[Path] = None) -> List[Improvement]:
    """Compute actionable improvements from a `ScanResult`. Read-only."""
    spec_by_id = {s["id"]: s for s in scan_result.specs}
    present = [a for a in scan_result.agents if a.installed]
    out: List[Improvement] = []

    # 1. Agent truncates instructions exceeding total or per-file byte caps.
    for agent in present:
        where, personal_files = [], []
        if agent.max_bytes:
            if agent.personal.files and agent.personal.bytes > agent.max_bytes:
                where.append("personal instruction file: %s (%s truncated)" % (
                    _kb(agent.personal.bytes), _kb(agent.personal.bytes - agent.max_bytes)))
                personal_files += agent.personal.files
            for project in scan_result.projects:
                load = project.loads.get(agent.id)
                if load and load.bytes > agent.max_bytes:
                    where.append("%s: %s (%s truncated)" % (
                        project.name, _kb(load.bytes), _kb(load.bytes - agent.max_bytes)))
        per_file = agent.max_file_bytes
        if per_file:
            seen = set()
            candidates = [("personal instruction file", f, True) for f in agent.personal.files]
            candidates += [
                (p.name, f, False)
                for p in scan_result.projects
                for f in p.loads.get(agent.id, _EMPTY_LOAD).files
            ]
            for label, f, is_personal in candidates:
                if f.bytes > per_file and (label, f.real) not in seen:
                    seen.add((label, f.real))
                    where.append("%s: `%s` is %s (%s over limit)" % (
                        label, Path(f.path).name, _kb(f.bytes), _kb(f.bytes - per_file)))
                    if is_personal:
                        personal_files.append(f)
        if where:
            if agent.max_bytes and per_file:
                cap_desc = "above %s total across loaded files, or %s in a single file" % (
                    _kb(agent.max_bytes), _kb(per_file))
            elif agent.max_bytes:
                cap_desc = "above %s total across loaded files (configurable in its settings)" % _kb(agent.max_bytes)
            else:
                cap_desc = "above %s per file" % _kb(per_file)
            suggestion = "Shorten the file: keep core rules and move reference material or history into memory pages."
            if any(_is_plugged(f) for f in personal_files):
                suggestion += SHORTEN_HINT
            out.append(Improvement(
                "truncated",
                "%s truncates instructions %s and stops reading the rest." % (agent.name, cap_desc),
                suggestion, where,
            ))

    # 1b. Personal file plugged into a memory that already holds sections of it.
    if home is not None:
        from . import shorten
        seen_paths = set()
        where = []
        for agent in present:
            for f in agent.personal.files:
                if f.pointer_only or not f.real or f.real in seen_paths:
                    continue
                seen_paths.add(f.real)
                memory = shorten.plugged_memory_of(Path(f.real), home)
                if memory is None:
                    continue
                count, dup_bytes = shorten.already_in_memory(Path(f.real), memory, home)
                if count and shorten.worth_warning(dup_bytes):
                    where.append("`%s`: %d section%s, %s of %s" % (
                        shorten._display_path(Path(f.real), home),
                        count, "" if count == 1 else "s",
                        _kb(dup_bytes), _kb(f.bytes)))
        if where:
            out.append(Improvement(
                "already-in-memory",
                "Personal instruction files repeat sections already stored in memory: agents read them twice, and the copies will drift.",
                "Trim the file down to essential rules that must hold even when the memory folder is unavailable." + SHORTEN_HINT,
                where,
            ))

    # 2. Installed agent reads nothing in projects that do have instruction files.
    for agent in present:
        where = [
            p.name for p in scan_result.projects
            if _with_text(p.files) and not p.loads[agent.id].files
        ]
        if where:
            out.append(Improvement(
                "unread",
                "%s does not read instructions in %d project%s that define them." % (
                    agent.name, len(where), "" if len(where) == 1 else "s"),
                spec_by_id[agent.id].get("if_unread", "Check which instruction filename this agent looks for."),
                where,
            ))

    # 3. Multiple distinct instruction files with independent text in the same project.
    where = []
    for project in scan_result.projects:
        own = _with_text(project.files)
        real_paths = {f.real for f in own.values()}
        if len(real_paths) > 1:
            where.append("%s: %s" % (project.name, " and ".join(
                "%s (%s)" % (name, _kb(f.bytes)) for name, f in own.items())))
    if where:
        out.append(Improvement(
            "two-sources",
            "Some projects maintain separate instruction files with independent prose that can drift out of sync.",
            "Keep a single source of truth (`AGENTS.md` is read by most agents) and import or symlink the others.",
            where,
        ))

    # 4. Broken imports or symlinks.
    where = []
    all_files = [(a.name, f) for a in present for f in a.personal.files]
    all_files += [(p.name, f) for p in scan_result.projects for f in p.files.values()]
    for owner_label, f in all_files:
        for broken in f.broken_imports:
            where.append("%s: `%s` imports missing `%s`" % (owner_label, f.path, broken))
        if f.symlink_to and not f.exists:
            where.append("%s: `%s` points to missing `%s`" % (owner_label, f.path, f.symlink_to))
    if where:
        out.append(Improvement(
            "broken",
            "Broken imports or symlinks cause agents to silently miss instructions.",
            "Fix the target path or remove the dead reference.",
            sorted(set(where)),
        ))

    # 5. Project instruction files duplicate long paragraphs from personal files.
    personal_paras = set()
    for agent in present:
        for f in agent.personal.files:
            personal_paras.update(f.paragraphs)
    where = []
    for project in scan_result.projects:
        dups = set()
        for f in project.files.values():
            dups.update(h for h in f.paragraphs if h in personal_paras)
        if dups:
            where.append("%s: %d paragraph%s" % (project.name, len(dups), "" if len(dups) == 1 else "s"))
    if where:
        out.append(Improvement(
            "duplicates",
            "Projects duplicate paragraphs already present in the personal instruction file.",
            "Remove duplicates from project files so global rules stay in one place.",
            where,
        ))

    # 6. Files longer than recommended line threshold.
    for agent in present:
        rec = spec_by_id[agent.id].get("recommended_lines")
        if not rec:
            continue
        too_long = {}
        for f in agent.personal.files:
            if f.lines > rec:
                too_long[f.real] = (f.lines, "personal instruction file")
        for project in scan_result.projects:
            for f in project.loads[agent.id].files:
                if f.lines > rec:
                    too_long[f.real] = (f.lines, project.name)
        if too_long:
            ranked = sorted(too_long.values(), reverse=True)
            suggestion = (
                "Start with the longest files: keep concise rules and move background knowledge to memory pages."
            )
            if any(f.lines > rec and _is_plugged(f) for f in agent.personal.files):
                suggestion += SHORTEN_HINT
            out.append(Improvement(
                "long",
                "%s recommends under %d lines per instruction file (%d file%s exceed this)." % (
                    agent.name, rec, len(ranked), "" if len(ranked) == 1 else "s"),
                suggestion,
                ["%s: %d lines" % (label, lines) for lines, label in ranked],
            ))

    # 7. Redundant pointer files (`CLAUDE.md` only importing `AGENTS.md` when fallback handles it).
    where = []
    for project in scan_result.projects:
        for agent in present:
            fallbacks = (spec_by_id[agent.id].get("project") or {}).get("fallback", [])
            for name, f in project.files.items():
                if f.pointer_only and len(f.imports) == 1:
                    for fb in fallbacks:
                        target = project.files.get(fb)
                        if target and target.real == f.imports[0] and project.name not in where:
                            where.append(project.name)
    if where:
        out.append(Improvement(
            "redundant-bridge",
            "%d project%s contain a pointer file importing `AGENTS.md` even though %s reads `AGENTS.md` directly." % (
                len(where), "" if len(where) == 1 else "s", "Claude Code"),
            "Optional cleanup: harmless to keep for older versions, safe to delete if all agents are up to date.",
            where,
        ))

    # 8. Projects without instructions.
    where = [p.name for p in scan_result.projects if not _with_text(p.files)]
    if where:
        out.append(Improvement(
            "no-instructions",
            "%d project%s have no project-level instructions (agents rely solely on personal rules)." % (
                len(where), "" if len(where) == 1 else "s"),
            "Leave archived projects untouched; add a short `AGENTS.md` to active ones.",
            where,
        ))

    # 9. Installed agent without personal instruction file.
    where = [a.name for a in present if not a.personal.files and (spec_by_id[a.id].get("personal") or {})]
    if where:
        out.append(Improvement(
            "no-personal",
            "Some installed agents have no personal instruction file.",
            "Point them to the shared personal instruction file read by your other agents.",
            where,
        ))
    return out

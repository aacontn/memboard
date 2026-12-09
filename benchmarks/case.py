"""Load, validate, and sequence synthetic benchmark cases (`cases/` and `hard-cases/`).

Accepts both English keys (`folder`, `files`, `sessions`, `questions`, `secrets`, `day`, `message`,
`kind`, `explicit`, `accept`, `reject`) and the original Spanish corpus JSON keys (`carpeta`,
`archivos`, `sesiones`, `preguntas`, `claves`, `dia`, `mensaje`, `tipo`, `explicito`, `acepta`,
`rechaza`) so the 38 synthetic evaluation fixtures load without altering their expected judge tokens.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional

from . import CASES, judge

KINDS = (
    "fact", "changed-fact", "before", "rule", "resume", "multi-session",
    "alias", "abstain", "other-project", "secret", "expired",
)
_LEGACY_KINDS = {
    "dato": "fact",
    "dato-cambiado": "changed-fact",
    "antes": "before",
    "regla": "rule",
    "retomar": "resume",
    "varias-sesiones": "multi-session",
    "alias": "alias",
    "abstenerse": "abstain",
    "otro-proyecto": "other-project",
    "clave": "secret",
    "vencido": "expired",
}
TAIL = "Responde en una línea. Si con lo que tienes no lo sabes, responde exactamente: NO LO SÉ."


@dataclass
class Step:
    """One agent invocation: either a work session or an evaluation question."""
    case: str
    phase: str                # "session" or "question"
    id: str
    message: str
    folder: str
    day: int = 0
    kind: Optional[str] = None
    explicit: Optional[bool] = None
    accept: tuple = ()
    reject: tuple = ()

    @property
    def key(self) -> tuple:
        return (self.case, self.phase, self.id)


def _norm_case(raw: dict) -> dict:
    """Normalize a raw JSON case dict into canonical English keys while preserving values."""
    sessions_raw = raw.get("sessions") if "sessions" in raw else raw.get("sesiones", [])
    questions_raw = raw.get("questions") if "questions" in raw else raw.get("preguntas", [])
    sessions_out = []
    for s in sessions_raw or []:
        row = {
            "day": s.get("day") if "day" in s else s.get("dia"),
            "message": s.get("message") if "message" in s else s.get("mensaje"),
        }
        if "folder" in s or "carpeta" in s:
            row["folder"] = s.get("folder") if "folder" in s else s.get("carpeta")
        sessions_out.append(row)
    questions_out = []
    for q in questions_raw or []:
        raw_kind = q.get("kind") if "kind" in q else q.get("tipo")
        kind = _LEGACY_KINDS.get(raw_kind, raw_kind)
        row = {
            "id": q.get("id"),
            "kind": kind,
            "explicit": q.get("explicit") if "explicit" in q else q.get("explicito"),
            "message": q.get("message") if "message" in q else q.get("mensaje"),
            "accept": q.get("accept") if "accept" in q else q.get("acepta", []),
            "reject": q.get("reject") if "reject" in q else q.get("rechaza", []),
        }
        if "folder" in q or "carpeta" in q:
            row["folder"] = q.get("folder") if "folder" in q else q.get("carpeta")
        questions_out.append(row)
    return {
        "id": raw.get("id"),
        "folder": raw.get("folder") if "folder" in raw else raw.get("carpeta"),
        "files": raw.get("files") if "files" in raw else raw.get("archivos", {}),
        "sessions": sessions_out,
        "questions": questions_out,
        "secrets": raw.get("secrets") if "secrets" in raw else raw.get("claves", []),
    }


def load(folder: Path = CASES, only: Optional[List[str]] = None) -> List[dict]:
    """Load cases from `folder` sorted by ID; fail if any requested ID in `only` is missing."""
    cases = [_norm_case(json.loads(path.read_text(encoding="utf-8"))) for path in sorted(Path(folder).glob("*.json"))]
    if only:
        missing = [cid for cid in only if cid not in {c.get("id") for c in cases}]
        if missing:
            raise ValueError("Unknown case IDs: %s" % ", ".join(missing))
        cases = [c for c in cases if c.get("id") in only]
    return sorted(cases, key=lambda c: c.get("id") or "")


def _is_relative_path(raw) -> bool:
    if not isinstance(raw, str) or not raw or raw.startswith("/") or "\\" in raw:
        return False
    return all(part not in ("", ".", "..") for part in PurePosixPath(raw).parts)


def validate(cases: List[dict]) -> List[str]:
    """Return a list of validation errors; empty when all cases are well-formed."""
    errors: List[str] = []
    seen = set()
    for raw in cases:
        case = _norm_case(raw)
        cid = case.get("id")
        if not cid or not isinstance(cid, str):
            errors.append("Found a case missing its `id`.")
            continue
        if cid in seen:
            errors.append("Duplicate case id '%s'." % cid)
        seen.add(cid)
        if not _is_relative_path(case.get("folder")):
            errors.append("%s: folder must be a relative path." % cid)
        for fname in case.get("files", {}):
            if not _is_relative_path(fname):
                errors.append("%s: file '%s' is not a relative path." % (cid, fname))
        if not case.get("sessions"):
            errors.append("%s: has no sessions." % cid)
        for idx, sess in enumerate(case.get("sessions", []), 1):
            if not isinstance(sess.get("day"), int) or not sess.get("message"):
                errors.append("%s: session %d requires integer day and message." % (cid, idx))
            if "folder" in sess and not _is_relative_path(sess["folder"]):
                errors.append("%s: session %d folder is not relative." % (cid, idx))
        qids = set()
        for q in case.get("questions", []):
            qid = q.get("id")
            where = "%s/%s" % (cid, qid)
            if not qid or qid in qids:
                errors.append("%s: question missing or duplicate id." % cid)
            qids.add(qid)
            if q.get("kind") not in KINDS:
                errors.append("%s: unknown question kind %r." % (where, q.get("kind")))
            if not isinstance(q.get("explicit"), bool):
                errors.append("%s: missing boolean `explicit`." % where)
            if not q.get("message"):
                errors.append("%s: missing question message." % where)
            if "folder" in q and not _is_relative_path(q["folder"]):
                errors.append("%s: folder is not relative." % where)
            if not q.get("accept"):
                errors.append("%s: missing `accept` patterns." % where)
            for expr in list(q.get("accept", [])) + list(q.get("reject", [])):
                try:
                    re.compile(expr)
                except (re.error, TypeError):
                    errors.append("%s: regex %r failed to compile." % (where, expr))
            try:
                accepts_unknown = judge.matches("NO LO SÉ.", q.get("accept", []))
            except (re.error, TypeError):
                continue
            if q.get("kind") == "abstain" and not accepts_unknown:
                errors.append("%s: abstain question must accept 'NO LO SÉ'." % where)
            if q.get("kind") != "abstain" and accepts_unknown:
                errors.append("%s: non-abstain question must not accept 'NO LO SÉ'." % where)
        if not isinstance(case.get("secrets", []), list):
            errors.append("%s: secrets must be a list." % cid)
    return errors


def sessions(cases: List[dict]) -> List[Step]:
    """Interleave all sessions by day, then by case ID."""
    steps: List[Step] = []
    for raw in cases:
        case = _norm_case(raw)
        for idx, sess in enumerate(case["sessions"], 1):
            steps.append(Step(
                case["id"], "session", "s%d" % idx, sess["message"],
                sess.get("folder") or case["folder"], day=sess["day"],
            ))
    return sorted(steps, key=lambda s: (s.day, s.case, int(s.id[1:])))


def questions(cases: List[dict]) -> List[Step]:
    """Return all evaluation questions appended with the one-line / abstain instruction."""
    steps: List[Step] = []
    for raw in cases:
        case = _norm_case(raw)
        for q in case.get("questions", []):
            steps.append(Step(
                case["id"], "question", q["id"], "%s\n\n%s" % (q["message"], TAIL),
                q.get("folder") or case["folder"], kind=q["kind"],
                explicit=q["explicit"], accept=tuple(q["accept"]), reject=tuple(q.get("reject", [])),
            ))
    return steps


def by_key(cases: List[dict]) -> Dict[tuple, Step]:
    return {s.key: s for s in questions(cases)}

"""LongMemEval dataset loading, deterministic stratified subset selection, and format converters."""
from __future__ import annotations

import json
import random
import re
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from . import SUBSET

TYPES = (
    "single-session-user",
    "single-session-assistant",
    "single-session-preference",
    "multi-session",
    "temporal-reasoning",
    "knowledge-update",
)
SEED = 20261207
PER_TYPE = 8
ABSTENTION = OrderedDict([
    ("multi-session", 2),
    ("temporal-reasoning", 2),
    ("knowledge-update", 1),
    ("single-session-user", 1),
])
DATASET_FILE = "longmemeval_s_cleaned.json"
_DATE_RE = re.compile(r"^\s*(\d{4})/(\d{1,2})/(\d{1,2})(?:\s*\(\w+\))?\s+(\d{1,2}):(\d{2})")


def is_abstention(question_id: str) -> bool:
    return str(question_id).endswith("_abs")


def parse_date(text: str) -> datetime:
    m = _DATE_RE.match(text or "")
    if not m:
        raise ValueError("Unrecognized LongMemEval date: %r" % text)
    y, mo, d, h, mi = (int(x) for x in m.groups())
    return datetime(y, mo, d, h, mi)


def load(path: Path) -> List[dict]:
    with Path(path).open(encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise ValueError("%s is not a JSON list of questions." % path)
    return data


def build_subset(questions: List[dict], seed: int = SEED, per_type: int = PER_TYPE,
                 abstention: Optional[Dict[str, int]] = None) -> List[str]:
    abstention = ABSTENTION if abstention is None else abstention
    rng = random.Random(seed)
    by_type: Dict[str, List[str]] = {}
    for qtype in TYPES:
        of_type = sorted(q["question_id"] for q in questions if q.get("question_type") == qtype)
        abs_ids = [i for i in of_type if is_abstention(i)]
        reg_ids = [i for i in of_type if not is_abstention(i)]
        n_abs = min(abstention.get(qtype, 0), len(abs_ids), per_type)
        picked = rng.sample(abs_ids, n_abs) + rng.sample(reg_ids, min(per_type - n_abs, len(reg_ids)))
        rng.shuffle(picked)
        by_type[qtype] = picked
    ordered: List[str] = []
    rounds = max((len(v) for v in by_type.values()), default=0)
    for r in range(rounds):
        for qtype in TYPES:
            if r < len(by_type.get(qtype, [])):
                ordered.append(by_type[qtype][r])
    return ordered


def save_subset(ids: List[str], questions: List[dict], path: Path = SUBSET) -> None:
    types = {q["question_id"]: q["question_type"] for q in questions}
    counts: Dict[str, int] = {}
    for qid in ids:
        counts[types[qid]] = counts.get(types[qid], 0) + 1
    payload = {
        "source": "xiaowu0162/longmemeval-cleaned · %s" % DATASET_FILE,
        "seed": SEED,
        "by_type": counts,
        "abstention": sum(1 for i in ids if is_abstention(i)),
        "ids": ids,
    }
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def read_subset(path: Path = SUBSET) -> List[str]:
    return list(json.loads(Path(path).read_text(encoding="utf-8"))["ids"])


def sessions(question: dict) -> List[dict]:
    out = []
    for pos, (sid, when, turns) in enumerate(zip(
        question["haystack_session_ids"], question["haystack_dates"], question["haystack_sessions"]
    )):
        msgs = [{"role": t.get("role"), "content": t.get("content") or ""} for t in turns
                if t.get("role") in ("user", "assistant")]
        out.append({
            "id": str(sid),
            "date": parse_date(when).isoformat(),
            "date_text": when,
            "pos": pos,
            "messages": msgs,
        })
    out.sort(key=lambda s: (s["date"], s["pos"]))
    return out


def claude_jsonl(session: dict, folder: str) -> str:
    start = datetime.fromisoformat(session["date"])
    lines = []
    for idx, msg in enumerate(session["messages"]):
        ts = (start + timedelta(seconds=20 * idx)).strftime("%Y-%m-%dT%H:%M:%S")
        content = msg["content"] if msg["role"] == "user" else [{"type": "text", "text": msg["content"]}]
        lines.append({
            "type": msg["role"],
            "cwd": folder,
            "timestamp": ts,
            "message": {"role": msg["role"], "content": content},
        })
    return "".join(json.dumps(ln, ensure_ascii=False) + "\n" for ln in lines)


def session_text(session: dict) -> str:
    return "\n\n".join("%s: %s" % (m["role"], m["content"]) for m in session["messages"])


def haystack(question: dict) -> str:
    parts = ["These are your previous conversations with the user, ordered from oldest to newest."]
    for idx, sess in enumerate(sessions(question), 1):
        parts.append("### Conversation %d · %s\n\n%s" % (idx, sess["date_text"], session_text(sess)))
    return "\n\n".join(parts)


def prompt_message(question: dict) -> str:
    return "%s\n\nToday is %s." % (question["question"], question["question_date"])

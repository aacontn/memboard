"""Deterministic, model-free answer judge for synthetic benchmark cases.

Normalizes case, accents, and whitespace, then checks that an answer matches at least one `accept`
regex and zero `reject` regexes.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional, Pattern

UNKNOWN = "no lo se"


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize(text: Optional[str]) -> str:
    """Lowercase, accent-free, single-spaced string."""
    return re.sub(r"\s+", " ", _strip_accents(text or "").lower()).strip()


def pattern(expr: str) -> Pattern:
    return re.compile(_strip_accents(expr), re.IGNORECASE)


def matches(text: str, expressions: Iterable[str]) -> bool:
    cleaned = normalize(text)
    return any(pattern(e).search(cleaned) for e in expressions)


def judge(answer: Optional[str], accept: Iterable[str], reject: Iterable[str] = ()) -> bool:
    if not answer:
        return False
    return matches(answer, accept) and not matches(answer, reject)

"""List pricing for models used by competitor memory servers and judges (stdlib only)."""
from __future__ import annotations

from typing import Dict, Optional, Tuple

# USD per million tokens: (input, output, 5-min cache write, cache read).
PRICES: Dict[str, Tuple[float, float, float, float]] = {
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
}


def strip_provider(model: str) -> str:
    return (model or "").split("/")[-1]


def cost(model: str, input: int = 0, output: int = 0, cache_write: int = 0, cache_read: int = 0) -> Optional[float]:
    rates = PRICES.get(strip_provider(model))
    if rates is None:
        return None
    pi, po, pw, pr = rates
    return (input * pi + output * po + cache_write * pw + cache_read * pr) / 1e6


def note(model: str) -> str:
    rates = PRICES.get(strip_provider(model))
    if rates is None:
        return "unknown list pricing for %s" % model
    return "list pricing for %s (US$ %g in, %g out, %g cache write, %g cache read per 1M)" % (
        (strip_provider(model),) + rates
    )

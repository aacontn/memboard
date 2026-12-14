"""Shared setup for local Graphiti and Mem0 benchmark MCP servers: disable telemetry and log token costs."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

import pricing

EMBEDDING_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DIMENSION = 384
_lock = threading.Lock()


def configure_env(models_dir: Path) -> None:
    models_dir = Path(models_dir)
    values = {
        "GRAPHITI_TELEMETRY_ENABLED": "false",
        "MEM0_TELEMETRY": "False",
        "DO_NOT_TRACK": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "HF_HOME": str(models_dir / "hf"),
        "FASTEMBED_CACHE_PATH": str(models_dir / "fastembed"),
        "TOKENIZERS_PARALLELISM": "false",
        "EMBEDDING_DIM": str(DIMENSION),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for k, v in values.items():
        os.environ[k] = v
    if (models_dir / "fastembed").is_dir():
        os.environ["HF_HUB_OFFLINE"] = "1"


def _usage_of(response: Any) -> dict:
    usage = getattr(response, "usage", None)
    get = lambda attr: int(getattr(usage, attr, 0) or 0)  # noqa: E731
    return {
        "input": get("input_tokens"),
        "output": get("output_tokens"),
        "cache_write": get("cache_creation_input_tokens"),
        "cache_read": get("cache_read_input_tokens"),
    }


def _record(path: Path, source: str, model: str, response: Any, seconds: float, error: bool) -> None:
    usage = _usage_of(response) if response is not None else {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}
    usd = pricing.cost(model, **usage)
    row = {
        "source": source,
        "model": model,
        "cost": round(usd or 0.0, 6),
        "estimated": True,
        "seconds": round(seconds, 1),
        "input": usage["input"] + usage["cache_write"] + usage["cache_read"],
        "output": usage["output"],
        "error": error,
    }
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")


def instrument_anthropic(log_path: Optional[Path], source: str) -> None:
    if log_path is None:
        return
    log_path = Path(log_path)
    from anthropic.resources.messages import AsyncMessages, Messages
    orig, orig_async = Messages.create, AsyncMessages.create

    def create(self, *args, **kwargs):
        t0, resp, err = time.monotonic(), None, False
        try:
            resp = orig(self, *args, **kwargs)
            return resp
        except Exception:
            err = True
            raise
        finally:
            _record(log_path, source, kwargs.get("model", ""), resp, time.monotonic() - t0, err)

    async def create_async(self, *args, **kwargs):
        t0, resp, err = time.monotonic(), None, False
        try:
            resp = await orig_async(self, *args, **kwargs)
            return resp
        except Exception:
            err = True
            raise
        finally:
            _record(log_path, source, kwargs.get("model", ""), resp, time.monotonic() - t0, err)

    Messages.create = create
    AsyncMessages.create = create_async


def without_embeddings(props: dict) -> dict:
    return {k: v for k, v in props.items() if not k.endswith("embedding")}

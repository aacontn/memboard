"""Local Mem0 MCP server for benchmark runs (on-disk Qdrant + SQLite history + local embeddings)."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Optional

import common

USER_ID = "owner"
COLLECTION = "mem0"
EXTRACTION_MODEL = "claude-haiku-5-5"
INSTRUCTIONS = (
    "Mem0 is a long-term memory store. Use add_memory to record facts, search_memories for semantic search, "
    "and get_memories to list stored items."
)


def config_for(data_dir: Path) -> dict:
    data_dir = Path(data_dir)
    return {
        "vector_store": {"provider": "qdrant", "config": {
            "collection_name": COLLECTION, "path": str(data_dir / "qdrant"), "on_disk": True,
            "embedding_model_dims": common.DIMENSION}},
        "llm": {"provider": "anthropic", "config": {
            "model": EXTRACTION_MODEL, "enable_sampling_parameters": False}},
        "embedder": {"provider": "fastembed", "config": {
            "model": common.EMBEDDING_MODEL, "embedding_dims": common.DIMENSION}},
        "history_db_path": str(data_dir / "history.db"),
    }


def _dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str)


def create_mcp(data_dir: Path):
    from mcp.server.mcpserver import MCPServer
    state: dict = {}

    def mem():
        if "mem" not in state:
            from mem0 import Memory
            Path(data_dir).mkdir(parents=True, exist_ok=True)
            state["mem"] = Memory.from_config(config_for(data_dir))
        return state["mem"]

    mcp = MCPServer(name="mem0", instructions=INSTRUCTIONS)

    @mcp.tool()
    def add_memory(text: str, user_id: Optional[str] = None, metadata: Optional[dict] = None) -> str:
        return _dump_json(mem().add(text, user_id=user_id or USER_ID, metadata=metadata))

    @mcp.tool()
    def search_memories(query: str, limit: int = 10, user_id: Optional[str] = None) -> str:
        return _dump_json(mem().search(query, top_k=limit, filters={"user_id": user_id or USER_ID}))

    @mcp.tool()
    def get_memories(limit: int = 100, user_id: Optional[str] = None) -> str:
        return _dump_json(mem().get_all(filters={"user_id": user_id or USER_ID}, top_k=limit))

    return mcp


def dump(data_dir: Path) -> str:
    data_dir = Path(data_dir)
    parts = []
    if (data_dir / "qdrant").is_dir():
        from qdrant_client import QdrantClient
        client = QdrantClient(path=str(data_dir / "qdrant"))
        try:
            for col in client.get_collections().collections:
                offset = None
                while True:
                    pts, offset = client.scroll(col.name, limit=256, offset=offset, with_payload=True, with_vectors=False)
                    for pt in pts:
                        parts.append("== memory %s ==\n%s" % (pt.id, _dump_json(pt.payload)))
                    if offset is None:
                        break
        finally:
            client.close()
    hist_db = data_dir / "history.db"
    if hist_db.is_file():
        conn = sqlite3.connect("file:%s?mode=ro" % hist_db, uri=True)
        try:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            for tbl in tables:
                cur = conn.execute('SELECT * FROM "%s"' % tbl.replace('"', '""'))
                cols = [c[0] for c in cur.description]
                for row in cur:
                    parts.append("== history %s ==\n%s" % (tbl, _dump_json(dict(zip(cols, row)))))
        finally:
            conn.close()
    return "\n".join(parts)


def ingest(data_dir: Path, input_file: Path) -> int:
    from mem0 import Memory
    sessions = json.loads(Path(input_file).read_text(encoding="utf-8"))
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    done_file, fail_file = Path(data_dir) / "ingested.txt", Path(data_dir) / "failed.txt"
    done = set(done_file.read_text(encoding="utf-8").split()) if done_file.is_file() else set()
    mem = Memory.from_config(config_for(data_dir))
    failed = 0
    for sess in sessions:
        if sess["id"] in done:
            continue
        msgs = [{"role": "system", "content": "This conversation took place on %s." % sess["date_text"]}] + sess["messages"]
        for attempt in range(4):
            try:
                mem.add(msgs, user_id=USER_ID, metadata={"date": sess["date_text"], "session": sess["id"]})
                break
            except Exception as exc:
                print("Session %s failed (attempt %d): %s" % (sess["id"], attempt + 1, str(exc)[:300]), file=sys.stderr)
                if attempt < 3:
                    time.sleep(20 * (attempt + 1))
        else:
            failed += 1
            with fail_file.open("a", encoding="utf-8") as fh:
                fh.write(sess["id"] + "\n")
            continue
        with done_file.open("a", encoding="utf-8") as fh:
            fh.write(sess["id"] + "\n")
    try:
        mem.vector_store.client.close()
    except Exception:
        pass
    print(json.dumps({"ingested": len(sessions) - failed, "failed": failed}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--models", default=None)
    parser.add_argument("--costs", default=None)
    parser.add_argument("--dump", action="store_true")
    parser.add_argument("--ingest", default=None, metavar="FILE")
    args = parser.parse_args()
    data_dir = Path(args.data)
    models_dir = Path(args.models) if args.models else data_dir / "models"
    common.configure_env(models_dir)
    os.environ["MEM0_DIR"] = str(data_dir / "mem0")
    if args.dump:
        sys.stdout.write(dump(data_dir))
        return 0
    common.instrument_anthropic(Path(args.costs) if args.costs else None, "mem0")
    if args.ingest:
        return ingest(data_dir, Path(args.ingest))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    create_mcp(data_dir).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())

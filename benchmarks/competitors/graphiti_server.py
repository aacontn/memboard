"""Local Graphiti MCP server for benchmark runs (FalkorDB Lite + Anthropic extraction + local embeddings)."""
from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import common

GROUP = "main"
DB_NAME = "memory"
EXTRACTION_MODEL = "claude-haiku-5-5"
INSTRUCTIONS = (
    "Graphiti is a temporal knowledge graph memory. Use add_memory to record episodes, search_memory_facts to "
    "retrieve facts, and search_nodes to retrieve entity summaries."
)


def _db_file(data_dir: Path) -> Path:
    return Path(data_dir) / "graph.db"


async def _open_db(data_dir: Path):
    from redislite.async_falkordb_client import AsyncFalkorDB
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    return AsyncFalkorDB(dbfilename=str(_db_file(data_dir)))


async def _flush_db(db) -> None:
    try:
        await db.client.execute_command("SAVE")
    except Exception as exc:
        print("Failed to flush Graphiti DB: %s" % exc, file=sys.stderr)


class LocalEmbedder:
    def __init__(self, cache: str):
        from fastembed import TextEmbedding
        self._model = TextEmbedding(model_name=common.EMBEDDING_MODEL, cache_dir=cache)

    def _embed(self, texts):
        return [v.tolist() for v in self._model.embed(list(texts))]

    async def create(self, input_data):
        texts = [input_data] if isinstance(input_data, str) else [str(x) for x in input_data]
        return (await asyncio.to_thread(self._embed, texts))[0]

    async def create_batch(self, input_data_list):
        return await asyncio.to_thread(self._embed, input_data_list)


class IdentityReranker:
    async def rank(self, query: str, passages: list[str]) -> list[tuple[str, float]]:
        total = len(passages) or 1
        return [(p, 1.0 - i / total) for i, p in enumerate(passages)]


class GraphStore:
    def __init__(self, data_dir: Path, models_dir: Path):
        self.data_dir = Path(data_dir)
        self.models_dir = Path(models_dir)
        self._graphiti = None
        self._db = None
        self._lock = asyncio.Lock()

    async def client(self):
        async with self._lock:
            if self._graphiti is None:
                from graphiti_core import Graphiti
                from graphiti_core.cross_encoder.client import CrossEncoderClient
                from graphiti_core.driver.falkordb_driver import FalkorDriver
                from graphiti_core.embedder.client import EmbedderClient
                from graphiti_core.llm_client.anthropic_client import AnthropicClient
                from graphiti_core.llm_client.config import LLMConfig

                embedder = type("Embedder", (LocalEmbedder, EmbedderClient), {})(str(self.models_dir / "fastembed"))
                reranker = type("Reranker", (IdentityReranker, CrossEncoderClient), {})()
                self._db = await _open_db(self.data_dir)
                driver = FalkorDriver(falkor_db=self._db, database=DB_NAME)
                llm = AnthropicClient(LLMConfig(model=EXTRACTION_MODEL, small_model=EXTRACTION_MODEL))
                self._graphiti = Graphiti(graph_driver=driver, llm_client=llm, embedder=embedder, cross_encoder=reranker)
                await self._graphiti.build_indices_and_constraints()
            return self._graphiti

    async def save(self) -> None:
        if self._db is not None:
            await _flush_db(self._db)


def _iso(val: Any) -> Any:
    return val.isoformat() if isinstance(val, datetime) else val


def _dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str)


def create_mcp(data_dir: Path, models_dir: Path):
    from graphiti_core.nodes import EpisodeType
    from graphiti_core.search.search_config_recipes import NODE_HYBRID_SEARCH_RRF
    from graphiti_core.search.search_filters import SearchFilters
    from mcp.server.mcpserver import MCPServer

    store = GraphStore(data_dir, models_dir)
    mcp = MCPServer(name="graphiti", instructions=INSTRUCTIONS)

    @mcp.tool()
    async def add_memory(name: str, episode_body: str, group_id: Optional[str] = None, source: str = "text",
                         source_description: str = "", uuid: Optional[str] = None) -> str:
        kinds = {"text": EpisodeType.text, "json": EpisodeType.json, "message": EpisodeType.message}
        g = await store.client()
        res = await g.add_episode(
            name=name, episode_body=episode_body, source_description=source_description,
            reference_time=datetime.now(timezone.utc), source=kinds.get(source, EpisodeType.text),
            group_id=group_id or GROUP, uuid=uuid,
        )
        await store.save()
        return _dump_json({"message": "Episode '%s' added" % name,
                           "entities": [n.name for n in res.nodes], "facts": [e.fact for e in res.edges]})

    @mcp.tool()
    async def search_memory_facts(query: str, group_ids: Optional[list[str]] = None, max_facts: int = 10,
                                  center_node_uuid: Optional[str] = None) -> str:
        g = await store.client()
        edges = await g.search(query=query, group_ids=group_ids or [GROUP], num_results=max_facts,
                               center_node_uuid=center_node_uuid)
        return _dump_json({"facts": [{k: _iso(v) for k, v in e.model_dump(exclude={"fact_embedding"}).items()} for e in edges]})

    @mcp.tool()
    async def search_nodes(query: str, group_ids: Optional[list[str]] = None, max_nodes: int = 10,
                           entity_types: Optional[list[str]] = None) -> str:
        g = await store.client()
        cfg = NODE_HYBRID_SEARCH_RRF.model_copy(deep=True)
        cfg.limit = max_nodes
        flt = SearchFilters(node_labels=entity_types) if entity_types else SearchFilters()
        res = await g.search_(query=query, config=cfg, group_ids=group_ids or [GROUP], search_filter=flt)
        return _dump_json({"nodes": [{k: _iso(v) for k, v in n.model_dump(exclude={"name_embedding"}).items()} for n in res.nodes]})

    @mcp.tool()
    async def get_episodes(group_ids: Optional[list[str]] = None, max_episodes: int = 10) -> str:
        g = await store.client()
        eps = await g.retrieve_episodes(reference_time=datetime.now(timezone.utc), last_n=max_episodes,
                                        group_ids=group_ids or [GROUP])
        return _dump_json({"episodes": [{k: _iso(v) for k, v in e.model_dump().items()} for e in eps]})

    return mcp


async def dump(data_dir: Path) -> str:
    if not _db_file(data_dir).is_file():
        return ""
    db = await _open_db(data_dir)
    parts = []
    try:
        for name in await db.list_graphs():
            g = db.select_graph(name)
            nodes = await g.query("MATCH (n) RETURN labels(n), properties(n)")
            for labels, props in nodes.result_set:
                parts.append("== node %s ==\n%s" % (":".join(labels), _dump_json(common.without_embeddings(props))))
            edges = await g.query("MATCH (a)-[r]->(b) RETURN type(r), properties(r), a.name, b.name")
            for kind, props, src, dst in edges.result_set:
                parts.append("== edge %s (%s -> %s) ==\n%s" % (kind, src, dst, _dump_json(common.without_embeddings(props))))
    finally:
        await db.close()
    return "\n".join(parts)


async def ingest(data_dir: Path, models_dir: Path, input_file: Path) -> int:
    from graphiti_core.nodes import EpisodeType
    sessions = json.loads(Path(input_file).read_text(encoding="utf-8"))
    done_file, fail_file = Path(data_dir) / "ingested.txt", Path(data_dir) / "failed.txt"
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    done = set(done_file.read_text(encoding="utf-8").split()) if done_file.is_file() else set()
    store = GraphStore(data_dir, models_dir)
    g = await store.client()
    failed = 0
    try:
        for sess in sessions:
            if sess["id"] in done:
                continue
            body = "\n".join("%s: %s" % (m["role"], m["content"]) for m in sess["messages"])
            when = datetime.fromisoformat(sess["date"]).replace(tzinfo=timezone.utc)
            for attempt in range(4):
                try:
                    await g.add_episode(name=sess["id"], episode_body=body, source_description="conversation",
                                        reference_time=when, source=EpisodeType.message, group_id=GROUP)
                    break
                except Exception as exc:
                    print("Session %s failed (attempt %d): %s" % (sess["id"], attempt + 1, str(exc)[:300]), file=sys.stderr)
                    if attempt < 3:
                        await asyncio.sleep(20 * (attempt + 1))
            else:
                failed += 1
                with fail_file.open("a", encoding="utf-8") as fh:
                    fh.write(sess["id"] + "\n")
                continue
            await store.save()
            with done_file.open("a", encoding="utf-8") as fh:
                fh.write(sess["id"] + "\n")
    finally:
        await store.save()
        if store._db is not None:
            await store._db.close()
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
    if args.dump:
        sys.stdout.write(asyncio.run(dump(data_dir)))
        return 0
    common.instrument_anthropic(Path(args.costs) if args.costs else None, "graphiti")
    if args.ingest:
        return asyncio.run(ingest(data_dir, models_dir, Path(args.ingest)))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    create_mcp(data_dir, models_dir).run("stdio")
    return 0


if __name__ == "__main__":
    sys.exit(main())

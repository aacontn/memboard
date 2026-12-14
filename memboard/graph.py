"""Wiki-link graph of a memory: outgoing/incoming links, broken links, isolated pages, and connected islands."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Set, Tuple

from . import layout
from .page import Index, Page, Value, is_always_read, links, pages, read_index


def _as_str(value: Value) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value or "")


@dataclass
class Node:
    name: str
    title: str
    summary: str
    section: str
    always_read: bool
    bytes: int
    updated: str
    authors: List[str] = field(default_factory=list)
    locations: List[str] = field(default_factory=list)
    outgoing: List[str] = field(default_factory=list)
    incoming: List[str] = field(default_factory=list)


@dataclass
class Graph:
    nodes: Dict[str, Node] = field(default_factory=dict)
    broken: List[Tuple[str, str]] = field(default_factory=list)

    def orphans(self) -> List[str]:
        """Pages with neither incoming nor outgoing links."""
        return sorted(n for n, node in self.nodes.items() if not node.outgoing and not node.incoming)

    def unreferenced(self) -> List[str]:
        """Pages that no other page links to (excluding `index.md`)."""
        return sorted(n for n, node in self.nodes.items() if not node.incoming)

    def islands(self) -> List[List[str]]:
        """Undirected connected components, sorted largest first then alphabetically."""
        neighbors: Dict[str, Set[str]] = {n: set() for n in self.nodes}
        for name, node in self.nodes.items():
            for target in node.outgoing:
                neighbors[name].add(target)
                neighbors[target].add(name)
        visited: Set[str] = set()
        groups: List[List[str]] = []
        for start in sorted(self.nodes):
            if start in visited:
                continue
            visited.add(start)
            group, stack = [], [start]
            while stack:
                cur = stack.pop()
                group.append(cur)
                for nxt in neighbors[cur]:
                    if nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
            groups.append(sorted(group))
        groups.sort(key=lambda g: (-len(g), g[0]))
        return groups

    def most_linked(self, limit: int = 10) -> List[Tuple[str, int]]:
        """Pages with the highest incoming link counts (at least 1 incoming link)."""
        counts = [(n, len(node.incoming)) for n, node in self.nodes.items() if node.incoming]
        counts.sort(key=lambda pair: (-pair[1], pair[0]))
        return counts[:limit]


def from_pages(memory: Path, all_pages: Dict[str, Page], index: Index) -> Graph:
    """Build a `Graph` from already-loaded pages and index."""
    memory = Path(memory)
    pages_folder = layout.pages_dir(memory)
    graph = Graph()
    for name in sorted(all_pages):
        page = all_pages[name]
        section = index.section_of(name) or ""
        outgoing: List[str] = []
        for target in links(page.body):
            if target == name:
                continue
            if target in all_pages:
                outgoing.append(target)
            else:
                graph.broken.append((name, target))
        path = pages_folder / (name + ".md")
        if not path.is_file():
            alt = memory / layout.LEGACY_PAGES_DIR / (name + ".md")
            if alt.is_file():
                path = alt
        graph.nodes[name] = Node(
            name=name,
            title=page.title,
            summary=_as_str(page.fields.get("summary", "")),
            section=section,
            always_read=bool(section) and is_always_read(section),
            bytes=path.stat().st_size if path.is_file() else 0,
            updated=_as_str(page.fields.get("updated", "")),
            authors=[str(a) for a in page.authors],
            locations=[str(loc) for loc in page.locations],
            outgoing=outgoing,
        )
    for name, node in graph.nodes.items():
        for target in node.outgoing:
            graph.nodes[target].incoming.append(name)
    for node in graph.nodes.values():
        node.incoming.sort()
    return graph


def build(memory: Path) -> Graph:
    memory = Path(memory)
    return from_pages(memory, pages(memory), read_index(memory))

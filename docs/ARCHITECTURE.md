# Architecture

Memboard is organized as a zero-dependency Python 3.9+ package (`memboard/`) with strict separation between read-only inspection, atomic write enforcement, agent authorization, and optional sync/UI surfaces.

## Module map

| Layer | Modules | Responsibility |
| --- | --- | --- |
| Foundation | `layout.py`, `page.py`, `paths.py`, `config.py`, `redact.py` | Path resolution (English + legacy Spanish), YAML frontmatter & `index.md` parser/composer, memory/host settings, secret redactor. |
| Safe writes & gate | `guard.py`, `proposals.py`, `gate.py` | Exclusive lock + atomic writes + undo snapshots (`guard.py`); staged proposals (`proposals.py`); owner impersonation & `Always read` enforcement (`gate.py`). |
| Retrieval & analysis | `search.py`, `index.py`, `context.py`, `when.py`, `graph.py`, `health.py`, `facts.py`, `provenance.py` | Keyword + disposable per-host SQLite FTS5/trigram/vector index, bounded folder context, historical reconstruction, wiki-link graph, structural health checks, line-level provenance & expiry scanning. |
| Agent integration | `instructions.py`, `improvements.py`, `plug.py`, `sources.py`, `start.py`, `install.py`, `shorten.py`, `extensions.py`, `load.py`, `export.py` | Agent instruction-file discovery (`agents.json`), safe plug/unplug with backups, source digest tracking, onboarding, instruction shortening, MCP/plugin/skill inspection, and native exports. |
| Lifecycle & MCP | `handoff.py`, `hook.py`, `review.py`, `sessions.py`, `capture.py`, `connector.py`, `profile.py`, `origins.py` | Cross-session handoffs, Claude Code SessionStart/Stop hooks, review & session proposal prompts, transcript capture, stdio MCP server, owner profile, and cloud assistant imports. |
| Sync | `sync.py`, `folder_sync.py` | Two-way sync via shared folder (no Git required) or Git remote, never `--force`, staging conflicts as proposals. |
| Local Web UI & CLI | `view.py`, `serve.py`, `view.html`, `views/*`, `__main__.py`, `commands.py`, `extra_commands.py` | Single-file offline HTML generator, loopback HTTP server (`127.0.0.1`), strict ES5 UI, and CLI entry points. |

## Core invariants

1. **Secret redaction before disk**: `redact.py` strips secret-shaped tokens before writing pages, logs, history objects, proposals, handoffs, origins, or static HTML views.
2. **Atomic writes under lock**: `guard.py` serializes mutations using a lock file and atomic `os.replace`, storing previous page blobs in `history/objects/` so every edit is reversible.
3. **Human/agent authorization boundary (`gate.py`)**:
   - Interactive CLI sessions (`sys.stdin.isatty() and sys.stdout.isatty()`) and the local web UI act as the human owner.
   - Non-interactive agent CLI calls and the MCP connector go through `gate.py`: agents cannot sign as the owner, cannot modify `Always read` pages directly (changes become proposals), cannot undo owner edits, and cannot accept/reject proposals or alter executable command settings.
4. **Disposable local index (`index.py`)**: The SQLite FTS5 index lives under the user's host config directory (outside the memory folder), never syncs, and transparently falls back to scanning Markdown files if unavailable.
5. **Loopback-only Web UI (`serve.py`)**: Binds strictly to `127.0.0.1`, validates `Host`, `Origin`, `Sec-Fetch-Site`, `Content-Type`, and a per-session `X-Memboard-Token`, issues a fresh CSP nonce on every HTML response, blocks executable settings from web edits, and shuts down after an idle timeout.

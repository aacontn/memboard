# Memboard On-Disk Format (v1)

A Memboard memory is a plain folder of UTF-8 text and JSON/JSONL files. Every durable fact is human-readable and editable without Memboard installed.

## Directory layout

| Path | Purpose |
| --- | --- |
| `MEMORY.md` | Rules document read by agents; includes `<!-- memboard format 1 -->`. |
| `index.md` | Sectioned map of every page slug and its one-line summary. |
| `pages/<slug>.md` | One Markdown file per topic, flat directory with no subfolders. |
| `log.md` | Append-only human-readable changelog (`## [YYYY-MM-DD HH:MM] action \| Title`). |
| `sources.md` | Registry of external files/folders read into memory with 16-hex SHA-256 digests. |
| `proposals/` | One JSON file per staged proposal plus `reviews.jsonl` and `sessions.json`. |
| `handoffs/` | Append-only JSONL files per work slug (`<work>.jsonl`) tracking cross-session state. |
| `history/` | Append-only `log.jsonl`, content-addressed `objects/`, `seen.json`, and lock file. |
| `origins/` | Imported cloud assistant memory dumps (`origins/<provider>/YYYY-MM-DD.md`). |
| `plugs/` | Log of plugged/unplugged agent instruction files and pre-plug backups. |
| `settings.json` | Memory-scoped settings that travel with the folder across machines. |
| `.local/` | Machine-local ephemeral state (ignored by Git/folder sync). |

## Page format (`pages/<slug>.md`)

Page slugs must match lowercase ASCII letters, digits, and hyphens (`^[a-z0-9][a-z0-9-]*$`).

```markdown
---
summary: One-line summary mirrored verbatim into index.md
updated: 2026-03-15
authors: [owner, claude-code]
locations:
  - GitHub · acme/shop
aliases: [Acme Shop, Shop]
superseded-by: new-slug
---

# Title

Body text in plain Markdown. Link to other pages with [[other-slug]].

- Temporary promo ends soon (expires 2026-06-30).
- (said on 2026-03-15) Switched staging server on 2026-03-14.

## Before

- Until 2026-03-14: Hosted staging on legacy VM.
```

### Frontmatter keys

- `summary` (required): single-line description shown in `index.md`.
- `updated` (required): ISO date `YYYY-MM-DD`.
- `authors` (required): inline list `[slug-a, slug-b]` preserving edit order.
- `locations` (optional): block list of external repositories, drives, or folders where live assets reside.
- `aliases` (optional): inline list of alternative names or abbreviations indexed for search.
- `superseded-by` (optional): slug of the page replacing this one.

### Temporal annotations

- `## Before`: retired facts formatted as `- Until YYYY-MM-DD: <fact>`. Search ranks current facts above `## Before`, and `memboard before <page> --as-of YYYY-MM-DD` reconstructs historical state.
- `(expires YYYY-MM-DD)`: end-of-line expiry marker surfaced by `memboard expiring` and down-ranked in search once past.
- `(said on YYYY-MM-DD)`: start-of-line marker distinguishing when a user stated a fact from when an event occurred.

## Index format (`index.md`)

```markdown
# Index

## Always read

- [[how-we-work]] — Preferred tone and engineering rules

## Other

- [[acme-shop]] — Storefront repo and deployment notes · GitHub · acme/shop
```

Pages under `## Always read` are protected: agents cannot edit them directly and are routed through `proposals/`.

## Legacy Spanish format v1 compatibility

Pre-OSS memories created in Spanish continue working in place without renaming or migrating files:

- File/folder aliases: `MEMORIA.md`, `indice.md`, `paginas/`, `bitacora.md`, `fuentes.md`, `ajustes.json`, `historial/`, `propuestas/`, `traspasos/`, `origenes/`, `enchufes/`, `.equipo/`.
- Frontmatter aliases: `resumen`, `actualizado`, `firmas`, `lugares`, `alias`, `vencida-por`.
- Heading & marker aliases: `## Leer siempre`, `## Lo demás`, `## Antes`, `Hasta YYYY-MM-DD:`, `(vence YYYY-MM-DD)`, `(dicho el YYYY-MM-DD)`, `<!-- memboard formato 1 -->`, `<!-- memboard: inicio ... -->`.

Verified end-to-end by `tests/test_spanish_compat.py`.

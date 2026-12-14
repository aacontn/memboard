# Contributor & Agent Instructions — Memboard

This repository contains Memboard, a plain-text shared memory folder for coding agents.

## Technical constraints

- **Python 3.9+ standard library only.** Do not add third-party runtime dependencies to `memboard/`.
- **No background daemons or unrequested model calls.** Memboard never calls external LLM APIs on its own; any optional model invocation runs only when the user explicitly configures a command (`review.command`, `capture.command`, `search.command`).
- **No personal data or machine-specific paths.** Use fictional names (`ana`, `acme`, `shop`, `garden`) and `tempfile.gettempdir()` in tests and examples.
- **Cross-platform compatibility.** Close all `sqlite3.Connection` handles explicitly before temporary directory cleanup, guard POSIX file modes with `os.name != "nt"`, and guard `os.symlink` with `try/except (OSError, NotImplementedError)`.
- **Backward compatibility with legacy Spanish memories.** Reading and editing existing pre-OSS Spanish folders (`MEMORIA.md`, `indice.md`, `paginas/`, `resumen`, `vencida-por`, `## Leer siempre`, `## Antes`) must continue working in place without migration.

## Running the test suite

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -t .
```

## Web UI invariants

The single-file web UI (`memboard/view.html` + `memboard/views/*.css` + `memboard/views/*.js`) is enforced by `tests/test_ui.py`:

- Strict ES5 JavaScript (`var`, `function`, no arrow functions, no `let`/`const`, no `async`/`await`, no template literals).
- Zero string-based DOM injection (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `new Function`).
- Zero inline `style=` or `on*=` attributes; all scripts/styles use per-response CSP nonces when served via `memboard open`.
- Unique top-level `  function <name>(` declarations across all `memboard/views/*.js` files.

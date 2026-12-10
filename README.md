# Memboard

A plain-text shared memory folder for coding agents.

Everything your coding agents learn about you, your projects, and your rules lives in one local folder of Markdown files. What Claude Code records today is immediately visible to Codex, Gemini CLI, or any other tool tomorrow—no cloud account, no vector database service, no background daemon, and zero external Python dependencies (Python 3.9+ stdlib only).

## Why Memboard

- **Plain-text ownership**: Markdown pages with simple YAML frontmatter and `[[wiki-links]]`. Copy the folder, grep it, or sync it with a shared drive or Git repo.
- **Zero dependencies, zero daemons**: Pure Python 3.9+ standard library. Nothing runs in the background or calls a model on its own.
- **Built-in secret redactor**: Automatically redacts API keys, tokens, private keys, and credentials before anything touches disk, history, or exports.
- **Protected rules (`Always read`)**: Pages listed under `## Always read` apply to every agent session and can only be modified by the human owner. Agent edits to protected pages are automatically staged as proposals for review.
- **Atomic undo history**: Every write snapshots the previous version locally so any change can be undone in one command.
- **Works with terminal and desktop agents**: CLI for terminal agents, stdio MCP connector (`memboard connector`) for desktop apps, and a loopback-only local web UI (`memboard open`).

## Quickstart

Memboard runs on macOS, Linux, and Windows with Python 3.9 or newer.

Clone the repository, then three commands get you from zero to a working shared memory:

```bash
git clone https://github.com/aacontn/memboard.git
cd memboard

# 1. Install the launcher and create your default memory folder (preview first without --apply)
python3 bin/memboard install --apply

# 2. Plug your installed coding agents (Claude Code, Codex, Gemini CLI, ...) into that memory
memboard start --apply

# 3. Open the local web UI on 127.0.0.1 to inspect pages, review proposals, and edit live
memboard open
```

On Windows, run step 1 as `python bin/memboard install --apply`. It installs `memboard.cmd` for Command Prompt and PowerShell, plus a `memboard` script for Git Bash (where Claude Code runs its commands and hooks), both in `%LOCALAPPDATA%\memboard\bin`; add that folder to your `PATH`.

## How agents use it

Reading is direct: agents read `index.md`, every page under `## Always read`, and any topic page in `pages/`. Writing goes through `memboard` so timestamps, author slugs, secret redaction, index updates, and undo history stay consistent:

```bash
# Search pages (uses a disposable local SQLite FTS5 index, with automatic plain-file fallback)
memboard search deployment

# Create or update a page
memboard note acme-api --author claude-code --summary "API conventions for Acme" --why "Initial notes" --file notes.md

# Retire an outdated fact under ## Before without erasing history
memboard note acme-api --author claude-code --replace "Deployed on Heroku" --with "- Deployed on Fly.io." --why "Migrated hosting"

# Stage a proposal when unsure (never modifies pages until the owner accepts)
memboard propose --from codex --file proposals.json

# Undo the latest edit
memboard undo --author claude-code
```

## Running tests

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -t .
```

## Documentation

- [On-disk format specification](docs/FORMAT.md)
- [Architecture and security invariants](docs/ARCHITECTURE.md)

## License

[MIT](LICENSE)

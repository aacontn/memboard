# Sources

Where the knowledge in this memory came from. Prevents silent drift: an unlisted source in a tracked location has not been read yet, and a source whose digest changed carries updates not yet reflected in memory. Checked via `memboard sources`.

## Tracked locations

One backticked path per bullet. A folder tracks every `.md` inside it. A file tracks that file. A file ending in `#` tracks each `##` section separately (text before the first `##` is named `(intro)`).

## Read

One line per read source: path, digest (added by `memboard sources --stamp`, never typed by hand), and destination pages. If nothing belonged in memory, write `skip:` and why.

```
- `~/notes/rules.md` · [[how-we-work]], [[git]]
- `~/notes/general.md#Git` · [[git]]
- `~/notes/index.md` · skip: table of contents for other notes
```

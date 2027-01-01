# connector.sync

`axi connector sync run` and `axi connector sync status`. ADR-056 thin wrapper over
`skills/sync.py:run`; the work is in `memory_store_sync.py` (the runner) and `memory_store.py`
(the providers). Design: ADR-20261204-0239 D7 and D7a.

- **run**: for each memory-store connection, in isolation and one at a time per connection.
  A store whose files have not changed since the last run is skipped without reading them or
  opening the ledger. A changed store is scanned, only the sources whose content changed are
  imported (the same import, duplicate and conflict handling as `axi memory absorb`), and the
  source is never written. A run stops at its time budget and the next run continues. A failing
  connection backs off, longer each time, and never stops the others.
- **status**: each connection's state (`configured`, `partial`, `broken`, `absent`), why, its
  backlog, its last good run and what the last run cost. A run that is behind stays
  `configured` and shows its backlog; one that has missed three intervals, or failed three
  times in a row, is `broken`.

Stores offered without setup: Claude Code, Codex, Gemini CLI. The rules-file tools (Cursor,
Cline, Continue, Roo) join with `--harness <tool> --root <project folder>`.

---
created: "20261203"
updated: "20261203"
tags:
  - created/20261203
  - updated/20261203
  - type/changelog
  - domain/knowledge-management
  - domain/tooling
  - status/done
status: done
author: Claude (claude-opus-5-5)
---

# 2026-12-03 — vault-indexer 0.8.1: deleted files leave the index

Until now [[03-Resources/tools/vault-indexer/README|vault-indexer]] never removed a row. A note deleted from disk kept its `files` row, and second-brain drops a path's chunks only once it leaves that table, so a deleted note stayed searchable from the hook and the MCP tool. This is the fast follow to second-brain 0.6.0.

## What changed

- **After the walk, rows for deleted files are removed.** A row goes when the walk covered its path (inside `--folders`, when given), didn't see it, and the file really doesn't exist.
- **What stays:** rows for files the walk skips on purpose (pruned dirs) and rows under a directory the walk couldn't read. A row whose path is another spelling of a file the walk saw (a case-only rename on macOS or Windows) goes.
- **Guards.** A walk that finds no `.md` anywhere removes nothing. A scan whose vault root differs from the last one, or that would remove more than 10 rows and 25% of the index, removes nothing and says why: a wrong root holding a few notes, an unmounted volume or an evicted sync folder would otherwise wipe rows and, on the next embed, their chunks. `--allow-mass-removal` overrides.
- **`index` and `summary` print `removed=`.** The next `embed_chunks.py` run then drops those paths' chunks on its own.

## Checks

- vault-indexer suite 52 → 66, with 14 new tests for deletion, moves, `--folders` scope, pruned dirs, unreadable dirs, case-only renames, and the empty-walk, root-change and mass-removal guards. Every tool's suite passes, run per tool as CI does.

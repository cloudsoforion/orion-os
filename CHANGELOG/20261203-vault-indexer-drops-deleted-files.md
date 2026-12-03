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
- **What stays:** rows for files the walk skips on purpose (pruned dirs). A walk that finds no files at all removes nothing, so a wrong or empty root can't empty the index.
- **`index` and `summary` print `removed=`.** The next `embed_chunks.py` run then drops those paths' chunks on its own.

## Checks

- vault-indexer suite 52 → 58, with 6 new tests for deletion, moves, `--folders` scope, pruned dirs and the empty-walk guard. Every tool's suite passes, run per tool as CI does.

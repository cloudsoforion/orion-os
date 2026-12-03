#!/usr/bin/env python3
"""
subset_index.py — copy part of vault-indexer's `files` table into a separate index DB.

A project-scoped RAG needs its own chunk store: its own
`chunks` table and its own `vault-vectors.npy`, so it can use a different embedding
model, with a different dimension, without touching the main index. `embed_chunks.py`
reads whatever `files` table it's given, so this writes one that holds only the
paths under the given prefixes.

Re-run it to refresh: rows are replaced, `chunks` is left alone, and the next
`embed_chunks.py` run re-embeds only what changed.

Usage:
  python3 subset_index.py --prefix 02-Projects/My-Project/ \\
      --out indexes/my-project/vault-index.db
  python3 embed_chunks.py --db indexes/my-project/vault-index.db --vault /path/to/vault
"""

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import default_db_path  # noqa: E402


def copy_subset(source: Path, out: Path, prefixes: list[str]) -> int:
    """Replace `out`'s `files` table with `source`'s rows under `prefixes`. Returns the count.

    Prefixes match literally and case-sensitively. `LIKE` would not: `_` and `%` are
    wildcards there and ASCII case is ignored, so `My_Project/` would also take
    `MyXProject/` and send its notes to whatever endpoint the subset is used with.
    """
    if Path(out).resolve() == Path(source).resolve() or (
            out.exists() and out.samefile(source)):
        # The DELETE below would empty the source before the copy reads it.
        raise SystemExit(f"--out is the source index ({source}); pick another path.")
    out.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(out)
    try:
        schema = sqlite3.connect(source).execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='files'").fetchone()
        if not schema:
            raise SystemExit(f"No `files` table in {source}; run vault_indexer.py index first.")
        conn.execute(schema[0].replace("CREATE TABLE files", "CREATE TABLE IF NOT EXISTS files"))
        conn.execute("ATTACH DATABASE ? AS src", (str(source),))
        where = " OR ".join("substr(path, 1, ?) = ?" for _ in prefixes)
        conn.execute("DELETE FROM files")
        conn.execute(f"INSERT INTO files SELECT * FROM src.files WHERE {where}",
                     [v for p in prefixes for v in (len(p), p)])
        conn.commit()
        return conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a path-prefix subset of the vault index")
    parser.add_argument("--prefix", action="append", required=True,
                        help="Vault-relative path prefix to keep (repeatable)")
    parser.add_argument("--out", type=Path, required=True, help="Subset DB to write")
    parser.add_argument("--source", type=Path, default=None,
                        help="Source index (default: ../vault-indexer/vault-index.db)")
    args = parser.parse_args()

    source = (args.source or default_db_path()).resolve()
    if not source.exists():
        sys.exit(f"Source index not found: {source}")
    n = copy_subset(source, args.out.resolve(), args.prefix)
    print(f"{n} files under {', '.join(args.prefix)} -> {args.out}")


if __name__ == "__main__":
    main()

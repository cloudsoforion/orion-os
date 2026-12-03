#!/usr/bin/env python3
"""
embed_chunks.py — build the chunked body-text index for second-brain.

Reads every file in `vault-index.db`'s `files` table, splits it with `chunker.py`,
embeds each chunk via Ollama, and writes two artifacts side by side:

  * `chunks` table in vault-index.db — chunk metadata (path, ordinal, heading, body)
  * `vault-vectors.npy`             — float32 (N, dim) L2-normalised matrix; dim comes
                                    from the model (768 for nomic-embed-text)

Why a sidecar matrix instead of a BLOB column: a 768-dim vector is ~15,900 chars as
JSON text and 3,072 bytes as float32. At ~40k chunks that is ~120 MB instead of
~600 MB, and `np.load(mmap_mode="r")` makes the per-prompt hook's startup cost a
page-cache hit rather than a full-matrix SQLite read.

This supersedes `embed.py` for retrieval but does NOT touch it: the old
`embeddings` table is left intact so retrieval can be rolled back by reverting
the callers. Run `embed.py --stats` for the legacy store.

Usage:
  python3 embed_chunks.py                       # catch up: only files changed since embedded
  python3 embed_chunks.py --dry-run             # what a catch-up would embed; writes nothing
  python3 embed_chunks.py --full --dry-run      # count every chunk, by pillar
  python3 embed_chunks.py --limit 200           # small real run, for a smoke test
  python3 embed_chunks.py --full                # full rebuild (minutes; scales with vault size)
  python3 embed_chunks.py --stats               # what is in the chunk store now

By default it's incremental: it re-embeds a file when it has no chunks or its index `mtime` is newer than
its chunks' `embedded_at`, drops chunks whose path left the index (deleted or moved), and
keeps every other vector as-is. It falls back to a full rebuild when it can't trust the
store: no chunks or matrix yet, a different EMBED_MODEL, or a matrix/table mismatch.
Changing --target or --max-chunks only affects re-embedded files, so run --full after
changing either. `--limit` always implies --full (it's a smoke test).

  python3 embed_chunks.py --db /path/to/other/vault-index.db --vault /path/to/other/vault

Where the vault root comes from, in order: `--vault`, then `SECOND_BRAIN_VAULT`, then the
nearest `vault.json` above this script. The `files` table stores paths relative to the
root the indexer was run against, so the root given here must be that same one; if none
of the indexed paths exist under it, the run stops rather than embedding nothing.

Until 2026-11-15 the root was inferred from the DB's location, four directories up, which
was right only when the DB sat at `<vault>/03-Resources/tools/vault-indexer/` and silently
wrong everywhere else — the same mistake the tool-scaffold's `_tools_dir` docstring warns
about. Indexing a second vault from this checkout (`--db` elsewhere) made every file
"unreadable" and produced an empty chunk store.
"""

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import vault_config  # noqa: E402
from chunker import DEFAULT_MAX_CHUNKS, DEFAULT_TARGET_CHARS, chunk_markdown  # noqa: E402
from common import (  # noqa: E402
    EMBED_MODEL,
    changed_files_sql,
    chunk_vectors_path,
    default_db_path,
    embed,
    ensure_chunk_schema,
)

PROGRESS_EVERY = 2000
DEFAULT_DIM = 768    # nomic-embed-text; only for estimates and empty matrices
ROOT_SAMPLE = 50     # indexed paths checked against the root before an incremental run


VAULT_ENV = "SECOND_BRAIN_VAULT"


def resolve_vault_root(explicit: "Path | None", start: Path,
                       env: "dict | None" = None) -> "Path | None":
    """The vault the index describes: `--vault`, else `SECOND_BRAIN_VAULT`, else discovery.

    Discovery is `vault_config.find_vault_root(start)`: the nearest directory at or
    above `start` holding a `vault.json`. Returns None rather than guessing, so the
    caller can stop with a message that says what to pass.
    """
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    env = os.environ if env is None else env
    from_env = env.get(VAULT_ENV)
    if from_env:
        return Path(from_env).expanduser().resolve()
    return vault_config.find_vault_root(start)


def root_holds_index(conn: sqlite3.Connection, vault_root: Path,
                     sample: int = ROOT_SAMPLE) -> bool:
    """Whether any of the first `sample` indexed paths exists under `vault_root`.

    An incremental run reads only changed files, and those can all be unreadable for
    an honest reason (rows for deleted files), so "none of them read" can't tell a
    wrong root apart. A sample of the whole index can. An empty index passes.
    """
    paths = [r[0] for r in conn.execute("SELECT path FROM files ORDER BY path LIMIT ?",
                                        (sample,))]
    return not paths or any((vault_root / p).exists() for p in paths)


def plan_chunks(conn: sqlite3.Connection, vault_root: Path, target: int,
                max_chunks: int, limit: int | None = None,
                paths: list[str] | None = None,
                read_at: dict | None = None) -> tuple[list, int, int]:
    """Chunk every indexed file (or just `paths`). Reads files, embeds nothing, writes nothing.

    Returns (records, files_chunked, files_unreadable) where each record is
    (path, ordinal, heading, body, text_to_embed). If `read_at` is given it is filled
    with {path: time the file was read} for every path tried, readable or not. That
    time, not the time of embedding, becomes `embedded_at`: a save that lands after
    the read but before the embed then still reads as newer than the chunks.
    """
    if paths is None:
        paths = [r[0] for r in conn.execute("SELECT path FROM files ORDER BY path")]
    if limit:
        paths = paths[:limit]
    records, ok, bad = [], 0, 0
    for p in paths:
        f = vault_root / p
        if read_at is not None:
            read_at[p] = time.time()
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            bad += 1
            continue
        ok += 1
        for c in chunk_markdown(text, title=f.stem, target_chars=target,
                                max_chunks=max_chunks):
            records.append((p, c.ordinal, c.heading, c.body, c.text))
    return records, ok, bad


def select_changed(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
    """(paths to re-embed, paths whose chunks should go) for an incremental run.

    Keyed per file on `embedded_at`, not on the matrix's mtime, so a file that failed
    to embed keeps its old `embedded_at` (or has no chunks) and is retried next run.
    Files that chunked to nothing (empty or unreadable) are recorded in `chunk_skips`
    and re-read only when their mtime moves past that record.
    """
    changed = [r[0] for r in conn.execute(changed_files_sql(conn))]
    gone = [r[0] for r in conn.execute(
        "SELECT DISTINCT path FROM chunks WHERE path NOT IN (SELECT path FROM files) "
        "ORDER BY path")]
    return changed, gone


def incremental_blocker(conn: sqlite3.Connection, vec_path: Path) -> str | None:
    """Why an incremental run can't trust the existing store, or None if it can."""
    if not vec_path.exists():
        return "no vector matrix yet"
    try:
        n, top, models = conn.execute(
            "SELECT COUNT(*), MAX(vec_row), GROUP_CONCAT(DISTINCT model) FROM chunks"
        ).fetchone()
    except sqlite3.OperationalError:
        return "no chunks table yet"
    if not n:
        return "chunk store is empty"
    if models != EMBED_MODEL:
        return f"store was built with {models!r}, not {EMBED_MODEL!r}"
    import numpy as np
    rows = np.load(vec_path, mmap_mode="r").shape[0]
    if top >= rows:
        return f"chunks reference vec_row {top} but the matrix has {rows} rows"
    return None


def embed_records(records: list, read_at: dict | None = None) -> tuple:
    """Embed each record. Returns (matrix, done, failed_paths).

    `done` is [(record_index, embedded_at)] for every chunk that embedded; `failed_paths`
    holds any file with at least one chunk that didn't. `embedded_at` is the file's read
    time from `read_at` (see `plan_chunks`), else now.
    """
    read_at = read_at or {}
    import numpy as np
    matrix = None                         # sized on the first vector: the model sets the dimension
    done, failed, errors = [], set(), 0
    t0 = time.time()
    for i, (path, ordinal, heading, body, text) in enumerate(records):
        try:
            v = np.asarray(embed(text), dtype="float32")
            if matrix is None:
                matrix = np.zeros((len(records), v.shape[0]), dtype="float32")
            n = float(np.linalg.norm(v))
            matrix[i] = v / n if n else v     # normalise once, at write time
            done.append((i, read_at.get(path, time.time())))
        except Exception as exc:
            errors += 1
            failed.add(path)
            if errors <= 5:
                print(f"  ERROR {path}#{ordinal}: {exc}", file=sys.stderr)
        if (i + 1) % PROGRESS_EVERY == 0:
            rate = (i + 1) / (time.time() - t0)
            eta = (len(records) - i - 1) / rate / 60
            print(f"  {i + 1:,}/{len(records):,}  {rate:.0f}/s  ETA {eta:.1f} min",
                  file=sys.stderr)
    if matrix is None:                    # nothing embedded; keep the shape usable downstream
        matrix = np.zeros((len(records), DEFAULT_DIM), dtype="float32")
    return matrix, done, failed


def merge_incremental(old_rows: list, old_matrix, records: list, new_matrix,
                      done: list, failed: set, replace: set) -> tuple:
    """Splice freshly embedded chunks into the existing store. Pure; returns (rows, matrix).

    `old_rows` are (path, ordinal, heading, body, vec_row, model, embedded_at) from `chunks`.
    Old chunks survive unless their path is in `replace`. A file that failed to embed
    keeps its old chunks and none of its new ones, so it's never half-replaced. Row ids
    and vec_rows are renumbered 0..N-1 so the matrix stays dense.
    """
    import numpy as np
    dim = old_matrix.shape[1] if len(old_matrix) else new_matrix.shape[1]
    if new_matrix.shape[1] != dim and done:
        raise ValueError(f"new vectors are {new_matrix.shape[1]}-dim but the store is {dim}-dim; "
                         "run --full")
    replace = replace - failed
    kept = [r for r in old_rows if r[0] not in replace]
    fresh = [(i, at) for i, at in done if records[i][0] not in failed]
    matrix = np.concatenate([
        np.asarray(old_matrix[[r[4] for r in kept]], dtype="float32").reshape(-1, dim),
        new_matrix[[i for i, _ in fresh]].reshape(-1, dim),
    ])
    rows = [(n, p, o, h, b, n, m, at) for n, (p, o, h, b, _, m, at) in enumerate(kept)]
    base = len(rows)
    for n, (i, at) in enumerate(fresh, start=base):
        p, o, h, b, _ = records[i]
        rows.append((n, p, o, h, b, n, EMBED_MODEL, at))
    return rows, matrix


def write_skips(conn: sqlite3.Connection, skips: list) -> None:
    """Record files that chunked to nothing, and forget skips that no longer apply.

    `skips` is [(path, read_at)]. A skip goes once its path has chunks or has left the
    index. Doesn't commit; the caller does, with the rest of its writes.
    """
    ensure_chunk_schema(conn)
    conn.executemany("INSERT OR REPLACE INTO chunk_skips (path, read_at) VALUES (?, ?)", skips)
    conn.execute("DELETE FROM chunk_skips WHERE path NOT IN (SELECT path FROM files) "
                 "OR path IN (SELECT path FROM chunks)")


def write_store(conn: sqlite3.Connection, vec_path: Path, rows: list, matrix,
                skips: list = ()) -> None:
    """Replace the `chunks` table and the matrix, with the two swaps back to back.

    The matrix goes to a temp file first, so an interrupted run leaves the old store
    intact instead of a truncated .npy.
    """
    import numpy as np
    tmp = vec_path.with_name(vec_path.name + ".tmp")
    with open(tmp, "wb") as f:
        np.save(f, matrix)
    ensure_chunk_schema(conn)
    conn.execute("DELETE FROM chunks")
    conn.executemany(
        "INSERT INTO chunks (id, path, ordinal, heading, body, vec_row, model, embedded_at) "
        "VALUES (?,?,?,?,?,?,?,?)", rows)
    write_skips(conn, list(skips))
    conn.commit()
    os.replace(tmp, vec_path)


def show_stats(conn: sqlite3.Connection, vec_path: Path) -> None:
    try:
        n = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        files = conn.execute("SELECT COUNT(DISTINCT path) FROM chunks").fetchone()[0]
    except sqlite3.OperationalError:
        print("No `chunks` table yet — run without --stats to build it.")
        return
    indexed = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    print(f"Chunks stored      : {n:,}")
    # The percentage is the only part that needs guarding; an earlier version put the
    # conditional around the whole print and silently emitted a blank line on an empty vault.
    pct = f" ({files / indexed * 100:.0f}%)" if indexed else ""
    print(f"Files covered      : {files:,} / {indexed:,} indexed{pct}")
    if not indexed:
        print("Index is empty     : run `vault_indexer.py index` first")
    if vec_path.exists():
        mb = vec_path.stat().st_size / 1024 / 1024
        print(f"Vector matrix      : {vec_path.name}, {mb:.0f} MB")
        try:
            import numpy as np
            print(f"Matrix shape       : {np.load(vec_path, mmap_mode='r').shape}")
        except Exception as exc:
            print(f"Matrix unreadable  : {exc}")
    else:
        print(f"Vector matrix      : MISSING ({vec_path.name}) — retrieval will return nothing")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build the chunked body-text index (chunks table + vector matrix)")
    parser.add_argument("--db", type=Path, default=None,
                        help="Index path (default: ../vault-indexer/vault-index.db)")
    parser.add_argument("--vault", type=Path, default=None,
                        help=f"Vault root the index was built against (default: ${VAULT_ENV}, "
                             "else the nearest vault.json above this script)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Chunk and report only — no embedding, no writes")
    parser.add_argument("--stats", action="store_true", help="Show chunk-store coverage and exit")
    parser.add_argument("--full", action="store_true",
                        help="Re-embed everything (minutes). Default is incremental: only files "
                             "changed since they were embedded, falling back to full if the "
                             "store can't be trusted")
    parser.add_argument("--incremental", action="store_true",
                        help=argparse.SUPPRESS)   # the default since 0.5.0; accepted for old callers
    parser.add_argument("--limit", type=int, default=None,
                        help="Only process the first N files (smoke test)")
    parser.add_argument("--target", type=int, default=DEFAULT_TARGET_CHARS,
                        help=f"Target chunk size in chars (default: {DEFAULT_TARGET_CHARS})")
    parser.add_argument("--max-chunks", type=int, default=DEFAULT_MAX_CHUNKS,
                        help=f"Per-file chunk cap (default: {DEFAULT_MAX_CHUNKS})")
    args = parser.parse_args()

    db_path = (args.db or default_db_path()).resolve()
    if not db_path.exists():
        print(f"DB not found: {db_path}\nRun vault_indexer.py index first.", file=sys.stderr)
        sys.exit(1)
    vec_path = chunk_vectors_path(db_path)
    conn = sqlite3.connect(db_path)

    if args.stats:
        show_stats(conn, vec_path)
        conn.close()
        return

    vault_root = resolve_vault_root(args.vault, Path(__file__).resolve().parent)
    if vault_root is None:
        print(f"error: could not locate the vault root (no vault.json above here); "
              f"pass --vault or set {VAULT_ENV}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    if not root_holds_index(conn, vault_root):
        print(f"error: none of the first {ROOT_SAMPLE} indexed paths exist under {vault_root}. "
              f"The index was built against a different root; pass --vault or set {VAULT_ENV}.",
              file=sys.stderr)
        conn.close()
        sys.exit(1)
    print(f"Vault root : {vault_root}", file=sys.stderr)
    print(f"Index      : {db_path}", file=sys.stderr)

    incremental = not args.full and not args.limit
    if incremental:
        why = incremental_blocker(conn, vec_path)
        if why:
            print(f"Incremental not possible ({why}); doing a full rebuild.", file=sys.stderr)
            incremental = False

    changed = gone = None
    if incremental:
        changed, gone = select_changed(conn)
        print(f"Incremental: {len(changed):,} files to (re)embed, "
              f"{len(gone):,} paths gone from the index", file=sys.stderr)
        if not changed and not gone:
            print("Nothing to do: the chunk store is current.", file=sys.stderr)
            conn.close()
            return

    t0 = time.time()
    read_at: dict = {}
    records, ok, bad = plan_chunks(conn, vault_root, args.target, args.max_chunks, args.limit,
                                   paths=changed, read_at=read_at)
    print(f"Chunked {ok:,} files ({bad} unreadable) -> {len(records):,} chunks "
          f"in {time.time() - t0:.1f}s", file=sys.stderr)
    has_chunks = {r[0] for r in records}
    skips = [(p, at) for p, at in read_at.items() if p not in has_chunks]

    if incremental and not records and not gone and not args.dry_run:
        # Only empty/unreadable files "changed". Record them so they aren't selected
        # again until they change; the vectors themselves are untouched.
        write_skips(conn, skips)
        conn.commit()
        print("Nothing to embed: the changed files have no chunkable text.", file=sys.stderr)
        conn.close()
        return

    if args.dry_run and incremental:
        print(f"\n--dry-run: nothing embedded, nothing written.", file=sys.stderr)
        print(f"  would embed   : {len(records):,} chunks (~{len(records) * 0.02:.0f} s)",
              file=sys.stderr)
        print(f"  would drop    : chunks for {len(gone):,} gone paths", file=sys.stderr)
        for p in changed[:20]:
            print(f"    {p}", file=sys.stderr)
        if len(changed) > 20:
            print(f"    … and {len(changed) - 20:,} more", file=sys.stderr)
        conn.close()
        return

    if args.dry_run:
        est = len(records) * 0.028
        print(f"\n--dry-run: nothing embedded, nothing written.", file=sys.stderr)
        print(f"  would embed   : {len(records):,} chunks (~{est / 60:.0f} min)", file=sys.stderr)
        print(f"  would write   : {vec_path} (~{len(records) * DEFAULT_DIM * 4 / 1024 / 1024:.0f} MB at {DEFAULT_DIM}-dim)",
              file=sys.stderr)
        print(f"  would replace : `chunks` table ({len(records):,} rows)", file=sys.stderr)
        by = {}
        for p, *_ in records:
            by[p.split("/")[0]] = by.get(p.split("/")[0], 0) + 1
        print("  by pillar:", file=sys.stderr)
        for k, v in sorted(by.items(), key=lambda x: -x[1]):
            print(f"    {k:<22} {v:>7,}", file=sys.stderr)
        conn.close()
        return

    import numpy as np
    t0 = time.time()
    new_matrix, done, failed = embed_records(records, read_at)

    if records and not done:
        # The backend is down or misconfigured. Writing now would replace a good store
        # with an empty one (full) or rewrite it for nothing (incremental).
        print(f"\nerror: none of {len(records):,} chunks embedded; the store was not changed.",
              file=sys.stderr)
        conn.close()
        sys.exit(1)

    if incremental:
        old_rows = conn.execute(
            "SELECT path, ordinal, heading, body, vec_row, model, embedded_at "
            "FROM chunks ORDER BY vec_row").fetchall()
        rows, matrix = merge_incremental(
            old_rows, np.load(vec_path, mmap_mode="r"), records, new_matrix,
            done, failed, set(changed) | set(gone))
    else:
        # A file with any failed chunk gets none of its chunks, so it has no chunks
        # and the next incremental run retries it instead of keeping it half-embedded.
        kept = [(i, at) for i, at in done if records[i][0] not in failed]
        rows = [(n, *records[i][:4], n, EMBED_MODEL, at) for n, (i, at) in enumerate(kept)]
        matrix = new_matrix[[i for i, _ in kept]].reshape(-1, new_matrix.shape[1])

    write_store(conn, vec_path, rows, matrix, skips)
    conn.close()

    mode = "incremental" if incremental else "full"
    print(f"\nDone ({mode}) in {(time.time() - t0) / 60:.1f} min. "
          f"chunks={len(rows):,} embedded={len(done):,} files_failed={len(failed)} "
          f"matrix={vec_path}", file=sys.stderr)


if __name__ == "__main__":
    main()

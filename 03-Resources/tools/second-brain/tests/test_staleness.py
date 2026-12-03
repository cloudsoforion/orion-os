"""Spec for the stale-index warning in common.py.

`vault_indexer.py summary` refreshes the `files` table but never embeds, so the
chunk vectors silently fall behind, and search answers from an old vault.
"""
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import common  # noqa: E402
from common import (  # noqa: E402
    CHUNK_VECTORS_NAME,
    chunk_staleness,
    ensure_chunk_schema,
    format_staleness,
)

BUILT = 1_000_000.0


def _index(tmp_path, file_mtimes, vectors=True, embedded_at=BUILT):
    """Notes `note<i>.md` with the given mtimes, each with one chunk embedded at `embedded_at`
    (None: no chunk)."""
    db = tmp_path / "vault-index.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE files (path TEXT PRIMARY KEY, mtime REAL NOT NULL)")
    conn.executemany("INSERT INTO files VALUES (?, ?)",
                     [(f"note{i}.md", m) for i, m in enumerate(file_mtimes)])
    ensure_chunk_schema(conn)
    if embedded_at is not None:
        conn.executemany("INSERT INTO chunks VALUES (?,?,0,'','b',?,'m',?)",
                         [(i, f"note{i}.md", i, embedded_at) for i in range(len(file_mtimes))])
    conn.commit()
    conn.close()
    if vectors:
        vec = tmp_path / CHUNK_VECTORS_NAME
        vec.write_bytes(b"")
        os.utime(vec, (BUILT, BUILT))
    return db


class TestChunkStaleness:
    def test_counts_notes_changed_after_the_vectors_were_built(self, tmp_path):
        db = _index(tmp_path, [BUILT - 10, BUILT + 10, BUILT + 20])
        stale = chunk_staleness(db)
        assert (stale["built"], stale["changed_since"]) == (BUILT, 2)

    def test_current_vectors_report_nothing_changed(self, tmp_path):
        db = _index(tmp_path, [BUILT - 10, BUILT - 5])
        assert chunk_staleness(db)["changed_since"] == 0

    def test_db_touched_without_new_notes_is_not_stale(self, tmp_path):
        # `summary` rewrites the DB daily; that alone must not trigger the warning.
        db = _index(tmp_path, [BUILT - 10])
        os.utime(db, (BUILT + 86400, BUILT + 86400))
        assert format_staleness(chunk_staleness(db)) is None

    def test_no_vectors_file_returns_none(self, tmp_path):
        db = _index(tmp_path, [BUILT + 10], vectors=False)
        assert chunk_staleness(db) is None

    def test_rewritten_matrix_does_not_hide_unembedded_notes(self, tmp_path):
        # A run whose embeds all failed still rewrote the matrix once; the notes'
        # chunks are what say whether they were embedded, not the matrix mtime.
        db = _index(tmp_path, [BUILT + 10, BUILT + 20])
        later = BUILT + 1000
        os.utime(tmp_path / CHUNK_VECTORS_NAME, (later, later))
        assert chunk_staleness(db)["changed_since"] == 2

    def test_note_with_no_chunks_is_stale_unless_recorded_as_skipped(self, tmp_path):
        db = _index(tmp_path, [BUILT - 10], embedded_at=None)
        assert chunk_staleness(db)["changed_since"] == 1
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO chunk_skips VALUES ('note0.md', ?)", (BUILT,))
        conn.commit()
        conn.close()
        assert chunk_staleness(db)["changed_since"] == 0

    def test_store_without_skips_table_still_works(self, tmp_path):
        db = _index(tmp_path, [BUILT + 10])
        conn = sqlite3.connect(db)
        conn.execute("DROP TABLE chunk_skips")
        conn.commit()
        conn.close()
        assert chunk_staleness(db)["changed_since"] == 1

    def test_db_without_files_table_returns_none(self, tmp_path):
        db = tmp_path / "vault-index.db"
        sqlite3.connect(db).close()
        (tmp_path / CHUNK_VECTORS_NAME).write_bytes(b"")
        assert chunk_staleness(db) is None


class TestFormatStaleness:
    def test_warning_names_age_count_and_the_fix(self):
        msg = format_staleness({"built": BUILT, "changed_since": 467},
                               now=BUILT + 17 * 86400)
        assert "17d ago" in msg and "467 notes changed" in msg
        assert "embed_chunks.py" in msg

    def test_non_default_index_is_named_in_the_fix(self, tmp_path, monkeypatch):
        monkeypatch.setattr(common, "default_db_path", lambda: tmp_path / "main.db")
        other = str(tmp_path / "proj" / "vault-index.db")
        msg = format_staleness({"built": BUILT, "changed_since": 1, "db": other})
        assert msg.endswith(f"embed_chunks.py --db {other}")
        main = str(tmp_path / "main.db")
        msg = format_staleness({"built": BUILT, "changed_since": 1, "db": main})
        assert msg.endswith("embed_chunks.py")

    def test_nothing_changed_returns_none(self):
        assert format_staleness({"built": BUILT, "changed_since": 0}) is None

    def test_none_input_returns_none(self):
        assert format_staleness(None) is None

"""Spec for the stale-index warning in common.py.

`vault_indexer.py summary` refreshes the `files` table but never embeds, so the
chunk vectors silently fall behind, and search answers from an old vault.
"""
import os
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from common import CHUNK_VECTORS_NAME, chunk_staleness, format_staleness  # noqa: E402

BUILT = 1_000_000.0


def _index(tmp_path, file_mtimes, vectors=True):
    db = tmp_path / "vault-index.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE files (path TEXT PRIMARY KEY, mtime REAL NOT NULL)")
    conn.executemany("INSERT INTO files VALUES (?, ?)",
                     [(f"note{i}.md", m) for i, m in enumerate(file_mtimes)])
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
        assert chunk_staleness(db) == {"built": BUILT, "changed_since": 2}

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

    def test_nothing_changed_returns_none(self):
        assert format_staleness({"built": BUILT, "changed_since": 0}) is None

    def test_none_input_returns_none(self):
        assert format_staleness(None) is None

"""Spec for incremental `embed_chunks.py` (the default since 0.5.0; `--full` rebuilds).

A full rebuild re-embeds every chunk (minutes, on a large vault) even when a handful
of notes changed. Incremental re-embeds only files whose index mtime is newer than their
chunks' `embedded_at`, drops chunks for paths gone from the index, and keeps the rest.

No Ollama: `embed` is monkeypatched to a deterministic vector keyed on the text.
"""
import sqlite3
import sys
import zlib
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import embed_chunks  # noqa: E402
from common import CHUNK_VECTORS_NAME, EMBED_MODEL, ensure_chunk_schema  # noqa: E402
from embed_chunks import (  # noqa: E402
    incremental_blocker,
    merge_incremental,
    select_changed,
    write_store,
)


def _conn(files, chunks=()):
    """`files`: {path: mtime}. `chunks`: (path, embedded_at[, model]) one row each."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE files (path TEXT PRIMARY KEY, mtime REAL NOT NULL)")
    conn.executemany("INSERT INTO files VALUES (?, ?)", files.items())
    ensure_chunk_schema(conn)
    for n, c in enumerate(chunks):
        path, at, model = (*c, EMBED_MODEL) if len(c) == 2 else c
        conn.execute("INSERT INTO chunks VALUES (?,?,?,?,?,?,?,?)",
                     (n, path, 0, "", "body", n, model, at))
    conn.commit()
    return conn


class TestSelectChanged:
    def test_edited_file_is_selected_untouched_file_is_not(self):
        conn = _conn({"a.md": 200, "b.md": 50}, [("a.md", 100), ("b.md", 100)])
        assert select_changed(conn) == (["a.md"], [])

    def test_new_file_with_no_chunks_is_selected(self):
        conn = _conn({"a.md": 50, "new.md": 50}, [("a.md", 100)])
        assert select_changed(conn)[0] == ["new.md"]

    def test_path_gone_from_index_is_dropped(self):
        # A move shows up as the old path gone plus the new path with no chunks.
        conn = _conn({"moved/a.md": 50}, [("a.md", 100)])
        assert select_changed(conn) == (["moved/a.md"], ["a.md"])

    def test_file_recorded_as_skipped_is_not_selected_until_it_changes(self):
        conn = _conn({"empty.md": 50, "a.md": 50}, [("a.md", 100)])
        conn.execute("INSERT INTO chunk_skips VALUES ('empty.md', 100)")
        assert select_changed(conn)[0] == []
        conn.execute("UPDATE files SET mtime = 150 WHERE path = 'empty.md'")
        assert select_changed(conn)[0] == ["empty.md"]

    def test_any_chunk_older_than_the_file_selects_it(self):
        conn = _conn({"a.md": 150}, [("a.md", 100), ("a.md", 200)])
        assert select_changed(conn)[0] == ["a.md"]


class TestIncrementalBlocker:
    def _store(self, tmp_path, conn, rows):
        vec = tmp_path / CHUNK_VECTORS_NAME
        np.save(vec, np.zeros((rows, 768), dtype="float32"))
        return vec

    def test_trustworthy_store_has_no_blocker(self, tmp_path):
        conn = _conn({"a.md": 1}, [("a.md", 1), ("a.md", 1)])
        assert incremental_blocker(conn, self._store(tmp_path, conn, 2)) is None

    def test_missing_matrix_blocks(self, tmp_path):
        conn = _conn({"a.md": 1}, [("a.md", 1)])
        assert "no vector matrix" in incremental_blocker(conn, tmp_path / "nope.npy")

    def test_empty_store_blocks(self, tmp_path):
        conn = _conn({"a.md": 1})
        assert "empty" in incremental_blocker(conn, self._store(tmp_path, conn, 0))

    def test_different_model_blocks(self, tmp_path):
        conn = _conn({"a.md": 1}, [("a.md", 1, "other-model")])
        assert "other-model" in incremental_blocker(conn, self._store(tmp_path, conn, 1))

    def test_vec_row_past_the_matrix_blocks(self, tmp_path):
        conn = _conn({"a.md": 1}, [("a.md", 1), ("a.md", 1), ("a.md", 1)])
        assert "matrix has 2 rows" in incremental_blocker(conn, self._store(tmp_path, conn, 2))


def _vec(k):
    v = np.zeros(768, dtype="float32")
    v[k] = 1.0
    return v


class TestMergeIncremental:
    OLD_ROWS = [("a.md", 0, "", "a0", 0, EMBED_MODEL, 1.0),
                ("b.md", 0, "", "b0", 1, EMBED_MODEL, 1.0),
                ("b.md", 1, "", "b1", 2, EMBED_MODEL, 1.0)]
    OLD_MATRIX = np.stack([_vec(0), _vec(1), _vec(2)])

    def test_replaces_changed_file_and_keeps_the_rest(self):
        records = [("b.md", 0, "", "B0", "t")]
        rows, m = merge_incremental(self.OLD_ROWS, self.OLD_MATRIX, records,
                                    np.stack([_vec(9)]), [(0, 5.0)], set(), {"b.md"})
        assert [(r[1], r[4]) for r in rows] == [("a.md", "a0"), ("b.md", "B0")]
        assert [r[5] for r in rows] == [0, 1]           # dense, renumbered
        assert np.array_equal(m, np.stack([_vec(0), _vec(9)]))
        assert rows[1][7] == 5.0                        # fresh embedded_at

    def test_gone_path_is_dropped(self):
        rows, m = merge_incremental(self.OLD_ROWS, self.OLD_MATRIX, [],
                                    np.zeros((0, 768), dtype="float32"), [], set(), {"a.md"})
        assert {r[1] for r in rows} == {"b.md"}
        assert m.shape == (2, 768)
        assert np.array_equal(m[0], _vec(1))            # vectors follow their chunks

    def test_failed_file_keeps_its_old_chunks_and_none_of_its_new_ones(self):
        records = [("b.md", 0, "", "B0", "t"), ("b.md", 1, "", "B1", "t")]
        rows, m = merge_incremental(self.OLD_ROWS, self.OLD_MATRIX, records,
                                    np.stack([_vec(8), _vec(9)]), [(0, 5.0)],
                                    {"b.md"}, {"b.md"})
        assert [r[4] for r in rows] == ["a0", "b0", "b1"]
        assert np.array_equal(m, self.OLD_MATRIX)


class TestWriteStore:
    def test_swaps_table_and_matrix_and_leaves_no_temp_file(self, tmp_path):
        conn = _conn({"a.md": 1}, [("a.md", 1), ("a.md", 1)])
        vec = tmp_path / CHUNK_VECTORS_NAME
        rows = [(0, "a.md", 0, "", "x", 0, EMBED_MODEL, 2.0)]
        write_store(conn, vec, rows, np.stack([_vec(3)]))
        assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
        assert np.load(vec).shape == (1, 768)
        assert not (tmp_path / (CHUNK_VECTORS_NAME + ".tmp")).exists()


# --- end to end through main(), with embed() stubbed ------------------------------

@pytest.fixture
def vault(tmp_path, monkeypatch):
    """A vault in tmp_path, passed with --vault, plus a call counter on embed()."""
    db_dir = tmp_path / "03-Resources" / "tools" / "vault-indexer"
    db_dir.mkdir(parents=True)
    db = db_dir / "vault-index.db"
    calls = []

    def fake_embed(text, timeout=30):
        calls.append(text)
        return _vec(zlib.crc32(text.encode()) % 768)

    monkeypatch.setattr(embed_chunks, "embed", fake_embed)

    def write(path, body, mtime):
        f = tmp_path / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, mtime REAL)")
        conn.execute("INSERT OR REPLACE INTO files VALUES (?, ?)", (path, mtime))
        conn.commit()
        conn.close()

    def drop(path):
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM files WHERE path = ?", (path,))
        conn.commit()
        conn.close()

    def run(*flags, root=tmp_path):
        calls.clear()
        monkeypatch.setattr(sys, "argv", ["embed_chunks.py", "--db", str(db), "--vault", str(root), *flags])
        embed_chunks.main()
        conn = sqlite3.connect(db)
        paths = sorted({r[0] for r in conn.execute("SELECT path FROM chunks")})
        conn.close()
        return len(calls), paths, np.load(db_dir / CHUNK_VECTORS_NAME).shape[0]

    return write, drop, run


def test_incremental_only_embeds_what_changed(vault):
    write, drop, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    write("b.md", "# B\nbeta text that is long enough to chunk", 1.0)
    full_calls, paths, rows = run()
    assert paths == ["a.md", "b.md"] and full_calls == rows

    assert run()[0] == 0                       # nothing changed

    write("b.md", "# B\nbeta edited, and long enough to chunk", 9e12)                   # edited after embedding
    write("c.md", "# C\ngamma text that is long enough to chunk", 1.0)                          # new
    drop("a.md")                                              # deleted
    calls, paths, rows = run()
    assert paths == ["b.md", "c.md"]
    assert calls == rows                                      # a.md dropped, nothing re-embedded twice


def test_incremental_without_a_store_falls_back_to_full(vault):
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    calls, paths, _ = run()
    assert paths == ["a.md"] and calls > 0


def test_full_flag_re_embeds_everything(vault):
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    write("b.md", "# B\nbeta text that is long enough to chunk", 1.0)
    run()
    assert run()[0] == 0                                      # default: nothing changed
    calls, paths, rows = run("--full")
    assert paths == ["a.md", "b.md"] and calls == rows == 2


def test_old_incremental_flag_is_still_accepted(vault):
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    run()
    assert run("--incremental")[0] == 0


def test_rows_for_deleted_files_do_not_stop_an_incremental_run(vault, tmp_path):
    """A `files` row whose file is gone from disk has no chunks, so every incremental
    run retries it and finds it unreadable. That alone must not read as a wrong root."""
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    run()
    write("gone.md", "# Gone\nshort-lived note, long enough to chunk", 1.0)
    (tmp_path / "gone.md").unlink()           # deleted on disk, row left in `files`
    calls, paths, _ = run()
    assert calls == 0 and paths == ["a.md"]


def test_wrong_root_stops_before_embedding(vault, tmp_path):
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(SystemExit) as exc:
        run(root=elsewhere)
    assert exc.value.code == 1


def test_embedded_at_is_when_the_file_was_read_not_when_it_embedded(monkeypatch):
    """A save landing between the read and the embed must still read as newer than
    the chunks, or the edit is never embedded."""
    monkeypatch.setattr(embed_chunks, "embed", lambda text, timeout=30: _vec(0))
    records = [("a.md", 0, "", "b", "t"), ("b.md", 0, "", "b", "t")]
    _, done, _ = embed_chunks.embed_records(records, {"a.md": 1000.0})
    assert done[0] == (0, 1000.0)                 # the read time, not now
    assert done[1][1] > 1000.0                    # no read time recorded: now


def test_plan_chunks_records_a_read_time_for_every_path_tried(tmp_path):
    (tmp_path / "a.md").write_text("# A\nalpha text that is long enough to chunk")
    conn = _conn({"a.md": 1, "missing.md": 1})
    read_at = {}
    embed_chunks.plan_chunks(conn, tmp_path, 1500, 40, read_at=read_at)
    assert set(read_at) == {"a.md", "missing.md"}


def test_full_rebuild_drops_a_partly_failed_file_so_the_next_run_retries_it(vault, monkeypatch):
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    write("b.md", "# B\nbeta text that is long enough to chunk", 1.0)
    good = embed_chunks.embed

    def flaky(text, timeout=30):
        if "beta" in text:
            raise RuntimeError("timeout")
        return good(text)

    monkeypatch.setattr(embed_chunks, "embed", flaky)
    _, paths, rows = run("--full")
    assert paths == ["a.md"] and rows == 1      # no half-stored b.md
    monkeypatch.setattr(embed_chunks, "embed", good)
    calls, paths, _ = run()
    assert paths == ["a.md", "b.md"] and calls == 1


def test_a_run_that_embeds_nothing_leaves_the_store_alone(vault, monkeypatch, tmp_path):
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    run()
    vec = tmp_path / "03-Resources/tools/vault-indexer" / CHUNK_VECTORS_NAME
    before = vec.read_bytes()

    def down(text, timeout=30):
        raise RuntimeError("Ollama unreachable")

    monkeypatch.setattr(embed_chunks, "embed", down)
    with pytest.raises(SystemExit) as exc:
        run("--full")
    assert exc.value.code == 1
    assert vec.read_bytes() == before
    conn = sqlite3.connect(tmp_path / "03-Resources/tools/vault-indexer/vault-index.db")
    assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    conn.close()


def test_empty_file_is_read_once_then_left_alone(vault, tmp_path):
    write, _, run = vault
    write("a.md", "# A\nalpha text that is long enough to chunk", 1.0)
    write("empty.md", "", 1.0)
    run()
    conn = sqlite3.connect(tmp_path / "03-Resources/tools/vault-indexer/vault-index.db")
    assert select_changed(conn) == ([], [])
    conn.close()
    write("empty.md", "# Now\nit has text that is long enough to chunk", 9e12)
    calls, paths, _ = run()
    assert paths == ["a.md", "empty.md"] and calls == 1

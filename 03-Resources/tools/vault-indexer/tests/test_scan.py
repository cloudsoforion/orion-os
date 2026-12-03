"""
Tests for scan_vault() — filesystem + in-memory DB.
"""
import os
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from vault_indexer import scan_vault, format_daily_summary


def _set_mtime(p: Path, d: date):
    """Set a file's mtime to local noon on date d (epoch seconds)."""
    ts = time.mktime(d.timetuple()) + 12 * 3600
    os.utime(p, (ts, ts))


@pytest.fixture
def tmp_vault(tmp_path):
    """A minimal vault with a few markdown files."""
    (tmp_path / "vault.json").write_text("{}", encoding="utf-8")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "file-a.md").write_text("# Note A\n## Section One\n")
    (tmp_path / "notes" / "file-b.md").write_text("# Note B\n")
    (tmp_path / ".trash").mkdir()
    (tmp_path / ".trash" / "deleted.md").write_text("# Deleted\n")
    return tmp_path


@pytest.fixture
def mem_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("""
        CREATE TABLE files (
            path TEXT NOT NULL PRIMARY KEY,
            inode INTEGER NOT NULL,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL,
            extracted TEXT,
            indexed_at REAL NOT NULL,
            content_hash TEXT,
            content_mtime REAL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_inode ON files(inode)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mtime ON files(mtime)")
    conn.commit()
    return conn


class TestScanVault:
    def test_new_files_are_inserted(self, tmp_vault, mem_db):
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["new"] == 2
        assert stats["updated"] == 0
        rows = mem_db.execute("SELECT path FROM files").fetchall()
        paths = {r[0] for r in rows}
        assert "notes/file-a.md" in paths
        assert "notes/file-b.md" in paths

    def test_trash_is_skipped(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        paths = {r[0] for r in mem_db.execute("SELECT path FROM files").fetchall()}
        assert not any(".trash" in p for p in paths)

    def test_unchanged_files_are_skipped(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["unchanged"] == 2
        assert stats["new"] == 0
        assert stats["updated"] == 0

    def test_modified_file_is_updated(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        time.sleep(0.01)
        # Touch the file to update mtime
        p = tmp_vault / "notes" / "file-a.md"
        p.write_text("# Note A Modified\n## New Section\n")
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["updated"] == 1
        assert stats["unchanged"] == 1

    def test_new_file_after_initial_scan(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        (tmp_vault / "notes" / "file-c.md").write_text("# Note C\n")
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["new"] == 1

    def test_move_detection(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        # Move file-b to a new location
        src = tmp_vault / "notes" / "file-b.md"
        dst = tmp_vault / "notes" / "file-b-renamed.md"
        os.rename(src, dst)
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["moved"] == 1
        paths = {r[0] for r in mem_db.execute("SELECT path FROM files").fetchall()}
        assert "notes/file-b-renamed.md" in paths
        assert "notes/file-b.md" not in paths

    def test_non_markdown_files_skipped(self, tmp_vault, mem_db):
        (tmp_vault / "notes" / "script.py").write_text("print('hello')")
        (tmp_vault / "notes" / "config.yaml").write_text("key: value")
        scan_vault(tmp_vault, mem_db)
        paths = {r[0] for r in mem_db.execute("SELECT path FROM files").fetchall()}
        assert not any(p.endswith(".py") or p.endswith(".yaml") for p in paths)

    def test_folder_filter(self, tmp_vault, mem_db):
        (tmp_vault / "other").mkdir()
        (tmp_vault / "other" / "excluded.md").write_text("# Excluded\n")
        scan_vault(tmp_vault, mem_db, folders=["notes"])
        paths = {r[0] for r in mem_db.execute("SELECT path FROM files").fetchall()}
        assert not any("other" in p for p in paths)
        assert any("notes" in p for p in paths)

    def test_extracted_json_stored(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        row = mem_db.execute(
            "SELECT extracted FROM files WHERE path = 'notes/file-a.md'"
        ).fetchone()
        assert row is not None
        import json
        ext = json.loads(row[0])
        assert ext["title"] == "Note A"
        assert any(h["text"] == "Section One" for h in ext["headings"])


def _paths(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT path FROM files").fetchall()}


def _add_row(conn, path: str, inode: int = 999_999) -> None:
    """A row the walk can't produce on its own, e.g. from an older scan."""
    conn.execute("INSERT INTO files (path, inode, mtime, size, extracted, indexed_at) "
                 "VALUES (?, ?, 0, 0, '{}', 0)", (path, inode))
    conn.commit()


class TestDeletedFiles:
    """A file deleted from disk loses its row; nothing else does (vault-indexer 0.8.1).

    Before 0.8.1 nothing removed rows, so a deleted note's chunks stayed searchable:
    second-brain only drops chunks whose path has left `files`.
    """

    def test_deleted_file_loses_its_row(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        (tmp_vault / "notes" / "file-b.md").unlink()
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["removed"] == 1
        assert _paths(mem_db) == {"notes/file-a.md"}

    def test_nothing_deleted_means_nothing_removed(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        assert scan_vault(tmp_vault, mem_db)["removed"] == 0

    def test_a_move_is_not_a_removal(self, tmp_vault, mem_db):
        scan_vault(tmp_vault, mem_db)
        os.rename(tmp_vault / "notes" / "file-b.md", tmp_vault / "notes" / "file-b2.md")
        stats = scan_vault(tmp_vault, mem_db)
        assert (stats["moved"], stats["removed"]) == (1, 0)
        assert _paths(mem_db) == {"notes/file-a.md", "notes/file-b2.md"}

    def test_folder_filter_only_removes_inside_its_folders(self, tmp_vault, mem_db):
        (tmp_vault / "other").mkdir()
        (tmp_vault / "other" / "o.md").write_text("# O\n")
        scan_vault(tmp_vault, mem_db)
        (tmp_vault / "other" / "o.md").unlink()
        (tmp_vault / "notes" / "file-b.md").unlink()
        stats = scan_vault(tmp_vault, mem_db, folders=["notes"])
        assert stats["removed"] == 1
        assert _paths(mem_db) == {"notes/file-a.md", "other/o.md"}   # other/ was not walked

    def test_row_for_a_file_that_still_exists_is_kept(self, tmp_vault, mem_db):
        """`.trash/` is pruned from the walk, so its file is never seen, but it exists."""
        _add_row(mem_db, ".trash/deleted.md")
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["removed"] == 0
        assert ".trash/deleted.md" in _paths(mem_db)

    def test_a_walk_that_finds_nothing_removes_nothing(self, tmp_path, mem_db):
        """A wrong or empty root must not empty the index."""
        _add_row(mem_db, "notes/gone.md")
        empty = tmp_path / "empty"
        empty.mkdir()
        stats = scan_vault(empty, mem_db)
        assert (stats["scanned"], stats["removed"]) == (0, 0)
        assert _paths(mem_db) == {"notes/gone.md"}


class TestRemovalGuards:
    """Guards on removal: a wrong root or a missing part of the vault must not wipe rows."""

    def _vault(self, root: Path, n: int) -> Path:
        (root / "notes").mkdir(parents=True)
        for i in range(n):
            (root / "notes" / f"n{i:02}.md").write_text(f"# N{i}\n")
        return root

    def test_mass_removal_is_refused_and_says_why(self, tmp_path, mem_db):
        vault = self._vault(tmp_path / "v", 40)
        scan_vault(vault, mem_db)
        for f in sorted((vault / "notes").iterdir())[:39]:
            f.unlink()                              # e.g. an evicted sync folder
        stats = scan_vault(vault, mem_db)
        assert stats["removed"] == 0
        assert "39 of 40 rows" in stats["removal_refused"]
        assert len(_paths(mem_db)) == 40

    def test_mass_removal_goes_through_when_allowed(self, tmp_path, mem_db):
        vault = self._vault(tmp_path / "v", 40)
        scan_vault(vault, mem_db)
        for f in sorted((vault / "notes").iterdir())[:39]:
            f.unlink()
        stats = scan_vault(vault, mem_db, allow_mass_removal=True)
        assert (stats["removed"], stats["removal_refused"]) == (39, None)

    def test_removal_under_the_limit_is_not_refused(self, tmp_path, mem_db):
        vault = self._vault(tmp_path / "v", 40)
        scan_vault(vault, mem_db)
        for f in sorted((vault / "notes").iterdir())[:10]:
            f.unlink()
        assert scan_vault(vault, mem_db)["removed"] == 10

    def test_wrong_root_holding_one_note_removes_nothing(self, tmp_path, mem_db):
        vault = self._vault(tmp_path / "v", 3)
        scan_vault(vault, mem_db)
        wrong = tmp_path / "wrong"
        wrong.mkdir()
        (wrong / "README.md").write_text("# Readme\n")
        stats = scan_vault(wrong, mem_db)
        assert stats["removed"] == 0
        assert "last scanned at" in stats["removal_refused"]
        assert {f"notes/n{i:02}.md" for i in range(3)} <= _paths(mem_db)

    def test_moved_vault_with_nothing_missing_records_the_new_root(self, tmp_path, mem_db):
        vault = self._vault(tmp_path / "v", 3)
        scan_vault(vault, mem_db)
        moved = tmp_path / "moved"
        vault.rename(moved)
        assert scan_vault(moved, mem_db)["removal_refused"] is None
        (moved / "notes" / "n00.md").unlink()
        assert scan_vault(moved, mem_db)["removed"] == 1

    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                        reason="root can list a mode-000 directory")
    def test_rows_under_an_unreadable_directory_are_kept(self, tmp_path, mem_db):
        vault = self._vault(tmp_path / "v", 2)
        (vault / "locked").mkdir()
        (vault / "locked" / "x.md").write_text("# X\n")
        scan_vault(vault, mem_db)
        (vault / "locked").chmod(0)
        try:
            stats = scan_vault(vault, mem_db)
        finally:
            (vault / "locked").chmod(0o755)
        assert stats["removed"] == 0
        assert "locked/x.md" in _paths(mem_db)

    def test_folders_scan_of_an_emptied_folder_removes_its_rows(self, tmp_vault, mem_db):
        (tmp_vault / "work").mkdir()
        (tmp_vault / "work" / "w.md").write_text("# W\n")
        scan_vault(tmp_vault, mem_db)
        (tmp_vault / "work" / "w.md").unlink()
        stats = scan_vault(tmp_vault, mem_db, folders=["work"])
        assert stats["removed"] == 1
        assert "work/w.md" not in _paths(mem_db)

    def test_row_for_another_spelling_of_a_seen_file_is_removed(self, tmp_vault, mem_db):
        """On a case-insensitive filesystem `Notes/file-a.md` opens `notes/file-a.md`.
        A symlinked directory (which os.walk doesn't follow) stands in for that here."""
        (tmp_vault / "Alias").symlink_to(tmp_vault / "notes", target_is_directory=True)
        _add_row(mem_db, "Alias/file-a.md")
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["removed"] == 1
        assert "Alias/file-a.md" not in _paths(mem_db)
        assert "notes/file-a.md" in _paths(mem_db)


class TestDailySummaryExcludesMovedOnlyFiles:
    """A file that was only *moved* (content unchanged) must not appear as
    activity in the daily summary for the move day — even though the move
    bumped its filesystem mtime (as the 2026-07-07 reorg did to ~120 files)."""

    def test_moved_only_file_excluded_from_daily_summary(self, tmp_vault, mem_db):
        p = tmp_vault / "notes" / "file-a.md"
        content_day = date(2026, 1, 1)
        _set_mtime(p, content_day)
        scan_vault(tmp_vault, mem_db)

        # Simulate an Obsidian move on a later day: path changes, content
        # identical, but the move bumps mtime to move-time.
        move_day = date(2026, 6, 15)
        (tmp_vault / "notes" / "moved").mkdir()
        dst = tmp_vault / "notes" / "moved" / "file-a.md"
        os.rename(p, dst)
        _set_mtime(dst, move_day)
        stats = scan_vault(tmp_vault, mem_db)
        assert stats["moved"] == 1

        summary = format_daily_summary(mem_db, move_day, None)
        assert "file-a" not in summary, "moved-only file leaked into the daily summary"

    def test_content_edit_still_appears(self, tmp_vault, mem_db):
        """Guard: a genuine content edit on the day still shows up."""
        scan_vault(tmp_vault, mem_db)
        edit_day = date(2026, 6, 15)
        p = tmp_vault / "notes" / "file-b.md"
        p.write_text("# Note B edited\n## New Section\n")
        _set_mtime(p, edit_day)
        scan_vault(tmp_vault, mem_db)

        summary = format_daily_summary(mem_db, edit_day, None)
        assert "file-b" in summary

    def test_moved_and_edited_file_still_appears(self, tmp_vault, mem_db):
        """Guard: moved *and* edited the same day → content changed → shows."""
        p = tmp_vault / "notes" / "file-a.md"
        _set_mtime(p, date(2026, 1, 1))
        scan_vault(tmp_vault, mem_db)

        move_day = date(2026, 6, 15)
        (tmp_vault / "notes" / "moved").mkdir()
        dst = tmp_vault / "notes" / "moved" / "file-a.md"
        os.rename(p, dst)
        dst.write_text("# Note A rewritten\n## Different\n")  # content changed too
        _set_mtime(dst, move_day)
        scan_vault(tmp_vault, mem_db)

        summary = format_daily_summary(mem_db, move_day, None)
        assert "file-a" in summary

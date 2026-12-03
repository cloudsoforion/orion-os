"""Spec for the OpenAI-compatible embedding backend, subset_index.py and ask.py (2026-10-07).

No network: `post_json` and the token command are stubbed.
"""
import sqlite3
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent))

import ask  # noqa: E402
import common  # noqa: E402
import embed_chunks  # noqa: E402
from subset_index import copy_subset  # noqa: E402


class TestOpenAIEmbed:
    def test_sends_input_and_reads_data_embedding(self, monkeypatch):
        sent = {}

        def fake_post(url, body, token, timeout):
            sent.update(url=url, body=body, token=token)
            return {"data": [{"embedding": [0.1, 0.2, 0.3]}]}

        monkeypatch.setattr(common, "EMBED_API", "openai")
        monkeypatch.setattr(common, "EMBED_URL", "https://gw/v1/embeddings")
        monkeypatch.setattr(common, "post_json", fake_post)
        monkeypatch.setenv("SECOND_BRAIN_EMBED_TOKEN", "tok")
        assert common.embed("hello") == [0.1, 0.2, 0.3]
        assert sent["url"] == "https://gw/v1/embeddings"
        assert sent["body"] == {"model": common.EMBED_MODEL, "input": "hello"}
        assert sent["token"] == "tok"


class TestBearerToken:
    def test_none_when_nothing_configured(self, monkeypatch):
        monkeypatch.delenv("X_TOKEN", raising=False)
        monkeypatch.delenv("X_TOKEN_CMD", raising=False)
        assert common.bearer_token("X") is None

    def test_command_output_is_cached(self, monkeypatch):
        monkeypatch.delenv("X_TOKEN", raising=False)
        monkeypatch.setenv("X_TOKEN_CMD", "echo abc")
        common._token_cache.clear()
        assert common.bearer_token("X") == "abc"
        common._token_cache["echo abc"] = ("cached", common._token_cache["echo abc"][1])
        assert common.bearer_token("X") == "cached"


    def test_failing_command_raises_and_is_not_rerun_per_call(self, monkeypatch, tmp_path):
        counter = tmp_path / "n"
        cmd = f"echo x >> {counter}; exit 3"
        monkeypatch.delenv("X_TOKEN", raising=False)
        monkeypatch.setenv("X_TOKEN_CMD", cmd)
        common._token_cache.clear()
        common._token_failures.clear()
        for _ in range(3):
            try:
                common.bearer_token("X")
            except RuntimeError as exc:
                assert "exited 3" in str(exc)
            else:
                raise AssertionError("expected RuntimeError")
        assert counter.read_text().count("x") == 1

    def test_empty_token_is_an_error_not_a_blank_header(self, monkeypatch):
        monkeypatch.delenv("X_TOKEN", raising=False)
        monkeypatch.setenv("X_TOKEN_CMD", "true")
        common._token_cache.clear()
        common._token_failures.clear()
        try:
            common.bearer_token("X")
        except RuntimeError as exc:
            assert "printed nothing" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")
        assert "true" not in common._token_cache


class TestDimensionFromModel:
    def test_matrix_takes_the_models_dimension(self, monkeypatch):
        monkeypatch.setattr(embed_chunks, "embed", lambda text: [1.0] * 1024)
        records = [("a.md", 0, "", "body", "text"), ("a.md", 1, "", "body", "text")]
        matrix, done, failed = embed_chunks.embed_records(records)
        assert matrix.shape == (2, 1024)
        assert len(done) == 2 and not failed

    def test_incremental_merge_rejects_a_dimension_change(self):
        old = np.zeros((1, 768), dtype="float32")
        new = np.zeros((1, 1024), dtype="float32")
        records = [("b.md", 0, "", "b", "b")]
        try:
            embed_chunks.merge_incremental(
                [("a.md", 0, "", "a", 0, "m", 1.0)], old, records, new,
                [(0, 2.0)], set(), {"b.md"})
        except ValueError as exc:
            assert "--full" in str(exc)
        else:
            raise AssertionError("expected ValueError")


class TestSubsetIndex:
    def test_copies_only_matching_prefixes_and_is_rerunnable(self, tmp_path):
        src = tmp_path / "src.db"
        conn = sqlite3.connect(src)
        conn.execute("CREATE TABLE files (path TEXT PRIMARY KEY, mtime REAL)")
        conn.executemany("INSERT INTO files VALUES (?, ?)",
                         [("02-Projects/P/a.md", 1), ("02-Projects/Q/b.md", 2), ("x.md", 3)])
        conn.commit()
        conn.close()
        out = tmp_path / "sub" / "vault-index.db"
        assert copy_subset(src, out, ["02-Projects/P/"]) == 1
        assert copy_subset(src, out, ["02-Projects/P/", "x"]) == 2
        paths = {r[0] for r in sqlite3.connect(out).execute("SELECT path FROM files")}
        assert paths == {"02-Projects/P/a.md", "x.md"}


class TestAskMessages:
    def test_context_is_numbered_with_paths_and_question_last(self):
        msgs = ask.build_messages("Q?", [
            {"path": "a.md", "heading": "H", "snippet": "alpha"},
            {"path": "b.md", "heading": "", "snippet": "beta"}])
        assert msgs[0]["role"] == "system"
        user = msgs[1]["content"]
        assert "[1] a.md — H\nalpha" in user
        assert "[2] b.md\nbeta" in user
        assert user.endswith("Question: Q?")

    def _src(self, tmp_path, paths):
        src = tmp_path / "src.db"
        conn = sqlite3.connect(src)
        conn.execute("CREATE TABLE files (path TEXT PRIMARY KEY, mtime REAL)")
        conn.executemany("INSERT INTO files VALUES (?, 1)", [(p,) for p in paths])
        conn.commit()
        conn.close()
        return src

    def test_prefix_is_literal_and_case_sensitive(self, tmp_path):
        src = self._src(tmp_path, ["02-Projects/My_Project/a.md", "02-Projects/MyXProject/b.md",
                                   "02-Projects/my_project/c.md", "100%/d.md", "100x/e.md"])
        out = tmp_path / "sub.db"
        assert copy_subset(src, out, ["02-Projects/My_Project/", "100%/"]) == 2
        paths = {r[0] for r in sqlite3.connect(out).execute("SELECT path FROM files")}
        assert paths == {"02-Projects/My_Project/a.md", "100%/d.md"}

    def test_out_that_is_the_source_is_refused_and_source_survives(self, tmp_path):
        src = self._src(tmp_path, ["a.md"])
        try:
            copy_subset(src, tmp_path / "." / "src.db", ["a"])
        except SystemExit as exc:
            assert "source index" in str(exc)
        else:
            raise AssertionError("expected SystemExit")
        assert sqlite3.connect(src).execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1

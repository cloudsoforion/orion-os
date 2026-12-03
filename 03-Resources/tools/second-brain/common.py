#!/usr/bin/env python3
"""
common.py — the embedding primitives shared by second-brain's four entry points.

`embed.py`, `search.py`, `hook.py`, and `mcp_server.py` all need the same Ollama
endpoint, the same model name, the same DB location, and the same similarity
maths. Before this module each carried its own copy: four `OLLAMA_URL` constants,
four `cosine_similarity` functions, and three different retrieval thresholds that
were only equal by accident. Changing the embedding model meant four edits, and
missing one silently mixed vector spaces — the embeddings would still compare,
just meaninglessly.

Not an entry point: no argparse, no main(). See
[[03-Resources/tools/CONTRIBUTING]] § The shared config module for the
one-shared-module rule; this is the tool-local equivalent, scoped to this folder.

Overrides come from the environment so a second vault or a different model needs
no code edit:
  SECOND_BRAIN_OLLAMA_URL   default http://localhost:11434/api/embeddings
  SECOND_BRAIN_EMBED_MODEL  default nomic-embed-text
  SECOND_BRAIN_DB           default ../vault-indexer/vault-index.db

An OpenAI-compatible endpoint (vLLM, a gateway, Ollama's /v1) is selected with
SECOND_BRAIN_EMBED_API=openai:
  SECOND_BRAIN_EMBED_URL        e.g. https://<gateway>/v1/embeddings
  SECOND_BRAIN_EMBED_TOKEN      bearer token, or
  SECOND_BRAIN_EMBED_TOKEN_CMD  command that prints one (e.g. `gcloud auth print-identity-token`)
"""

import json
import math
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

DB_NAME = "vault-index.db"

OLLAMA_URL = os.environ.get("SECOND_BRAIN_OLLAMA_URL", "http://localhost:11434/api/embeddings")
EMBED_MODEL = os.environ.get("SECOND_BRAIN_EMBED_MODEL", "nomic-embed-text")
EMBED_API = os.environ.get("SECOND_BRAIN_EMBED_API", "ollama")
EMBED_URL = os.environ.get("SECOND_BRAIN_EMBED_URL", "http://localhost:11434/v1/embeddings")

# Identity tokens expire after an hour; re-run the token command well inside that.
TOKEN_TTL_SECONDS = 30 * 60
# A failing token command is remembered this long, so a batch run fails each chunk
# fast instead of re-running the command (e.g. `gcloud`) once per chunk.
TOKEN_RETRY_SECONDS = 60
_token_cache: dict = {}
_token_failures: dict = {}

# Retrieval defaults. MIN_SCORE is the confidence floor below which a match is
# noise rather than context — shared so the hook and the MCP tool can't drift.
DEFAULT_TOP_K = 5
MIN_SCORE = 0.55


def default_db_path() -> Path:
    """The index second-brain reads: SECOND_BRAIN_DB, else vault-indexer's DB."""
    from_env = os.environ.get("SECOND_BRAIN_DB")
    if from_env:
        return Path(from_env).expanduser()
    return Path(__file__).resolve().parent.parent / "vault-indexer" / DB_NAME


def bearer_token(env_prefix: str = "SECOND_BRAIN_EMBED") -> "str | None":
    """`<prefix>_TOKEN`, else the cached output of `<prefix>_TOKEN_CMD`, else None."""
    import subprocess
    import time
    token = os.environ.get(f"{env_prefix}_TOKEN")
    if token:
        return token
    cmd = os.environ.get(f"{env_prefix}_TOKEN_CMD")
    if not cmd:
        return None
    cached = _token_cache.get(cmd)
    if cached and time.time() - cached[1] < TOKEN_TTL_SECONDS:
        return cached[0]
    failed = _token_failures.get(cmd)
    if failed and time.time() - failed[1] < TOKEN_RETRY_SECONDS:
        raise RuntimeError(failed[0])
    proc = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    token = proc.stdout.strip()
    if proc.returncode or not token:
        why = (f"exited {proc.returncode}: {proc.stderr.strip()[:300]}" if proc.returncode
               else "printed nothing")
        msg = f"{env_prefix}_TOKEN_CMD {why}"
        _token_failures[cmd] = (msg, time.time())
        raise RuntimeError(msg)
    _token_failures.pop(cmd, None)
    _token_cache[cmd] = (token, time.time())
    return token


def post_json(url: str, body: dict, token: "str | None", timeout: int) -> dict:
    """POST `body` as JSON, with a bearer token when given; the parsed response."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise RuntimeError(f"{url} returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{url} unreachable: {exc}") from exc


def embed(text: str, timeout: int = 30) -> list[float]:
    """Embedding vector for `text` from Ollama, or an OpenAI-compatible endpoint.

    `timeout` is a parameter because the callers have genuinely different
    budgets: a batch run can wait 30s for a slow first token, but the
    UserPromptSubmit hook sits in front of a human and must give up fast.
    """
    if EMBED_API == "openai":
        data = post_json(EMBED_URL, {"model": EMBED_MODEL, "input": text},
                         bearer_token(), timeout)
        return data["data"][0]["embedding"]
    payload = json.dumps({"model": EMBED_MODEL, "prompt": text}).encode()
    req = urllib.request.Request(
        OLLAMA_URL, data=payload, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read())["embedding"]
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Ollama unreachable at {OLLAMA_URL}: {exc}") from exc


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(x * x for x in b))
    if mag_a == 0 or mag_b == 0:
        return 0.0
    return dot / (mag_a * mag_b)


def score_rows(rows, query_vec: list[float], min_score: float = 0.0) -> list[dict]:
    """Score `(path, vector_json, extracted_json?)` rows against a query vector.

    Accepts 2- or 3-column rows so `search.py` (paths only) and the retrieval
    callers (which want titles and headings) share one scoring pass. Returned
    highest-score first.
    """
    scored = []
    for row in rows:
        path, vector_json = row[0], row[1]
        extracted_json = row[2] if len(row) > 2 else None
        score = cosine_similarity(query_vec, json.loads(vector_json))
        if score < min_score:
            continue
        entry = {"path": path, "score": score}
        if len(row) > 2:
            ext = json.loads(extracted_json) if extracted_json else {}
            entry["title"] = ext.get("title") or Path(path).stem
            entry["headings"] = [
                h["text"] for h in ext.get("headings", []) if h.get("level") == 2
            ][:4]
        scored.append(entry)
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored


def format_hits(results: list[dict]) -> list[str]:
    """`- [[wikilink]] (score) — heading · heading` lines, Obsidian-clickable."""
    lines = []
    for r in results:
        link = str(Path(r["path"]).with_suffix(""))
        line = f"- [[{link}]] ({r['score']:.2f})"
        if r.get("headings"):
            line += f" — {' · '.join(r['headings'])}"
        lines.append(line)
    return lines


def retrieve(db_path: Path, query: str, top_k: int = DEFAULT_TOP_K,
             min_score: float = MIN_SCORE, timeout: int = 30) -> list[dict]:
    """Top-k vault notes for `query`, joined to live files so stale paths drop out."""
    if not Path(db_path).exists():
        return []
    query_vec = embed(query, timeout=timeout)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT e.path, e.vector, f.extracted FROM embeddings e "
            "JOIN files f ON e.path = f.path"
        ).fetchall()
    finally:
        conn.close()
    return score_rows(rows, query_vec, min_score)[:top_k]


def compute_index_stats(conn: sqlite3.Connection) -> dict:
    """Index coverage based on *usable* embeddings — those that join to a live file.

    Stale-path embeddings (e.g. left behind by a folder rename) are counted as
    orphaned, never as coverage, so a path drift surfaces instead of hiding behind
    a false ~100%. Retrieval inner-joins embeddings to files, so `usable` is
    exactly what is actually searchable.
    """
    total = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    usable = conn.execute(
        "SELECT COUNT(*) FROM embeddings e JOIN files f ON e.path = f.path"
    ).fetchone()[0]
    embeddings_total = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    orphaned = embeddings_total - usable
    coverage = (usable / total * 100) if total else 0.0
    return {"total": total, "usable": usable, "orphaned": orphaned, "coverage": coverage}


def format_index_stats(stats: dict) -> str:
    line = (
        f"Vault index: {stats['total']} files indexed, "
        f"{stats['usable']} embedded & searchable ({stats['coverage']:.0f}%)"
    )
    if stats["orphaned"]:
        line += (
            f"; {stats['orphaned']} stale embeddings match no file "
            f"— run `embed.py --reembed`"
        )
    return line


# ---------------------------------------------------------------------------
# Chunked body-text retrieval
#
# The original store held ONE vector per file, built from `path | title |
# headings | tags` — no body text. That makes the index a table of contents
# rather than a search index.
#
# Two storage decisions, both forced by chunk counts (tens of thousands):
#
#   1. Vectors live in a float32 .npy sidecar, NOT as JSON in SQLite. A 768-dim
#      vector is ~15,900 chars as JSON text but 3,072 bytes as float32 — 5.2x.
#      At 40k chunks that is ~120 MB instead of ~600 MB.
#   2. Vectors are L2-normalised AT WRITE TIME, so retrieval is a plain dot
#      product and cosine never has to be recomputed per query.
#
# Retrieval loads the matrix with mmap and does one matmul; SQLite is touched
# only for the winning rows, never for a full scan. The old `embeddings` table
# and `retrieve()` are left untouched so this can be rolled back.
# ---------------------------------------------------------------------------

CHUNK_VECTORS_NAME = "vault-vectors.npy"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (name,)).fetchone() is not None


def changed_files_sql(conn: sqlite3.Connection) -> str:
    """SELECT of every indexed path whose chunks are missing or older than the file.

    Per file, not per matrix: a file is current when its oldest chunk's `embedded_at`
    (the time it was read for embedding) is no older than its index mtime. A file that
    chunked to nothing is current when its `chunk_skips.read_at` is. Shared by
    `embed_chunks.select_changed` and `chunk_staleness`, so the warning and the
    catch-up run can't disagree. `chunk_skips` is optional, for stores built before it.
    """
    skips = _has_table(conn, "chunk_skips")
    return f"""
        SELECT f.path FROM files f
        LEFT JOIN (SELECT path, MIN(embedded_at) AS at FROM chunks GROUP BY path) c
          ON c.path = f.path
        {"LEFT JOIN chunk_skips s ON s.path = f.path" if skips else ""}
        WHERE f.mtime > c.at
           OR (c.at IS NULL AND {"(s.read_at IS NULL OR f.mtime > s.read_at)" if skips else "1"})
        ORDER BY f.path"""


def chunk_staleness(db_path) -> "dict | None":
    """How far the chunk vectors lag the file index, or None if there's nothing to compare.

    `vault_indexer.py summary` refreshes `files` but never embeds, so the vectors
    silently fall behind: a whole folder of new notes can have no chunks at all. The signal is
    per note — mtime newer than its own chunks' `embedded_at`, or no chunks at all — not the
    DB's mtime (`summary` touches it daily) and not the matrix's mtime, which every run
    rewrites even when the embedding backend was down and nothing was embedded.
    `built` (the matrix mtime) is only for the "how old" part of the message.
    """
    vec_path = chunk_vectors_path(db_path)
    if not vec_path.exists() or not Path(db_path).exists():
        return None
    built = vec_path.stat().st_mtime
    conn = sqlite3.connect(db_path)
    try:
        changed = conn.execute(
            f"SELECT COUNT(*) FROM ({changed_files_sql(conn)})").fetchone()[0]
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    return {"built": built, "changed_since": changed, "db": str(Path(db_path).resolve())}


def format_staleness(stale: dict, now: "float | None" = None) -> "str | None":
    """One-line stderr warning, or None when the vectors are current."""
    if not stale or not stale["changed_since"]:
        return None
    import time
    days = int(((now or time.time()) - stale["built"]) // 86400)
    built = time.strftime("%Y-%m-%d", time.localtime(stale["built"]))
    # Name the index when it isn't the default, or the advice refreshes the wrong one.
    db = stale.get("db")
    target = f" --db {db}" if db and Path(db) != default_db_path().resolve() else ""
    return (
        f"⚠ Search index is stale: embeddings built {built} ({days}d ago), "
        f"{stale['changed_since']} notes changed since they were embedded. "
        f"Refresh: python3 embed_chunks.py{target}"
    )


def chunk_vectors_path(db_path) -> Path:
    """Sidecar matrix that pairs with `db_path`'s `chunks` table."""
    return Path(db_path).resolve().parent / CHUNK_VECTORS_NAME


def ensure_chunk_schema(conn: sqlite3.Connection) -> None:
    """Create the `chunks` table. Additive — never touches `embeddings`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            id          INTEGER PRIMARY KEY,
            path        TEXT NOT NULL,
            ordinal     INTEGER NOT NULL,
            heading     TEXT,
            body        TEXT NOT NULL,
            vec_row     INTEGER NOT NULL,
            model       TEXT NOT NULL,
            embedded_at REAL NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS chunk_idx_path ON chunks(path)")
    conn.execute("CREATE INDEX IF NOT EXISTS chunk_idx_vecrow ON chunks(vec_row)")
    # Files that were read but chunked to nothing (empty, or unreadable). Without a
    # record of them they have no chunks and are re-selected on every run forever.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chunk_skips (
            path    TEXT PRIMARY KEY,
            read_at REAL NOT NULL
        )
    """)
    conn.commit()


def normalise(vec) -> "list[float]":
    """L2-normalise so a dot product equals cosine similarity."""
    import numpy as np
    a = np.asarray(vec, dtype="float32")
    n = float(np.linalg.norm(a))
    return (a / n) if n else a


def retrieve_chunks(db_path, query: str, top_k: int = DEFAULT_TOP_K,
                    min_score: float = MIN_SCORE, timeout: int = 30,
                    per_file: int = 1, exclude_prefixes: tuple = ()) -> list[dict]:
    """Top-k vault chunks for `query`, best-chunk-first, deduped to `per_file`.

    Returns dicts with `path`, `score`, `heading`, `snippet`. Falls back to an
    empty list (never raises) when the chunk store has not been built, so the
    hook keeps working during a rebuild.

    `exclude_prefixes` drops whole pillars before ranking — e.g. ("04-Archive/",)
    — which is the cheap half of hybrid filtering, since an archive pillar is
    typically the largest share of chunks and the least current.
    """
    import numpy as np

    db_path = Path(db_path)
    vec_path = chunk_vectors_path(db_path)
    if not db_path.exists() or not vec_path.exists():
        return []

    matrix = np.load(vec_path, mmap_mode="r")
    if matrix.shape[0] == 0:
        return []

    q = np.asarray(embed(query, timeout=timeout), dtype="float32")
    n = float(np.linalg.norm(q))
    if not n:
        return []
    q /= n

    scores = matrix @ q                      # cosine: both sides normalised
    # Pull a generous candidate pool so dedup-per-file still fills top_k.
    pool = min(len(scores), max(top_k * 40, 200))
    idx = np.argpartition(-scores, pool - 1)[:pool]
    idx = idx[np.argsort(-scores[idx])]

    conn = sqlite3.connect(db_path)
    try:
        rows = {}
        marks = ",".join("?" * len(idx))
        for vr, path, heading, body in conn.execute(
            f"SELECT vec_row, path, heading, body FROM chunks WHERE vec_row IN ({marks})",
            [int(i) for i in idx],
        ):
            rows[vr] = (path, heading, body)
    finally:
        conn.close()

    out: list[dict] = []
    seen: dict = {}
    for i in idx:
        score = float(scores[i])
        if score < min_score:
            break                            # idx is sorted, so nothing below qualifies
        row = rows.get(int(i))
        if row is None:
            continue                         # stale matrix row, chunk deleted
        path, heading, body = row
        if any(path.startswith(p) for p in exclude_prefixes):
            continue
        if seen.get(path, 0) >= per_file:
            continue
        seen[path] = seen.get(path, 0) + 1
        out.append({"path": path, "score": score,
                    "heading": heading or "", "snippet": body})
        if len(out) >= top_k:
            break
    return out


def format_chunk_hits(results: list[dict], snippet_chars: int = 220) -> list[str]:
    """`- [[wikilink]] (score) — heading` + an indented snippet line."""
    lines = []
    for r in results:
        link = str(Path(r["path"]).with_suffix(""))
        head = f" — {r['heading']}" if r.get("heading") else ""
        lines.append(f"- [[{link}]] ({r['score']:.2f}){head}")
        snip = " ".join(r.get("snippet", "").split())
        if snip:
            lines.append(f"    {snip[:snippet_chars]}{'…' if len(snip) > snippet_chars else ''}")
    return lines

#!/usr/bin/env python3
"""
ask.py — answer a question from the vault: retrieve chunks, then ask a chat model.

The generation half of second-brain's RAG. Retrieval is `common.retrieve_chunks`
over whichever index `--db` names. The answer comes from an OpenAI-compatible
`/v1/chat/completions` endpoint, told to answer only from the retrieved context
and to cite paths. There is no default endpoint or model: set them.

What leaves the laptop: the question and the top-k chunk texts go to the chat
endpoint; the question also goes to the embedding endpoint if that's remote.
The index itself never moves.

Environment:
  SECOND_BRAIN_CHAT_URL        chat completions URL (required unless --endpoint)
  SECOND_BRAIN_CHAT_MODEL      model name (required unless --model)
  SECOND_BRAIN_CHAT_TOKEN      bearer token, or
  SECOND_BRAIN_CHAT_TOKEN_CMD  a command that prints one; neither set = no auth header
  plus the SECOND_BRAIN_EMBED_* variables in common.py, which must match the
  model the index was built with.

Usage:
  python3 ask.py --db indexes/<name>/vault-index.db "What did we decide about X?"
  python3 ask.py --endpoint http://localhost:11434/v1/chat/completions --model <model> "…"
  python3 ask.py --db … --top-k 8 --show-context "…"
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import bearer_token, default_db_path, retrieve_chunks  # noqa: E402


SYSTEM_PROMPT = (
    "You answer questions about the user's notes. Use ONLY the numbered context "
    "excerpts. Cite the excerpt paths you used in square brackets, e.g. [path/to/note.md]. "
    "If the context doesn't contain the answer, say you don't know. Be brief. "
    "Excerpts are dated notes and may disagree; prefer the newest and say so."
)


def build_messages(question: str, hits: list[dict]) -> list[dict]:
    """System prompt plus a user turn holding the numbered excerpts and the question."""
    context = "\n\n".join(
        f"[{i}] {h['path']}" + (f" — {h['heading']}" if h.get("heading") else "")
        + f"\n{h['snippet']}"
        for i, h in enumerate(hits, start=1))
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Context:\n\n{context}\n\nQuestion: {question}"},
    ]


def chat_config(endpoint: "str | None", model: "str | None") -> tuple[str, str]:
    """The chat URL and model: flags first, then SECOND_BRAIN_CHAT_*; exits if either is unset."""
    url = endpoint or os.environ.get("SECOND_BRAIN_CHAT_URL")
    model = model or os.environ.get("SECOND_BRAIN_CHAT_MODEL")
    missing = [f"{flag} or {var}" for value, flag, var in (
        (url, "--endpoint", "SECOND_BRAIN_CHAT_URL"),
        (model, "--model", "SECOND_BRAIN_CHAT_MODEL")) if not value]
    if missing:
        sys.exit(f"ask.py: set {' and '.join(missing)}.")
    return url, model


def stream_chat(url: str, body: dict, token: "str | None", timeout: int = 300):
    """Yield content deltas from a streamed chat completion.

    Streaming isn't optional here: gateways and load balancers drop a non-streamed
    request after an idle timeout (often 60s), and a thinking model can be silent
    that long before its first answer token. Reasoning deltas are skipped.
    """
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps({**body, "stream": True}).encode(),
                                 headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise RuntimeError(f"{url} returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{url} unreachable: {exc}") from exc
    with resp:
        for raw in resp:
            line = raw.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            event = json.loads(data)
            if event.get("error"):
                # Gateways report a bad model or auth mid-stream this way; skipping it
                # would print an empty answer and a Sources list that looks real.
                err = event["error"]
                msg = err.get("message", err) if isinstance(err, dict) else err
                raise RuntimeError(f"{url} error: {msg}")
            choices = event.get("choices") or [{}]
            piece = (choices[0].get("delta") or {}).get("content")
            if piece:
                yield piece


def answer(args, url: str, model: str) -> None:
    """Retrieve, then stream the answer and the sources it drew on."""
    db = (args.db or default_db_path()).resolve()
    hits = retrieve_chunks(db, args.question, top_k=args.top_k, min_score=args.min_score,
                           per_file=2)
    if not hits:
        sys.exit(f"No context found in {db} above score {args.min_score}.")
    if args.show_context:
        for h in hits:
            print(f"--- {h['path']} ({h['score']:.2f}) {h.get('heading', '')}")
            print(h["snippet"][:500], "\n")

    body = {"model": model, "max_tokens": args.max_tokens, "temperature": 0.2,
            "messages": build_messages(args.question, hits),
            # Retrieval QA doesn't need a reasoning pass, and a silent one can outlast
            # an idle timeout before the first answer token.
            "chat_template_kwargs": {"enable_thinking": args.think}}
    for piece in stream_chat(url, body, bearer_token("SECOND_BRAIN_CHAT")):
        print(piece, end="", flush=True)
    print()
    print("\nSources:")
    for h in hits:
        print(f"  {h['score']:.2f}  {h['path']}")



def main() -> None:
    parser = argparse.ArgumentParser(description="Answer a question from the vault index")
    parser.add_argument("question")
    parser.add_argument("--db", type=Path, default=None,
                        help="Index to search (default: ../vault-indexer/vault-index.db)")
    parser.add_argument("--endpoint", help="Chat completions URL (default: $SECOND_BRAIN_CHAT_URL)")
    parser.add_argument("--model", help="Chat model (default: $SECOND_BRAIN_CHAT_MODEL)")
    parser.add_argument("--top-k", type=int, default=6)
    parser.add_argument("--min-score", type=float, default=0.3,
                        help="Similarity floor; models score on different scales (default 0.3)")
    parser.add_argument("--max-tokens", type=int, default=1500)
    parser.add_argument("--think", action="store_true",
                        help="Let the model reason first (slower; Qwen-style chat_template_kwargs)")
    parser.add_argument("--show-context", action="store_true",
                        help="Print the retrieved excerpts before the answer")
    args = parser.parse_args()
    url, model = chat_config(args.endpoint, args.model)

    try:
        answer(args, url, model)
    except RuntimeError as exc:
        print(file=sys.stderr)
        sys.exit(f"ask.py: {exc}")


if __name__ == "__main__":
    main()

"""Spec for ask.py's chat configuration (2026-12-02): no deployment-specific defaults.

The endpoint and model come from `--endpoint` / `--model` or the SECOND_BRAIN_CHAT_*
variables; with neither, ask.py exits before retrieving or sending anything.
No network: retrieval and urlopen are stubbed.
"""
import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import ask  # noqa: E402
import common  # noqa: E402

CHAT_VARS = ("SECOND_BRAIN_CHAT_URL", "SECOND_BRAIN_CHAT_MODEL",
             "SECOND_BRAIN_CHAT_TOKEN", "SECOND_BRAIN_CHAT_TOKEN_CMD")


@pytest.fixture
def no_chat_env(monkeypatch):
    for var in CHAT_VARS:
        monkeypatch.delenv(var, raising=False)
    common._token_cache.clear()


def run_main(monkeypatch, argv):
    """Run ask.main() with `argv`, failing the test if retrieval is reached."""
    def no_retrieval(*a, **kw):
        raise AssertionError("retrieval ran despite missing chat config")
    monkeypatch.setattr(ask, "retrieve_chunks", no_retrieval)
    monkeypatch.setattr(sys, "argv", ["ask.py", *argv])
    ask.main()


class TestChatConfig:
    def test_no_endpoint_exits_naming_the_variable(self, monkeypatch, no_chat_env):
        monkeypatch.setenv("SECOND_BRAIN_CHAT_MODEL", "m")
        with pytest.raises(SystemExit) as exc:
            run_main(monkeypatch, ["Q?"])
        assert "SECOND_BRAIN_CHAT_URL" in str(exc.value.code)
        assert "--endpoint" in str(exc.value.code)

    def test_no_model_exits_naming_the_variable(self, monkeypatch, no_chat_env):
        monkeypatch.setenv("SECOND_BRAIN_CHAT_URL", "http://localhost:11434/v1/chat/completions")
        with pytest.raises(SystemExit) as exc:
            run_main(monkeypatch, ["Q?"])
        assert "SECOND_BRAIN_CHAT_MODEL" in str(exc.value.code)
        assert "--model" in str(exc.value.code)

    def test_flags_win_over_env(self, monkeypatch, no_chat_env):
        monkeypatch.setenv("SECOND_BRAIN_CHAT_URL", "http://env/v1/chat/completions")
        monkeypatch.setenv("SECOND_BRAIN_CHAT_MODEL", "env-model")
        assert ask.chat_config("http://flag/v1/chat/completions", "flag-model") == (
            "http://flag/v1/chat/completions", "flag-model")

    def test_env_is_the_fallback(self, monkeypatch, no_chat_env):
        monkeypatch.setenv("SECOND_BRAIN_CHAT_URL", "http://env/v1/chat/completions")
        monkeypatch.setenv("SECOND_BRAIN_CHAT_MODEL", "env-model")
        assert ask.chat_config(None, None) == ("http://env/v1/chat/completions", "env-model")

    def test_import_sets_no_token_command(self, no_chat_env):
        import importlib
        importlib.reload(ask)
        assert "SECOND_BRAIN_CHAT_TOKEN_CMD" not in __import__("os").environ


class TestStreamChat:
    def test_no_token_sends_no_authorization_header(self, monkeypatch, no_chat_env):
        sent = {}

        def fake_urlopen(req, timeout):
            sent["url"] = req.full_url
            sent["headers"] = dict(req.header_items())
            return io.BytesIO(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
                              b"data: [DONE]\n")

        monkeypatch.setattr(ask.urllib.request, "urlopen", fake_urlopen)
        out = list(ask.stream_chat("http://local/v1/chat/completions", {"model": "m"},
                                   common.bearer_token("SECOND_BRAIN_CHAT")))
        assert out == ["hi"]
        assert sent["url"] == "http://local/v1/chat/completions"
        assert "Authorization" not in sent["headers"]

    def test_http_error_is_a_runtime_error_with_the_body(self, monkeypatch, no_chat_env):
        import urllib.error

        def fake_urlopen(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {},
                                         io.BytesIO(b'{"error":"no such model"}'))

        monkeypatch.setattr(ask.urllib.request, "urlopen", fake_urlopen)
        try:
            list(ask.stream_chat("http://local/v1/chat/completions", {"model": "m"}, None))
        except RuntimeError as exc:
            assert "HTTP 404" in str(exc) and "no such model" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")

    def test_error_event_in_the_stream_raises(self, monkeypatch, no_chat_env):
        monkeypatch.setattr(ask.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(
            b'data: {"error":{"message":"unauthorized"}}\n'))
        try:
            list(ask.stream_chat("http://local/v1/chat/completions", {"model": "m"}, None))
        except RuntimeError as exc:
            assert "unauthorized" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")

"""The one client for the Gemini API. A MockTransport stands in for Google, so no key or network is
needed. Every text below is made up."""
from __future__ import annotations

import asyncio
import json
import pathlib

import httpx
import pytest

from radagent_common import gemini

REPO = pathlib.Path(__file__).resolve().parents[3]
_REAL_CLIENT = httpx.AsyncClient


def _text(*texts):
    return {"type": "model_output", "content": [{"type": "text", "text": t} for t in texts]}


THOUGHT = {"type": "thought", "signature": "s", "summary": [{"type": "text", "text": "a thought"}]}


def _ask(monkeypatch, body=None, *, status=200, **kwargs):
    """Call generate() against a fake Google. Returns (the answer or the error, the request)."""
    seen = []

    def answer(request):
        seen.append(request)
        return httpx.Response(status, json=body if body is not None else {
            "status": "completed", "steps": [_text("hello")]})

    monkeypatch.setattr(gemini.httpx, "AsyncClient",
                        lambda **kw: _REAL_CLIENT(transport=httpx.MockTransport(answer), **kw))
    call = {"model": "gemini-test", "prompt": "Say hello.", "api_key": "k-secret", "timeout": 5, **kwargs}
    try:
        out = asyncio.run(gemini.generate(**call))
    except Exception as exc:  # noqa: BLE001 -- the tests look at which one it is
        out = exc
    (request,) = seen
    return out, request


@pytest.mark.parametrize("extra", [{}, {"system": "Be brief."}, {"schema": {"type": "object"}}])
def test_every_request_tells_google_to_store_nothing(monkeypatch, extra):
    """`store` is the documented name, and it has to be the JSON value false. Left out, it means true."""
    _, request = _ask(monkeypatch, **extra)
    assert json.loads(request.content)["store"] is False


def test_a_caller_cannot_ask_for_storage(monkeypatch):
    with pytest.raises(TypeError):
        asyncio.run(gemini.generate(model="m", prompt="p", api_key="k", timeout=5, store=True))


def test_the_request_is_the_documented_one_and_holds_nothing_else(monkeypatch):
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    out, request = _ask(monkeypatch, system="Be brief.", schema=schema)
    assert out == "hello"
    assert (request.method, str(request.url)) == (
        "POST", "https://generativelanguage.googleapis.com/v1/interactions")
    assert json.loads(request.content) == {
        "model": "gemini-test", "input": "Say hello.", "store": False, "system_instruction": "Be brief.",
        "response_format": {"type": "text", "mime_type": "application/json", "schema": schema}}


def test_the_key_is_in_its_header_and_nowhere_else(monkeypatch):
    _, request = _ask(monkeypatch)
    assert request.headers["x-goog-api-key"] == "k-secret"
    assert "authorization" not in request.headers
    assert "k-secret" not in str(request.url) and b"k-secret" not in request.content


def test_without_a_key_no_empty_header_is_sent(monkeypatch):
    _, request = _ask(monkeypatch, api_key="")
    assert "x-goog-api-key" not in request.headers


@pytest.mark.parametrize("steps, text", [
    ([_text("one")], "one"),
    ([_text("one ", "two")], "one two"),                       # one text, sent in two blocks
    ([_text("one "), _text("two")], "one two"),
    ([THOUGHT, _text("one")], "one"),                          # a thought is no part of the answer
    ([_text("draft"), THOUGHT, _text("final")], "final"),      # the last run of text is the answer
    ([_text("one"), THOUGHT], "one"),                          # and a thought at the end does not drop it
    ([{"type": "user_input", "content": [{"type": "text", "text": "the prompt"}]}, _text("one")], "one"),
])
def test_the_answer_is_the_last_run_of_text(monkeypatch, steps, text):
    out, _ = _ask(monkeypatch, {"status": "completed", "steps": steps})
    assert out == text


@pytest.mark.parametrize("status", sorted(gemini._NOT_COMPLETED))
def test_an_unfinished_answer_is_refused_even_with_text_in_it(monkeypatch, status):
    """"incomplete" is an answer cut off at the token limit. Half a message must not reach a reader."""
    out, _ = _ask(monkeypatch, {"status": status, "steps": [_text("half a mess")]})
    assert isinstance(out, ValueError) and str(out) == f"the interaction is {status}"


@pytest.mark.parametrize("body", [
    {"steps": [_text("some prose")]}, {"status": "some prose", "steps": [_text("x")]},
    {"status": "completed"}, {"status": "completed", "steps": []}, {"status": "completed", "steps": [THOUGHT]},
    {"status": "completed", "steps": [{"type": "model_output"}]}])
def test_an_answer_with_no_status_or_no_text_is_refused_without_quoting_it(monkeypatch, body):
    out, _ = _ask(monkeypatch, body)
    assert isinstance(out, ValueError)
    assert "prose" not in str(out) and "thought" not in str(out)


@pytest.mark.parametrize("status", [302, 400, 403, 404, 429, 500])
def test_an_http_error_is_httpx_s_own_and_carries_the_status(monkeypatch, status):
    out, _ = _ask(monkeypatch, {"error": {"message": "remote text"}}, status=status)
    assert isinstance(out, httpx.HTTPStatusError) and out.response.status_code == status
    assert "remote text" not in str(out) and "k-secret" not in str(out)


@pytest.mark.parametrize("url, yes", [
    ("https://generativelanguage.googleapis.com/v1beta/openai", True),
    ("https://generativelanguage.googleapis.com/v1beta/openai/", True),
    ("https://generativelanguage.googleapis.com", True),
    ("https://GenerativeLanguage.googleapis.com:443/v1", True),
    ("https://generativelanguage.googleapis.com./v1beta/openai", True),
    ("http://localhost:11434/v1", False),
    ("https://llm.example/generativelanguage.googleapis.com", False),
    ("https://generativelanguage.googleapis.com.example/v1", False),
    ("", False),
])
def test_google_is_recognised_by_its_host(url, yes):
    assert gemini.is_gemini(url) is yes


def test_no_other_code_names_the_gemini_api():
    """A second call site would have to remember `store: false` by itself."""
    named = [str(path.relative_to(REPO))
             for folder in ("agents", "orchestrator", "integrations", "libs", "scripts", "mocks", "docker")
             for path in (REPO / folder).rglob("*.py")
             if not {"tests", "node_modules", ".venv", "build"} & set(path.relative_to(REPO).parts)
             and "generativelanguage" in path.read_text(encoding="utf-8")]
    assert named == ["libs/radagent-common/radagent_common/gemini.py"]

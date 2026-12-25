"""The shared decision-model client (#142). A MockTransport stands in for the vendor endpoint, so
no account or network is needed. Every text below is made up."""
from __future__ import annotations

import ast
import asyncio
import gzip
import json
import logging
import pathlib
import time

import httpx
import pytest

from radagent_common import decision_client as dc

OPTIONS = {
    "asserted": "the text states the finding is present",
    "negated": "the text states the finding is absent",
    "query": "the text asks whether the finding is present",
}
STATE = "SYNTHETIC REPORT: large left pneumothorax with mediastinal shift."
QUESTION = "Does this text assert a pneumothorax?"
URL = "https://decide.example/v1/systemone"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    dc._warned.clear()
    for name in ("URL", "MODEL", "API_KEY", "AUTH_SCHEME", "TIMEOUT_SECONDS", "ALLOW_INSECURE"):
        monkeypatch.delenv(f"TEST_DECISION_{name}", raising=False)


def _configure(monkeypatch, url=URL, model="decision-model", **extra):
    monkeypatch.setenv("TEST_DECISION_URL", url)
    monkeypatch.setenv("TEST_DECISION_MODEL", model)
    for name, value in extra.items():
        monkeypatch.setenv(f"TEST_DECISION_{name.upper()}", value)


def _answer(probs: dict) -> dict:
    return {"answers": {"decision": {"choice": max(probs, key=probs.get), "probabilities": probs}},
            "model": "decision-model", "usage": {"input_tokens": 42}}


def _transport(body=None, *, status=200, calls=None, exc=None, raw=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        if exc is not None:
            raise exc
        if raw is not None:
            return httpx.Response(status, content=raw)
        return httpx.Response(status, json=body)
    return httpx.MockTransport(handler)


async def _choose(transport, **kwargs):
    args = {"state": STATE, "question": QUESTION, "options": OPTIONS}
    args.update(kwargs)
    return await dc.choose("TEST", transport=transport, **args)


# --- off unless configured ------------------------------------------------------------------------

async def test_unset_is_off_and_sends_nothing():
    calls = []
    assert await _choose(_transport(_answer({"asserted": 1.0}), calls=calls)) is None
    assert calls == []


@pytest.mark.parametrize("which", ["URL", "MODEL"])
async def test_half_configured_is_off_and_warns_once(monkeypatch, caplog, which):
    monkeypatch.setenv(f"TEST_DECISION_{which}", URL if which == "URL" else "m")
    calls = []
    with caplog.at_level(logging.WARNING, logger="radagent_common.decision_client"):
        for _ in range(3):
            assert await _choose(_transport(_answer({"asserted": 1.0}), calls=calls)) is None
    assert calls == []
    assert sum("must both be set" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("prefix", ["", "test", "1EHR", "EHR-X", None])
async def test_an_invalid_prefix_is_off(prefix):
    assert await dc.choose(prefix, state=STATE, question=QUESTION, options=OPTIONS,
                           transport=_transport(_answer({"asserted": 1.0}))) is None


# --- the transport guard --------------------------------------------------------------------------

async def test_plaintext_to_a_remote_host_is_refused(monkeypatch):
    _configure(monkeypatch, url="http://decide.example/v1/systemone")
    calls = []
    assert await _choose(_transport(_answer({"asserted": 1.0}), calls=calls)) is None
    assert calls == []


async def test_plaintext_is_allowed_on_loopback_and_with_the_explicit_opt_in(monkeypatch):
    _configure(monkeypatch, url="http://127.0.0.1:8000/v1/systemone")
    assert await _choose(_transport(_answer({"asserted": 1.0}))) == {
        "asserted": 1.0, "negated": 0.0, "query": 0.0}
    _configure(monkeypatch, url="http://decide.internal/v1/systemone", allow_insecure="1")
    assert await _choose(_transport(_answer({"negated": 1.0}))) is not None


async def test_a_non_http_url_is_off(monkeypatch):
    _configure(monkeypatch, url="file:///etc/passwd")
    calls = []
    assert await _choose(_transport(_answer({"asserted": 1.0}), calls=calls)) is None
    assert calls == []


# --- the request ----------------------------------------------------------------------------------

async def test_the_request_is_the_shared_systemone_shape(monkeypatch):
    _configure(monkeypatch)
    calls = []
    await _choose(_transport(_answer({"asserted": 0.9, "negated": 0.1}), calls=calls))
    assert len(calls) == 1
    req = calls[0]
    assert str(req.url) == URL and req.method == "POST"
    assert json.loads(req.content) == {
        "model": "decision-model",
        "state": STATE,
        "questions": {"decision": {"type": "choice", "instructions": QUESTION,
                                   "criteria": OPTIONS}},
    }


@pytest.mark.parametrize("scheme, header, value", [
    (None, "authorization", "Bearer k-123"),
    ("bearer", "authorization", "Bearer k-123"),
    ("baseten", "authorization", "Api-Key k-123"),
    ("azure", "api-key", "k-123"),
])
async def test_the_key_is_sent_the_way_each_vendor_expects(monkeypatch, scheme, header, value):
    extra = {"api_key": "k-123"}
    if scheme:
        extra["auth_scheme"] = scheme
    _configure(monkeypatch, **extra)
    calls = []
    await _choose(_transport(_answer({"asserted": 1.0}), calls=calls))
    assert calls[0].headers[header] == value


async def test_an_unknown_auth_scheme_is_off(monkeypatch):
    _configure(monkeypatch, api_key="k", auth_scheme="basic")
    calls = []
    assert await _choose(_transport(_answer({"asserted": 1.0}), calls=calls)) is None
    assert calls == []


async def test_no_key_sends_no_auth_header(monkeypatch):
    _configure(monkeypatch)
    calls = []
    await _choose(_transport(_answer({"asserted": 1.0}), calls=calls))
    assert "authorization" not in calls[0].headers and "api-key" not in calls[0].headers


@pytest.mark.parametrize("kwargs", [
    {"options": {}},
    {"options": {f"o{i}": "x" for i in range(dc.MAX_OPTIONS + 1)}},
    {"options": {"": "blank id"}},
    {"options": {"a": ""}},
    {"options": ["asserted", "negated"]},
    {"state": "   "},
    {"question": ""},
], ids=["no-options", "too-many", "blank-id", "blank-purpose", "not-a-table", "blank-state",
        "blank-question"])
async def test_a_malformed_request_is_refused_before_sending(monkeypatch, kwargs):
    _configure(monkeypatch)
    calls = []
    assert await _choose(_transport(_answer({"asserted": 1.0}), calls=calls), **kwargs) is None
    assert calls == []


# --- the answer -----------------------------------------------------------------------------------

async def test_the_answer_covers_exactly_the_offered_ids(monkeypatch):
    _configure(monkeypatch)
    got = await _choose(_transport(_answer({"asserted": 0.7, "query": 0.3})))
    assert got == {"asserted": 0.7, "negated": 0.0, "query": 0.3}   # a missing id counts as 0


@pytest.mark.parametrize("probs", [
    {"asserted": 0.6, "uncertain": 0.4},
    # The sharp case: the stray id carries so little that the offered ids still sum to 1 within
    # tolerance, so only the "was this offered?" check can reject it. Filtering it out would hand
    # the caller an answer to a question it never asked.
    {"asserted": 0.99, "uncertain": 0.01},
], ids=["stray-id", "stray-id-tiny"])
async def test_an_id_that_was_not_offered_rejects_the_whole_answer(monkeypatch, probs):
    _configure(monkeypatch)
    assert await _choose(_transport(_answer(probs))) is None


@pytest.mark.parametrize("probs", [
    {"asserted": 0.5, "negated": 0.2},             # sums to 0.7
    {"asserted": 0.9, "negated": 0.9},             # sums to 1.8
    {"asserted": 1.2, "negated": -0.2},            # out of range, though it sums to 1
    {"asserted": 1.01},                            # just over 1, inside the sum tolerance
    {"asserted": float("nan"), "negated": 1.0},
    {"asserted": "0.9", "negated": 0.1},
    {"asserted": True, "negated": 0.0},
], ids=["short", "over", "out-of-range", "just-over-one", "nan", "string", "bool"])
async def test_probabilities_that_are_not_a_distribution_are_rejected(monkeypatch, probs):
    _configure(monkeypatch)
    body = {"answers": {"decision": {"probabilities": probs}}}
    has_nan = any(isinstance(v, float) and v != v for v in probs.values())
    # json.dumps writes NaN as a bare token, which httpx's json= would refuse; send it raw instead
    transport = _transport(raw=json.dumps(body).encode()) if has_nan else _transport(body)
    assert await _choose(transport) is None


@pytest.mark.parametrize("body", [
    {}, {"answers": {}}, {"answers": {"other": {"probabilities": {"asserted": 1.0}}}},
    {"answers": {"decision": {"choice": "asserted"}}},
    {"answers": {"decision": {"probabilities": [1.0]}}},
    {"answers": []}, [],
], ids=["empty", "no-answer", "other-question", "no-probabilities", "list", "answers-list",
        "top-list"])
async def test_an_answer_of_another_shape_is_no_decision(monkeypatch, body):
    _configure(monkeypatch)
    assert await _choose(_transport(body)) is None


@pytest.mark.parametrize("transport", [
    _transport(_answer({"asserted": 1.0}), status=500),
    _transport(_answer({"asserted": 1.0}), status=401),
    _transport(raw=b"<html>gateway error</html>"),
    _transport(exc=httpx.ConnectError("connection refused")),
    _transport(exc=httpx.ReadTimeout("timed out")),
    _transport(exc=RuntimeError("anything at all")),
], ids=["500", "401", "not-json", "connect", "timeout", "unexpected"])
async def test_every_failure_is_none_and_never_raises(monkeypatch, transport):
    _configure(monkeypatch)
    assert await _choose(transport) is None


@pytest.mark.parametrize("raw, expected", [("", 10.0), ("2.5", 2.5), ("abc", 10.0), ("-1", 10.0),
                                           ("0", 10.0), ("inf", 10.0)])
def test_the_timeout_falls_back_to_the_default_on_nonsense(monkeypatch, raw, expected):
    _configure(monkeypatch, timeout_seconds=raw)
    assert dc.configured("TEST")[3] == expected


# --- what reaches the logs ------------------------------------------------------------------------

async def test_no_case_text_question_or_error_message_ever_reaches_the_logs(monkeypatch, caplog):
    _configure(monkeypatch, api_key="kz-77")
    secret_url_error = httpx.ConnectError(f"failed to reach https://user:pw@decide.example {STATE}")
    with caplog.at_level(logging.DEBUG, logger="radagent_common.decision_client"):
        await _choose(_transport(_answer({"asserted": 0.8, "negated": 0.2})))
        await _choose(_transport(_answer({"made-up": 1.0})))
        await _choose(_transport(exc=secret_url_error))
        await _choose(_transport(_answer({"asserted": 1.0})), options={"": "x"})
    text = caplog.text
    assert caplog.records, "the paths above are expected to log something"
    for leaked in (STATE, "pneumothorax", QUESTION, "kz-77", "user:pw", "decide.example"):
        assert leaked not in text, leaked
    assert "top asserted at 0.80" in text              # ids and numbers are fine


# --- the abstain helper ---------------------------------------------------------------------------

@pytest.mark.parametrize("probs, threshold, expected", [
    ({"asserted": 0.8, "negated": 0.2}, 0.7, "asserted"),
    ({"asserted": 0.6, "negated": 0.4}, 0.7, None),
    ({"asserted": 0.7, "negated": 0.3}, 0.7, "asserted"),       # the threshold itself passes
    ({"asserted": 0.5, "negated": 0.5}, 0.0, None),             # a tie abstains
    ({"asserted": 1.0}, 0.5, "asserted"),
    (None, 0.5, None),
    ({}, 0.5, None),
])
def test_pick_applies_the_callers_threshold_and_abstains_on_ties(probs, threshold, expected):
    assert dc.pick(probs, threshold) == expected


# --- one endpoint for one call (#221) -------------------------------------------------------------

USER_URL = "https://novak--elephant.modal.example/v1/systemone"
USER_KEY = "wk-novak01.ws-secret01"       # a proxy token as Modal reads it: <token id>.<token secret>
ALLOWED = "modal.example"                 # the deployment's list of host name endings


def _endpoint(**changes) -> dc.Endpoint:
    values = {"url": USER_URL, "model": "baselabs/elephant-1", "api_key": USER_KEY}
    values.update(changes)
    return dc.Endpoint(**values)


async def test_a_per_call_endpoint_is_called_and_the_environment_is_not_read(monkeypatch):
    _configure(monkeypatch, api_key="the-deployments-key", auth_scheme="azure")
    calls = []
    probs = await _choose(_transport(_answer({"asserted": 0.9, "negated": 0.1}), calls=calls),
                          endpoint=_endpoint(), allowed_hosts=ALLOWED)
    assert set(probs) == set(OPTIONS) and probs["asserted"] == 0.9 and probs["negated"] == 0.1
    (request,) = calls
    assert str(request.url) == USER_URL
    assert request.headers["authorization"] == f"Bearer {USER_KEY}"
    assert "api-key" not in request.headers             # nothing of the environment's came along
    assert json.loads(request.content)["model"] == "baselabs/elephant-1"


@pytest.mark.parametrize("changes", [
    {"url": "http://novak--elephant.modal.example/v1/systemone"},   # plaintext
    {"url": "http://127.0.0.1:8000/v1/systemone"},                  # loopback is no exception here
    {"url": "ftp://novak--elephant.modal.example/x"},
    {"url": "https:///v1/systemone"},                               # no host
    {"url": ""}, {"url": "   "}, {"url": None},
    {"model": ""}, {"model": None},
    {"api_key": ""}, {"api_key": "   "}, {"api_key": None},
    {"api_key": "wk-novak01.ws-secret01\r\nX-Other: 1"},            # a header smuggled in the key
    {"api_key": "wk novak01"},
    {"auth_scheme": "digest"}, {"auth_scheme": None},
])
async def test_a_refused_per_call_endpoint_never_falls_back_to_the_environment(monkeypatch, changes):
    _configure(monkeypatch, api_key="the-deployments-key", allow_insecure="1")
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    assert await _choose(transport, endpoint=_endpoint(**changes), allowed_hosts=ALLOWED) is None
    assert calls == []


async def test_something_that_is_not_an_endpoint_is_refused_and_sends_nothing(monkeypatch):
    _configure(monkeypatch)
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    not_an_endpoint = {"url": USER_URL, "model": "m", "api_key": "k"}
    assert await _choose(transport, endpoint=not_an_endpoint, allowed_hosts=ALLOWED) is None
    assert calls == []


async def test_two_users_each_reach_their_own_endpoint_with_their_own_key():
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    other = _endpoint(url="https://reyes--elephant.modal.example/v1/systemone",
                      api_key="wk-reyes02.ws-secret02")
    assert await _choose(transport, endpoint=_endpoint(), allowed_hosts=ALLOWED) is not None
    assert await _choose(transport, endpoint=other, allowed_hosts=ALLOWED) is not None
    assert [(str(r.url), r.headers["authorization"]) for r in calls] == [
        (USER_URL, f"Bearer {USER_KEY}"),
        ("https://reyes--elephant.modal.example/v1/systemone", "Bearer wk-reyes02.ws-secret02"),
    ]


@pytest.mark.parametrize("raw, expected", [(2.5, 2.5), (3, 3.0), (0, 10.0), (-1, 10.0),
                                           (float("inf"), 10.0), ("5", 10.0), (True, 10.0),
                                           (None, 10.0), (float("nan"), 10.0),
                                           (float("-inf"), 10.0)])
def test_a_per_call_timeout_falls_back_to_the_default_on_nonsense(raw, expected):
    assert dc._from_endpoint("TEST", _endpoint(timeout_seconds=raw), ALLOWED)[3] == expected


@pytest.mark.parametrize("raw, expected", [(86400, 10.0), (10.01, 10.0), (11, 10.0), (1e308, 10.0),
                                           (10 ** 400, 10.0), (10, 10.0), (9.99, 9.99)])
def test_a_per_call_timeout_is_never_over_the_limit(raw, expected):
    """The field may be filled from what a user saved, and the server is that user's too. It can
    shorten the call and never lengthen it."""
    assert dc.MAX_ENDPOINT_TIMEOUT_SECONDS == 10.0
    timeout = dc._from_endpoint("TEST", _endpoint(timeout_seconds=raw), ALLOWED)[3]
    assert timeout == expected and isinstance(timeout, float)


async def test_a_day_long_per_call_timeout_still_ends_at_the_limit(monkeypatch, caplog):
    monkeypatch.setattr(dc, "MAX_ENDPOINT_TIMEOUT_SECONDS", 0.3)

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3)
        return httpx.Response(200, json=_answer({"asserted": 1.0}))

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="radagent_common.decision_client"):
        for _ in range(2):
            assert await _choose(httpx.MockTransport(handler), allowed_hosts=ALLOWED,
                                 endpoint=_endpoint(timeout_seconds=86400)) is None
    assert time.monotonic() - started < 2
    assert caplog.text.count("TimeoutError") == 2
    assert caplog.text.count("the per-call timeout is over the") == 1     # said once, not per call


async def test_a_nonsense_per_call_timeout_is_under_the_limit_too(monkeypatch):
    monkeypatch.setattr(dc, "MAX_ENDPOINT_TIMEOUT_SECONDS", 0.3)
    assert dc._from_endpoint("TEST", _endpoint(timeout_seconds=None), ALLOWED)[3] == 0.3


def test_the_limit_on_the_timeout_is_not_put_on_the_environment_form(monkeypatch):
    _configure(monkeypatch, timeout_seconds="60")
    assert dc.configured("TEST")[3] == 60.0


async def test_a_per_call_key_reaches_no_log_and_no_repr(caplog):
    endpoint = _endpoint()
    assert USER_KEY not in repr(endpoint) and "ws-secret01" not in str(endpoint)
    failure = httpx.ConnectError(f"failed to reach {USER_URL} with {USER_KEY}")
    with caplog.at_level(logging.DEBUG):               # every logger, httpx's own included
        await _choose(_transport(_answer({"asserted": 0.8, "negated": 0.2})), endpoint=endpoint,
                      allowed_hosts=ALLOWED)
        await _choose(_transport(exc=failure), endpoint=endpoint, allowed_hosts=ALLOWED)
        await _choose(_transport({}, status=401), endpoint=endpoint, allowed_hosts=ALLOWED)
        await _choose(_transport(_answer({"asserted": 1.0})), allowed_hosts=ALLOWED,
                      endpoint=_endpoint(url="http://plain.example/v1/systemone"))
        await _choose(_transport(_answer({"asserted": 1.0})), allowed_hosts=ALLOWED,
                      endpoint=_endpoint(api_key=USER_KEY + " x"))
        await _choose(_transport(_answer({"asserted": 1.0})), allowed_hosts=ALLOWED,
                      endpoint=_endpoint(url="https://elsewhere.test/v1/systemone"))
        await _choose(_transport(_answer({"asserted": 1.0})), endpoint=endpoint)
    own = "\n".join(r.getMessage() for r in caplog.records
                    if r.name == "radagent_common.decision_client")
    assert "top asserted at 0.80" in own and "refused" in own
    assert "not an allowed one" in own and "calls to one are off" in own
    for leaked in (USER_KEY, "ws-secret01", "wk-novak01"):
        assert leaked not in caplog.text, leaked
    for leaked in ("novak--elephant", "plain.example", "elsewhere.test", ALLOWED, STATE, QUESTION):
        assert leaked not in own, leaked               # this module logs no address or host either


# --- golden rule 4 --------------------------------------------------------------------------------

def test_the_client_imports_nothing_from_a2a():
    tree = ast.parse(pathlib.Path(dc.__file__).read_text())
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    modules |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m == "a2a" or m.startswith("a2a.") or m.endswith(".a2a") for m in modules)


# --- which hosts a per-call endpoint may be on (#221) ---------------------------------------------

@pytest.mark.parametrize("allowed", [None, "", "   ", " , ", [], (), "*", "*.", "bad/entry",
                                     "https://modal.example", 5, {"modal.example": 1},
                                     b"modal.example", [None, 5]])
async def test_a_per_call_endpoint_sends_nothing_until_hosts_are_allowed(allowed):
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    assert await _choose(transport, endpoint=_endpoint(), allowed_hosts=allowed) is None
    assert calls == []


async def test_a_caller_that_leaves_the_list_out_sends_nothing():
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    assert await _choose(transport, endpoint=_endpoint()) is None
    assert calls == []


@pytest.mark.parametrize("url", [
    "https://novak--elephant.evilmodal.example/v1/systemone",   # ends in the entry, with no dot
    "https://modal.example.evil.test/v1/systemone",             # the entry is not the ending
    "https://evil.test/modal.example",                          # the entry is in the path
    "https://evil.test/?host=novak.modal.example",
    "https://novak--elephant.modal.example./v1/systemone",      # a trailing dot is another name
    "https://caddy/openmrs/ws/rest/v1/session",                 # a service on the same network
    "https://worklist-api:8107/worklist",
    "https://127.0.0.1/v1/systemone",
    "https://[::1]/v1/systemone",
])
async def test_a_per_call_endpoint_on_a_host_that_is_not_allowed_sends_nothing(url):
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    assert await _choose(transport, endpoint=_endpoint(url=url), allowed_hosts=ALLOWED) is None
    assert calls == []


@pytest.mark.parametrize("url", [
    "https://novak--elephant.modal.example@evil.test/v1/systemone",   # a user name shaped like a host
    "https://user:secret@novak--elephant.modal.example/v1/systemone",
    "https://novak--elephant.modal.example\\@evil.test/v1/systemone",
    "https://evil.test\\.modal.example/v1/systemone",
    "https://novak--elephant.modal.example/v1/systemone#part",
    "https://evil.test/#@novak--elephant.modal.example",
    "https://novak--elephant.modal.example:port/v1/systemone",
    "https://novak--elephant.modal.example/v1/system one",
    "https://novak--elephant.modal.ex\u00e4mple/v1/systemone",
    "https://novak--elephant.modal.example/v1/systemone\x7f",
    "https://evil.test%40x.modal.example/v1/systemone",               # reads like a user name: no
    "https://evil.test%2fx.modal.example/v1/systemone",
    "https://novak%2delephant.modal.example/v1/systemone",
    "https://novak_elephant.modal.example/v1/systemone",
    "https://novak$elephant.modal.example/v1/systemone",
    "https://novak~elephant.modal.example/v1/systemone",
    "https://novak*.modal.example/v1/systemone",
    "https://evil.test&x.modal.example/v1/systemone",
    "https://evil.test;x.modal.example/v1/systemone",
    "https://evil.test,x.modal.example/v1/systemone",
    "https://evil.test=x.modal.example/v1/systemone",
    "https://novak..modal.example/v1/systemone",                      # an empty label
    "https://-novak.modal.example/v1/systemone",
    "https://novak-.modal.example/v1/systemone",
    "https://.modal.example/v1/systemone",
])
async def test_a_per_call_address_that_is_not_plain_is_refused_whatever_is_allowed(url):
    """The host that is checked must be the host that is called. An address that two parsers
    could read differently is refused before the list is looked at, with both hosts allowed.
    So is a host that is not a plain host name: every one of the last fifteen ends in an allowed
    entry, and none is a name of letters, digits and hyphens with dots between."""
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    allowed = "modal.example evil.test"
    assert await _choose(transport, endpoint=_endpoint(url=url), allowed_hosts=allowed) is None
    assert calls == []


@pytest.mark.parametrize("url, host", [
    ("https://novak--elephant.modal.example:8443/v1/systemone", "novak--elephant.modal.example"),
    ("https://NOVAK--Elephant.Modal.Example/v1/systemone", "novak--elephant.modal.example"),
    ("https://a1.b-2.modal.example/v1/systemone?x=%40", "a1.b-2.modal.example"),
    ("https://modal.example/v1/systemone", "modal.example"),
    ("https://7.modal.example/v1/system%20one", "7.modal.example"),
])
async def test_a_plain_host_name_is_still_called(url, host):
    """A port, capitals, digits and hyphens are all plain, and a percent sign past the host is
    the path's own business."""
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    assert await _choose(transport, endpoint=_endpoint(url=url), allowed_hosts=ALLOWED) is not None
    assert [request.url.host for request in calls] == [host]


@pytest.mark.parametrize("allowed", [
    "modal.example", "*.modal.example", ".modal.example", "MODAL.Example",
    "other.test, modal.example", "other.test\nmodal.example", "example",
    ["other.test", "*.modal.example"], ("novak--elephant.modal.example",),
])
async def test_an_allowed_host_is_an_entry_or_ends_in_a_dot_and_an_entry(allowed):
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    assert await _choose(transport, endpoint=_endpoint(), allowed_hosts=allowed) is not None
    assert [str(request.url) for request in calls] == [USER_URL]


def test_the_list_is_read_the_way_the_ris_module_reads_its_setting():
    """lh-radiology, RadiologyModelServerCheck.hostEndings: split at commas and white space, lower
    case, no leading "*." or ".", and only plain host names. One value then serves both."""
    assert dc.host_endings("modal.example, *.Modal.RUN\n.x.test\t..y.test modal.example") == (
        "modal.example", "modal.run", "x.test", "y.test")
    assert dc.host_endings("* *. . - -a a- bad/entry http://a b_c a:443 [::1]") == ()
    assert dc.host_endings(["Caddy", None, 5, " modal.example "]) == ("caddy", "modal.example")
    assert dc.host_endings(None) == () and dc.host_endings(7) == () and dc.host_endings({}) == ()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_from_an_allowed_host_is_not_followed(status):
    """307 and 308 would repeat the POST with its Authorization header at the new address."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(status, headers={"location": "https://evil.test/v1/systemone"})

    transport = httpx.MockTransport(handler)
    assert await _choose(transport, endpoint=_endpoint(), allowed_hosts=ALLOWED) is None
    assert [str(request.url) for request in calls] == [USER_URL]


async def test_the_list_is_not_read_for_the_environment_form(monkeypatch):
    _configure(monkeypatch)
    calls = []
    transport = _transport(_answer({"asserted": 1.0}), calls=calls)
    assert await _choose(transport, allowed_hosts="nothing.test") is not None
    assert len(calls) == 1


# --- what a per-call endpoint may send back (#221) ------------------------------------------------

def _padded(size: int) -> bytes:
    """A good answer, made exactly `size` bytes long with trailing spaces."""
    body = json.dumps(_answer({"asserted": 0.9, "negated": 0.1})).encode()
    return body + b" " * (size - len(body))


class _Chunks(httpx.AsyncByteStream):
    """A body sent chunk by chunk, that counts what was read of it."""

    def __init__(self, chunk: bytes, count: int, pause: float = 0.0):
        self.chunk, self.count, self.pause, self.read = chunk, count, pause, 0

    async def __aiter__(self):
        for _ in range(self.count):
            await asyncio.sleep(self.pause)
            self.read += len(self.chunk)
            yield self.chunk


async def test_an_answer_that_never_ends_is_dropped_at_the_limit(caplog):
    body = _Chunks(b" " * 4096, 4096)                                    # 16 MB if read to the end
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=body))
    with caplog.at_level(logging.WARNING, logger="radagent_common.decision_client"):
        assert await _choose(transport, endpoint=_endpoint(), allowed_hosts=ALLOWED) is None
    assert body.read <= dc.MAX_ENDPOINT_ANSWER_BYTES + 4096
    assert "AnswerRefused" in caplog.text


@pytest.mark.parametrize("extra, answered", [(0, True), (1, False)])
async def test_the_limit_is_the_last_size_that_is_read(extra, answered):
    raw = _padded(dc.MAX_ENDPOINT_ANSWER_BYTES + extra)
    probs = await _choose(_transport(raw=raw), endpoint=_endpoint(), allowed_hosts=ALLOWED)
    assert (probs is not None) is answered


def test_the_largest_answer_a_caller_can_ask_for_is_under_the_limit():
    probs = {f"option-with-a-rather-long-name-{i:03d}": 0.12345678901234567
             for i in range(dc.MAX_OPTIONS)}
    assert len(json.dumps(_answer(probs)).encode()) < dc.MAX_ENDPOINT_ANSWER_BYTES


async def test_an_answer_sent_a_byte_at_a_time_ends_at_the_timeout(caplog):
    body = _Chunks(b" ", 60, pause=0.05)                                 # 3 s if read to the end
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=body))
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="radagent_common.decision_client"):
        assert await _choose(transport, endpoint=_endpoint(timeout_seconds=0.3),
                             allowed_hosts=ALLOWED) is None
    assert time.monotonic() - started < 2
    assert "TimeoutError" in caplog.text


async def test_a_server_that_does_not_start_to_answer_ends_at_the_timeout():
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(3)
        return httpx.Response(200, json=_answer({"asserted": 1.0}))

    started = time.monotonic()
    assert await _choose(httpx.MockTransport(handler), endpoint=_endpoint(timeout_seconds=0.3),
                         allowed_hosts=ALLOWED) is None
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("size", [1024, 4 * dc.MAX_ENDPOINT_ANSWER_BYTES])
async def test_a_compressed_answer_is_not_asked_for_and_is_refused(size):
    """Fewer bytes than the limit can unpack to any size, so none is unpacked to find out: a small
    answer that would be good is refused as well."""
    calls = []
    packed = gzip.compress(_padded(size))
    assert len(packed) < dc.MAX_ENDPOINT_ANSWER_BYTES

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, headers={"content-encoding": "gzip"},
                              stream=_Chunks(packed, 1))

    assert await _choose(httpx.MockTransport(handler), endpoint=_endpoint(),
                         allowed_hosts=ALLOWED) is None
    assert [request.headers["accept-encoding"] for request in calls] == ["identity"]


async def test_the_environment_form_reads_an_answer_as_before(monkeypatch):
    _configure(monkeypatch)
    calls = []
    raw = _padded(2 * dc.MAX_ENDPOINT_ANSWER_BYTES)
    assert await _choose(_transport(raw=raw, calls=calls)) is not None
    assert "gzip" in calls[0].headers["accept-encoding"]

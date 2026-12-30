"""Tests for llm_draft.draft_impression (#77).

Uses httpx.MockTransport so every network call is intercepted -- never touches a real LLM
endpoint. Covers: the default-off gate, the half-set misconfiguration warn-once-and-degrade,
best-effort degrade-to-None on every failure mode (network, timeout, non-2xx, malformed JSON,
empty recommendations, prose that ignores a confirmed critical flag), and the happy path.
"""
from __future__ import annotations

import json as _json

import httpx
import pytest

import llm_draft
from llm_draft import LLMDraft, draft_impression

_LLM_ENV = (
    "IMPRESSION_LLM_BASE_URL", "IMPRESSION_LLM_MODEL",
    "IMPRESSION_LLM_API_KEY", "IMPRESSION_LLM_TIMEOUT_SECONDS",
    "IMPRESSION_LLM_ALLOW_INSECURE", "IMPRESSION_LLM_REJECT_UNFLAGGED_CRITICAL",
)

# Capture the real AsyncClient before any monkeypatch replaces it -- tests patch
# llm_draft.httpx.AsyncClient, the same class object as this one (import httpx shares the ref).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

CRITICAL_FLAGS = [{"label": "pneumothorax", "severity": "critical"}]


def _clear(monkeypatch) -> None:
    for k in _LLM_ENV:
        monkeypatch.delenv(k, raising=False)


def _configure(monkeypatch, base_url: str = "http://localhost:8000/v1", model: str = "test-model") -> None:
    # Default to a loopback base URL: the transport guard allows it, so the behavioural tests below
    # exercise the LLM path itself. The plaintext-remote guard is covered by its own tests.
    monkeypatch.setenv("IMPRESSION_LLM_BASE_URL", base_url)
    monkeypatch.setenv("IMPRESSION_LLM_MODEL", model)


def _install(monkeypatch, transport: httpx.MockTransport) -> None:
    monkeypatch.setattr(
        "llm_draft.httpx.AsyncClient",
        lambda **kw: _REAL_ASYNC_CLIENT(transport=transport, **kw),
    )


def _responding(status_code: int = 200, content: str = "") -> tuple[httpx.MockTransport, list[dict]]:
    """A transport that answers every POST with a chat-completion envelope wrapping `content`,
    recording each intercepted request for post-hoc assertions."""
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "body": _json.loads(request.content or b"{}")})
        return httpx.Response(status_code, json={"choices": [{"message": {"content": content}}]})

    return httpx.MockTransport(handler), seen


async def test_disabled_when_unset(monkeypatch):
    _clear(monkeypatch)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200)

    _install(monkeypatch, httpx.MockTransport(handler))
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None
    assert calls["n"] == 0  # unset is the default -- no network call attempted at all


async def test_misconfigured_half_set_warns_once_and_degrades(monkeypatch, caplog):
    _clear(monkeypatch)
    monkeypatch.setenv("IMPRESSION_LLM_BASE_URL", "http://llm-host:8000/v1")  # model left unset
    monkeypatch.setattr(llm_draft, "_warned_misconfigured", False)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None
    assert "must both be set" in caplog.text


async def test_model_down_degrades_to_none(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _install(monkeypatch, httpx.MockTransport(refuse))
    out = await draft_impression(
        conclusion="no acute findings", finding_labels="", critical_flags=[], ehr_context={}
    )
    assert out is None


async def test_timeout_degrades_to_none(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out", request=request)

    _install(monkeypatch, httpx.MockTransport(slow))
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None


async def test_http_5xx_degrades_to_none(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(500, content="")
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None


async def test_malformed_json_degrades_to_none(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(200, content="not json at all")
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None
    assert "JSONDecodeError" in caplog.text


async def test_empty_recommendations_accepted_without_critical_flags(monkeypatch):
    """A normal study warrants no recommendation, and the model says so with [] (#103).

    This used to be rejected as malformed, which discarded the LLM draft for most of a screening
    cohort -- 11 of 12 studies on the demo host -- while every deployment check said the feature
    was on, because the fallback to the template is silent by design.
    """
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = '{"impressionText": "No acute cardiopulmonary abnormality.", "recommendations": []}'
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text="No acute cardiopulmonary abnormality.", recommendations=[])


async def test_empty_recommendations_still_refused_beside_a_critical_flag(monkeypatch, caplog):
    """Where a recommendation is load-bearing, silence is not acceptable (#103).

    Prose that names a confirmed critical finding and then advises nothing reads as reassurance,
    so this keeps falling back to the deterministic template, which does carry an action.
    """
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = '{"impressionText": "Pneumothorax is present.", "recommendations": []}'
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="", finding_labels="pneumothorax", critical_flags=CRITICAL_FLAGS, ehr_context={},
    )
    assert out is None
    assert "no recommendations alongside a confirmed critical flag" in caplog.text


async def test_non_string_recommendations_still_rejected(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = '{"impressionText": "No acute findings.", "recommendations": [{"text": "Follow up."}]}'
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None
    assert "malformed recommendations" in caplog.text


async def test_trailing_commentary_after_the_json_is_tolerated(monkeypatch):
    """Backends decorate the object despite response_format (#103): "Extra data" threw the draft away."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = (
        'Here is the impression:\n'
        '{"impressionText": "No acute findings.", "recommendations": ["Routine follow-up."]}\n'
        'Let me know if you would like it shortened.'
    )
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text="No acute findings.", recommendations=["Routine follow-up."])


async def test_brace_inside_the_prose_does_not_unbalance_the_scan(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = '{"impressionText": "Density measures 40 HU {sic}.", "recommendations": ["Correlate."]} trailing'
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text="Density measures 40 HU {sic}.", recommendations=["Correlate."])


async def test_fallback_is_counted_and_logged(monkeypatch, caplog):
    """The #103 failure mode was silence, not error: every check looked healthy while the feature
    was inert. A running tally makes the rate visible without diffing outputs."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    monkeypatch.setattr(llm_draft, "_ATTEMPTS", 0)
    monkeypatch.setattr(llm_draft, "_FALLBACKS", 0)
    transport, _ = _responding(200, content="not json at all")
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None
    assert "fell back to the deterministic template (1 of 1 attempts since start)" in caplog.text


async def test_prose_not_mentioning_critical_flag_degrades_to_none(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = '{"impressionText": "No acute findings identified.", "recommendations": ["Routine follow-up."]}'
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="large pneumothorax", finding_labels="", critical_flags=CRITICAL_FLAGS, ehr_context={}
    )
    assert out is None
    assert "prose does not assert 1 of 1 confirmed critical flag(s)" in caplog.text


async def test_success_returns_llm_draft(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch, model="test-model")
    content = (
        '{"impressionText": "Findings consistent with a right-sided pneumothorax.", '
        '"recommendations": ["Urgent clinical correlation recommended."]}'
    )
    transport, seen = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="large right pneumothorax",
        finding_labels="pneumothorax",
        critical_flags=CRITICAL_FLAGS,
        ehr_context={"activeProblems": [{"display": "COPD"}]},
    )
    assert out == LLMDraft(
        impression_text="Findings consistent with a right-sided pneumothorax.",
        recommendations=["Urgent clinical correlation recommended."],
    )
    assert len(seen) == 1
    assert seen[0]["url"] == "http://localhost:8000/v1/chat/completions"
    assert seen[0]["body"]["model"] == "test-model"
    assert seen[0]["body"]["messages"][-1]["role"] == "user"


# --- the Gemini API: nothing is kept there -----------------------------------------------------

GEMINI = "https://generativelanguage.googleapis.com/v1/interactions"
GEMINI_BASE_URLS = ["https://generativelanguage.googleapis.com/v1beta/openai",
                    "https://generativelanguage.googleapis.com/v1beta/openai/",
                    "https://generativelanguage.googleapis.com/v1"]
GOOD_DRAFT = '{"impressionText": "No acute findings.", "recommendations": []}'


def _gemini(*answers: str, status: str = "completed", code: int = 200) -> tuple[httpx.MockTransport, list]:
    """A fake Interactions API that gives these answers in turn, and the requests it got."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        text = answers[min(len(seen), len(answers)) - 1]
        return httpx.Response(code, json={"status": status, "steps": [
            {"type": "thought", "signature": "s"},
            {"type": "model_output", "content": [{"type": "text", "text": text}]}]})

    return httpx.MockTransport(handler), seen


@pytest.mark.parametrize("base_url", GEMINI_BASE_URLS)
async def test_gemini_is_asked_with_store_false_whichever_address_is_set(monkeypatch, base_url):
    """The request carries the report and the EHR summary. The OpenAI-compatible address, which a
    deployment may still have in its settings, has no documented way to keep nothing."""
    _clear(monkeypatch)
    _configure(monkeypatch, base_url=base_url, model="gemini-test")
    monkeypatch.setenv("IMPRESSION_LLM_API_KEY", "k-secret")
    transport, seen = _gemini(GOOD_DRAFT)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Clear lungs.", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text="No acute findings.", recommendations=[])
    (request,) = seen
    body = _json.loads(request.content)
    assert str(request.url) == GEMINI
    assert body["store"] is False
    assert body["model"] == "gemini-test"
    assert body["system_instruction"] == llm_draft._SYSTEM_PROMPT
    assert "Clear lungs." in body["input"]
    assert body["response_format"]["schema"]["required"] == ["impressionText", "recommendations"]
    assert request.headers["x-goog-api-key"] == "k-secret"
    assert "authorization" not in request.headers


async def test_the_second_try_stores_nothing_either(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch, base_url=GEMINI_BASE_URLS[0])
    transport, seen = _gemini("not json", GOOD_DRAFT)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is not None
    assert [_json.loads(r.content)["store"] for r in seen] == [False, False]


async def test_a_gemini_draft_goes_through_the_same_checks(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch, base_url=GEMINI_BASE_URLS[0])
    transport, _ = _gemini(GOOD_DRAFT)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="large pneumothorax", finding_labels="",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert out is None
    assert "confirmed critical flag" in caplog.text


@pytest.mark.parametrize("fault, logged", [({"status": "incomplete"}, "the interaction is incomplete"),
                                           ({"code": 404}, "HTTP 404")])
async def test_a_gemini_failure_falls_back_and_is_counted(monkeypatch, caplog, fault, logged):
    _clear(monkeypatch)
    _configure(monkeypatch, base_url=GEMINI_BASE_URLS[0])
    monkeypatch.setattr(llm_draft, "_ATTEMPTS", 0)
    monkeypatch.setattr(llm_draft, "_FALLBACKS", 0)
    transport, seen = _gemini(GOOD_DRAFT, **fault)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None and len(seen) == 1
    assert logged in caplog.text
    assert "(1 of 1 attempts since start)" in caplog.text


async def test_plaintext_remote_refused_by_default(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch, base_url="http://llm-host:8000/v1")  # non-loopback plaintext
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    _install(monkeypatch, httpx.MockTransport(handler))
    out = await draft_impression(
        conclusion="large pneumothorax", finding_labels="pneumothorax",
        critical_flags=CRITICAL_FLAGS, ehr_context={"activeProblems": [{"display": "COPD"}]},
    )
    assert out is None
    assert calls["n"] == 0  # refused BEFORE any request leaves the process -- no PHI on the wire
    assert "plaintext" in caplog.text.lower()


async def test_plaintext_remote_allowed_with_optin(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch, base_url="http://llm-host:8000/v1")
    monkeypatch.setenv("IMPRESSION_LLM_ALLOW_INSECURE", "1")
    content = ('{"impressionText": "Findings consistent with a pneumothorax.", '
               '"recommendations": ["Urgent clinical correlation."]}')
    transport, seen = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="pneumothorax", finding_labels="pneumothorax",
        critical_flags=CRITICAL_FLAGS, ehr_context={},
    )
    assert out is not None and len(seen) == 1  # opt-in lets it proceed


async def test_optin_accepts_capitalised_true(monkeypatch):
    # truthy set matches FHIR2_ALLOW_INSECURE_WRITE: True/YES/Yes all work, not just "1"
    assert llm_draft._egress_transport_is_secure("https://remote/v1")
    for val in ("1", "true", "True", "YES", "Yes"):
        monkeypatch.setenv("IMPRESSION_LLM_ALLOW_INSECURE", val)
        assert llm_draft._egress_transport_is_secure("http://llm-host:8000/v1"), val
    monkeypatch.setenv("IMPRESSION_LLM_ALLOW_INSECURE", "no")
    assert not llm_draft._egress_transport_is_secure("http://llm-host:8000/v1")


async def test_https_remote_allowed_without_optin(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch, base_url="https://llm-host/v1")  # TLS -> always fine
    content = ('{"impressionText": "Pneumothorax noted.", "recommendations": ["Correlate."]}')
    transport, seen = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="pneumothorax", finding_labels="", critical_flags=CRITICAL_FLAGS, ehr_context={},
    )
    assert out is not None and len(seen) == 1


# --- the flag-consistency check is negation-aware and exhaustive ----------------------

def _draft_json(impression: str, recommendations: list[str] | None = None) -> str:
    return _json.dumps({"impressionText": impression,
                        "recommendations": recommendations or ["clinical correlation"]})


async def test_negated_prose_is_rejected(monkeypatch):
    """The reassuring-prose case the consistency check exists for: the draft NAMES the confirmed
    flag only to negate it. A bare substring test accepts this; the negation-aware check must
    not -- reassuring prose next to a real critical finding is the worst failure shape."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(
        content=_draft_json("No pneumothorax is identified. Lungs are clear."))
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="large right pneumothorax", finding_labels="pneumothorax",
        critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert out is None


async def test_prose_must_assert_every_confirmed_flag(monkeypatch):
    """Two confirmed flags, prose asserting only one: silent about the other -> rejected. Prose
    asserting both -> accepted."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    two_flags = [{"label": "pneumothorax", "severity": "critical"},
                 {"label": "aortic dissection", "severity": "critical"}]

    # conclusion carries the side, so the laterality reject is not what is being measured here
    grounded = "Large right-sided pneumothorax."
    transport, _ = _responding(content=_draft_json("Large pneumothorax on the right."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion=grounded, finding_labels="",
                                 critical_flags=two_flags, ehr_context={})
    assert out is None

    transport2, _ = _responding(content=_draft_json(
        "Large pneumothorax on the right. Findings concerning for aortic dissection."))
    _install(monkeypatch, transport2)
    out2 = await draft_impression(conclusion=grounded, finding_labels="",
                                  critical_flags=two_flags, ehr_context={})
    assert isinstance(out2, LLMDraft)


async def test_flag_asserted_after_a_negated_mention_is_accepted(monkeypatch):
    """The #78 matcher's any-occurrence-asserted semantics must carry over: prose that first
    negates a small pneumothorax but asserts the remaining one is consistent, not a reject --
    over-rejection would silently cost every nuanced draft."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "No small apical pneumothorax; however a large basal pneumothorax remains."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert isinstance(out, LLMDraft)


# --- the never-raise contract holds without handler.py's backstop ---------------------

async def test_malformed_base_url_never_raises(monkeypatch):
    """urlparse raises ValueError on an invalid-IPv6 base URL, and that used to happen OUTSIDE
    the try -- escaping a module whose whole contract is None-never-raise. The handler backstop
    caught it in production, which made the backstop load-bearing; now the module honours its
    own contract."""
    _clear(monkeypatch)
    _configure(monkeypatch, base_url="http://[::1oops/v1")
    out = await draft_impression(conclusion="", finding_labels="",
                                 critical_flags=[], ehr_context={})
    assert out is None


async def test_unexpected_ehr_context_shape_never_raises(monkeypatch):
    """Prompt building sits under the ladder too: a list where a dict was expected degrades to
    the template like any other failure."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json("Clear lungs."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="",
                                 critical_flags=[], ehr_context=["not", "a", "dict"])
    assert out is None


# --- only CODED clinical context rides to the external endpoint -----------------------

async def test_uncoded_ehr_entries_never_reach_the_prompt(monkeypatch):
    """fhir_client's projector falls back to the CodeableConcept's free `text` for the display
    when nothing is coded -- clinician-typed narrative. An uncoded entry must therefore be
    dropped from the outbound prompt entirely; a coded entry's terminology display rides."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json("Clear lungs."))
    _install(monkeypatch, transport)
    await draft_impression(
        conclusion="", finding_labels="", critical_flags=[],
        ehr_context={
            "activeProblems": [
                {"code": "J45.909", "display": "Asthma"},
                {"code": "", "display": "pt anxious re spouse's diagnosis, see note"},
            ],
            "relevantLabs": [
                {"code": "2160-0", "display": "Creatinine", "value": 1.1, "unit": "mg/dL"},
                {"display": "free-text lab comment from the chart"},
            ],
        })
    (request,) = seen
    outbound = _json.dumps(request["body"])
    assert "Asthma" in outbound and "Creatinine" in outbound
    assert "anxious" not in outbound
    assert "free-text lab comment" not in outbound


async def test_a_code_with_no_display_never_reaches_the_prompt(monkeypatch):
    """The other half of the coded/uncoded rule. A code WITHOUT a display used to fall back to
    the bare code, so the prompt read "Active problems: E11.9" -- and a model asked for clinical
    prose invents a name for it, because the name is not in the data for any model to find. On
    the deployed model that put an invented liver laceration and an invented abdominal injury
    into a pre-sign draft -- one from a haematological code, one from a head-injury code -- and
    a pre-sign draft is a chart-bound path. Dropping the entry costs context; keeping it puts an
    invented diagnosis in front of a radiologist. (Codes below are illustrative, not the ones
    measured on: cohort codes are patient data and do not belong in a fixture.)"""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json("Clear lungs."))
    _install(monkeypatch, transport)
    await draft_impression(
        conclusion="", finding_labels="", critical_flags=[],
        ehr_context={
            "activeProblems": [
                {"code": "J45.909", "display": "Asthma"},
                {"code": "E11.9"},
                {"code": "M17.11", "display": ""},
            ],
            "relevantLabs": [
                {"code": "2160-0", "display": "Creatinine", "value": 1.1, "unit": "mg/dL"},
                {"code": "1975-2", "value": 0.4, "unit": "mg/dL"},
            ],
        })
    (request,) = seen
    outbound = _json.dumps(request["body"])
    assert "Asthma" in outbound and "Creatinine" in outbound
    assert "E11.9" not in outbound
    assert "M17.11" not in outbound
    assert "1975-2" not in outbound


async def test_the_prompt_forbids_the_three_pre_sign_fabrications(monkeypatch):
    """A pre-sign draft carries no report, so the model has even less to ground it than the
    post-sign case -- and it fills the shapes an impression usually has. Measured on the
    deployed model over the 25 CAD-positive cohort studies: 9/25 invented symptoms or an
    examination, 24/25 called the screen "confirmed" (several naming a clinical source for it),
    and a side appeared on studies whose classifier has no laterality head. Each clause is
    pinned here so it cannot be dropped as prompt clutter."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json("Pneumothorax.", ["Urgent review."]))
    _install(monkeypatch, transport)
    await draft_impression(conclusion="", finding_labels="Pneumothorax",
                           critical_flags=CRITICAL_FLAGS, ehr_context={})
    (request,) = seen
    system = "".join(m["content"] for m in request["body"]["messages"]
                     if m["role"] == "system").lower()
    # 1. no invented presentation
    assert "do not describe symptoms" in system
    assert "physical examination" in system
    # 2. "confirmed" means a screening tool reported it, not that a clinician verified it
    assert "confirmed by an examination" in system
    assert "not that it has been clinically verified" in system
    # 3. no guessed side
    assert "do not state a side" in system


async def test_a_side_the_source_text_never_gave_is_rejected(monkeypatch):
    """The prompt asks for this and asking was not enough: on the deployed model 3 of 25
    pre-sign drafts still wrote "A pneumothorax is present in the right lung" with no report,
    no side in the context, and a classifier that has no laterality head to produce one. Same
    lesson as the placeholder reject (#117/!159) -- a prompt clause is a request, a parser
    reject is a guard. Falls back to the deterministic template, which never states a side it
    was not given."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present in the right lung.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert out is None


async def test_a_side_stated_only_in_a_recommendation_is_rejected(monkeypatch):
    """Recommendations are scanned too, not just the impression -- "Chest tube to the right
    side" is the same invention one field over, and the recommendations are what a reader is
    meant to act on. Exactly the reason the placeholder reject scans both."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present.", ["Consider chest tube placement on the right."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert out is None


async def test_a_side_the_report_gave_rides(monkeypatch):
    """The mirror, and the reason the check is grounded rather than absolute: post-sign the
    report conclusion routinely names a side, and a draft that repeats it is correct. Rejecting
    that would cost the deterministic template on most real post-sign drafts."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present in the right lung.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Moderate right apical pneumothorax.",
                                 finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert isinstance(out, LLMDraft)
    assert out.impression_text == "A pneumothorax is present in the right lung."


async def test_a_side_grounded_only_in_the_ehr_context_rides(monkeypatch):
    """Grounding is the whole prompt, not just the conclusion: a side named in the EHR context
    is text the model was given, so repeating it is not invention. Pins that the check reads the
    context too, which is what makes it safe to apply pre-sign where there IS no conclusion."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "Left-sided pleural effusion.", []))
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="", finding_labels=[EFFUSION_LABEL], critical_flags=[],
        ehr_context={"activeProblems": [
            {"code": "K21.9", "display": "Left-sided pleural effusion"}]})
    assert isinstance(out, LLMDraft)


async def test_an_idiomatic_left_or_right_is_not_a_stated_side(monkeypatch):
    """"If left untreated" and "right away" are ordinary phrasing for exactly the recommendations
    this agent writes, and neither claims a side. A word-anywhere scan rejected every draft
    carrying one -- silently, since the fallback is by design -- so the guard cost the LLM path
    drafts that had invented nothing. Stripped before the scan; anything NOT on that short list
    still rejects, which keeps the safe direction."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present.",
        ["If left untreated, a tension pneumothorax may develop.",
         "Recommend chest tube placement right away.",
         "Any existing drain should be left in place."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert isinstance(out, LLMDraft)


async def test_an_idiom_in_the_grounding_does_not_ground_a_real_side(monkeypatch):
    """The carve-out is applied to BOTH sides of the comparison. If idioms were stripped only
    from the draft, a conclusion reading "if left untreated" would ground the word "left" and
    license a fabricated left-sided finding -- the carve-out would become the hole. Here the
    only "left" in the source text is idiomatic, so the draft's anatomical left is still an
    invention and is still rejected."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present in the left apex.", []))
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="Pneumothorax. If left untreated this may enlarge.",
        finding_labels="Pneumothorax", critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert out is None


async def test_left_unchanged_is_a_stated_side(monkeypatch):
    """#216. "left unchanged" was on the idiom list, so a draft could say "left unchanged" about
    a side the report never named. It names the left side, so it must be grounded like any other."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "Right pleural effusion has decreased, left unchanged.", []))
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="Right pleural effusion has decreased.", finding_labels=[EFFUSION_LABEL],
        critical_flags=[], ehr_context={})
    assert out is None


async def test_left_unchanged_rides_when_the_report_names_the_left_side(monkeypatch):
    """The mirror: the same draft is kept when the report says the left side is unchanged."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "Right pleural effusion has decreased, left unchanged.", []))
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="Right pleural effusion has decreased, left unchanged.",
        finding_labels=[EFFUSION_LABEL], critical_flags=[], ehr_context={})
    assert isinstance(out, LLMDraft)


async def test_json_fence_wrapped_response_is_accepted(monkeypatch):
    """response_format support varies across OpenAI-compatible backends; a fenced-but-valid
    draft must parse rather than fall back."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    fenced = "```json\n" + _draft_json("Large pneumothorax on the right.") + "\n```"
    transport, _ = _responding(content=fenced)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Large right-sided pneumothorax.",
                                 finding_labels="", critical_flags=CRITICAL_FLAGS,
                                 ehr_context={})
    assert isinstance(out, LLMDraft)
    # doubles as the allow-path for the laterality reject: the conclusion names the side
    assert out.impression_text == "Large pneumothorax on the right."


async def test_prompt_demands_an_action_when_a_critical_flag_is_present(monkeypatch):
    """The parser refuses an empty recommendation list beside a critical flag, so the prompt has
    to ask for one; otherwise the LLM path fails exactly where it is most valuable (#103)."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = '{"impressionText": "Pneumothorax is present.", "recommendations": ["Chest tube."]}'
    transport, seen = _responding(200, content=content)
    _install(monkeypatch, transport)
    await draft_impression(
        conclusion="", finding_labels="pneumothorax", critical_flags=CRITICAL_FLAGS, ehr_context={},
    )
    sent = seen[0]["body"]["messages"][1]["content"]
    assert "at least one concrete action" in sent


async def test_prompt_stays_quiet_about_actions_on_a_normal_study(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = '{"impressionText": "No acute findings.", "recommendations": []}'
    transport, seen = _responding(200, content=content)
    _install(monkeypatch, transport)
    await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    sent = seen[0]["body"]["messages"][1]["content"]
    assert "at least one concrete action" not in sent


def _responding_sequence(contents):
    """A transport that answers each POST with the next content in `contents`."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(_json.loads(request.content or b"{}"))
        body = contents[min(len(seen) - 1, len(contents) - 1)]
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})

    return httpx.MockTransport(handler), seen


async def test_unparseable_reply_is_retried_once_and_accepted(monkeypatch):
    """The model answered, it just answered badly (#103). Sampling is not deterministic, so one
    retry recovers the impression instead of spending the study on the template."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    good = '{"impressionText": "No acute findings.", "recommendations": ["Routine follow-up."]}'
    transport, seen = _responding_sequence(['{"impressionText": "broken", "recomm',  good])
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text="No acute findings.", recommendations=["Routine follow-up."])
    assert len(seen) == 2, "should have asked exactly twice"


async def test_two_bad_replies_fall_back_to_the_template(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding_sequence(["still not json"])
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None
    assert len(seen) == 2, "one retry, then give up"
    assert "fell back to the deterministic template" in caplog.text


async def test_transport_failure_is_not_retried(monkeypatch):
    """A timeout already cost the full budget in front of a radiologist's read; do not pay twice."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    calls = {"n": 0}

    def timing_out(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.TimeoutException("timed out", request=request)

    _install(monkeypatch, httpx.MockTransport(timing_out))
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None
    assert calls["n"] == 1


# --- unfilled template placeholders in the drafted prose --------------------------------
# The two impression texts below are VERBATIM from a live local-model run (llama3.2:3b on the
# demo host, 2026-08-20): 2 of 30 normal-case drafts came back carrying one. They matter more
# than an invented string would, because the pre-sign path writes impressionText straight into
# the chart as a preliminary DiagnosticReport. The prompts behind them were synthetic textbook
# phrases with an empty ehr_context -- no cohort text reached the model, so this is model
# output about nobody.

async def test_observed_patient_name_placeholder_is_rejected(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    leaked = ("The radiologic examination of [patient name] revealed no evidence of acute "
              "cardiopulmonary pathology. The study is normal.")
    content = _json.dumps({"impressionText": leaked, "recommendations": []})
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None


async def test_observed_insert_context_placeholder_is_rejected(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    leaked = ("The patient presented with [insert context], and no acute cardiopulmonary "
              "abnormalities were identified on imaging.")
    content = _json.dumps({"impressionText": leaked, "recommendations": []})
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out is None


async def test_placeholder_in_a_recommendation_is_rejected(monkeypatch):
    """Same defect one field over -- and the recommendations are what a reader acts on."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = _json.dumps({
        "impressionText": "Findings consistent with a right-sided pneumothorax.",
        "recommendations": ["Contact [ordering physician] urgently."],
    })
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(
        conclusion="", finding_labels="", critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert out is None


async def test_a_placeholder_draft_is_retried_once_and_a_clean_retry_is_accepted(monkeypatch):
    """The reject rides the existing #103 retry ladder, which is what makes it cheap: sampling is
    not deterministic, so the second ask usually comes back filled in."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    leaked = _json.dumps({"impressionText": "Study of [patient name] is normal.",
                          "recommendations": []})
    clean = _json.dumps({"impressionText": "No acute cardiopulmonary abnormality.",
                         "recommendations": []})
    transport, seen = _responding_sequence([leaked, clean])
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text="No acute cardiopulmonary abnormality.", recommendations=[])
    assert len(seen) == 2


async def test_curly_braces_in_prose_are_still_accepted(monkeypatch):
    """Pinned alongside the guard: {sic} is legitimate prose, so the check stays square-only."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    content = _json.dumps({"impressionText": "Density measures 40 HU {sic}.",
                           "recommendations": ["Correlate."]})
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text="Density measures 40 HU {sic}.", recommendations=["Correlate."])


async def test_comparison_operators_in_prose_are_not_placeholders(monkeypatch):
    """The other reason the check is square-only: radiology writes comparison operators."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    prose = "Subcentimetre nodule <5 mm; cardiothoracic ratio >0.5."
    content = _json.dumps({"impressionText": prose, "recommendations": []})
    transport, _ = _responding(200, content=content)
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="", critical_flags=[], ehr_context={})
    assert out == LLMDraft(impression_text=prose, recommendations=[])


# --- confirmed NON-CRITICAL findings (#76 rehearsal, 2026-08-20) ---------------------------
#
# effusion-detect is the first non-critical producer. The prompt named only CRITICAL findings as
# authoritative, so a study whose one COMPLETE finding was a pleural effusion arrived as
# "critical findings: none" with no report conclusion, and the model wrote a NORMAL impression --
# which the pre-sign path then wrote to the chart. Reproduced live on 5 of 5 effusion-only
# studies, one at p=0.77.

EFFUSION_LABEL = ("Pleural effusion (screening p=0.65, raw 0.376 vs op 0.103); "
                  "screening signal only, not a read")


def test_finding_terms_keeps_only_the_pathology_head():
    """Matching the whole label would reject every draft: no prose repeats the calibration tail."""
    assert llm_draft._finding_terms([EFFUSION_LABEL]) == ["pleural effusion"]
    assert llm_draft._finding_terms(EFFUSION_LABEL) == ["pleural effusion"]
    assert llm_draft._finding_terms(["Pneumothorax (screening p=0.50)", EFFUSION_LABEL]) == [
        "pneumothorax", "pleural effusion"]
    assert llm_draft._finding_terms([]) == []
    assert llm_draft._finding_terms(["", None]) == []


def test_finding_terms_reads_the_number_free_label_too():
    """#154 dropped the numbers from the label ("<Display>; screening signal only, not a read"),
    so there is no "(" to split at. Split at ";" too, or the whole label becomes the term and the
    assertion check rejects every draft on a positive study."""
    assert llm_draft._finding_terms(["Pleural effusion; screening signal only, not a read"]) == [
        "pleural effusion"]
    assert llm_draft._finding_terms(["Pneumothorax; screening signal only, not a read",
                                     EFFUSION_LABEL]) == ["pneumothorax", "pleural effusion"]


def test_duplicate_finding_labels_dedupe():
    assert llm_draft._finding_terms([EFFUSION_LABEL, EFFUSION_LABEL]) == ["pleural effusion"]


async def test_normal_prose_next_to_a_confirmed_effusion_is_refused(monkeypatch):
    """THE regression: no critical flag, a confirmed effusion, and the model says the study is
    normal. Must degrade to None so the deterministic recital runs instead."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(
        content=_draft_json("No acute cardiopulmonary abnormality."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels=[EFFUSION_LABEL],
                                 critical_flags=[], ehr_context={})
    assert out is None


async def test_negating_a_confirmed_non_critical_finding_is_refused(monkeypatch):
    """Naming the finding only to negate it, the non-critical twin of the critical-flag case."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "No pleural effusion or pneumothorax is identified."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels=[EFFUSION_LABEL],
                                 critical_flags=[], ehr_context={})
    assert out is None


async def test_prose_asserting_the_confirmed_effusion_is_accepted(monkeypatch):
    """The fix must not reject a correct draft: recommendations may still be empty for a
    non-critical finding (#103), so only the assertion matters here."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "Small left pleural effusion. Clinical correlation recommended."))
    _install(monkeypatch, transport)
    # the conclusion names the side, so this stays a test of the assertion rule rather than of
    # the laterality reject
    out = await draft_impression(conclusion="Small left pleural effusion.",
                                 finding_labels=[EFFUSION_LABEL],
                                 critical_flags=[], ehr_context={})
    assert out == LLMDraft(
        impression_text="Small left pleural effusion. Clinical correlation recommended.",
        recommendations=["clinical correlation"])


async def test_every_confirmed_finding_must_be_asserted_not_just_one(monkeypatch):
    """A study that fires both heads: prose naming only the pneumothorax is silent about the
    effusion. That is the shape of the 18 stale drafts found on the host."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    labels = ["Pneumothorax (screening p=0.53)", EFFUSION_LABEL]
    transport, _ = _responding(content=_draft_json(
        "Pneumothorax is present. No other acute cardiopulmonary abnormalities are identified."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels=labels,
                                 critical_flags=[], ehr_context={})
    assert out is None

    transport2, _ = _responding(content=_draft_json(
        "Pneumothorax is present with an accompanying pleural effusion."))
    _install(monkeypatch, transport2)
    out2 = await draft_impression(conclusion="", finding_labels=labels,
                                  critical_flags=[], ehr_context={})
    assert out2 is not None


async def test_a_study_with_no_confirmed_finding_may_still_read_normal(monkeypatch):
    """The check must not fire when nothing was confirmed: most of a screening cohort is normal,
    and post-sign this path runs over reports with no AI finding at all (#103)."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(
        content=_draft_json("No acute cardiopulmonary abnormality.", recommendations=[]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Lungs are clear.", finding_labels=[],
                                 critical_flags=[], ehr_context={})
    assert out is not None
    assert out.impression_text == "No acute cardiopulmonary abnormality."


async def test_the_prompt_names_confirmed_findings_as_authoritative(monkeypatch):
    """The prompt is the wire contract with the model: if it stops naming the confirmed findings,
    the model goes back to inferring normality and these tests still pass on canned replies."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json("Small pleural effusion."))
    _install(monkeypatch, transport)
    await draft_impression(conclusion="", finding_labels=[EFFUSION_LABEL],
                           critical_flags=[], ehr_context={})
    prompt = seen[0]["body"]["messages"][1]["content"]
    assert "Confirmed AI screening findings (authoritative, do not contradict): pleural effusion" in prompt
    assert "MUST name each of them as present" in prompt
    assert "do NOT write that the study is normal" in prompt.replace("Do NOT", "do NOT")


# --- #141: prose asserting a critical finding the flags do not contain ------------------------

from handler import _CRITICAL_KEYWORDS  # noqa: E402 - the table the flags are derived from

_REJECT_ENV = "IMPRESSION_LLM_REJECT_UNFLAGGED_CRITICAL"


async def test_without_a_report_an_unflagged_critical_finding_is_rejected(monkeypatch, caplog):
    """The gap #141 names. Pre-sign the model's only source is the screening labels the flags
    already came from, so a second critical finding in the prose was invented -- and pre-sign
    this prose is written to the RIS as the draft a radiologist reads first. Both replies carry
    it, so the one retry cannot rescue the draft and the template takes its place."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json(
        "A pneumothorax is present, with an acute rib fracture.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None
    assert len(seen) == 2, "one retry, then the template"
    assert "1 critical finding(s) the flags do not contain" in caplog.text
    # The module's logging discipline: a count, never the finding or the prose.
    assert "rib" not in caplog.text and "fracture" not in caplog.text


async def test_a_blank_conclusion_is_not_a_report(monkeypatch):
    """Whitespace gives the model nothing to have read the finding from, so it is the no-report case."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json(
        "A pneumothorax is present, with an acute rib fracture.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion=" \n ", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None
    assert len(seen) == 2


async def test_a_retry_that_drops_the_invented_finding_is_accepted(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    bad = _draft_json("A pneumothorax is present, with an acute rib fracture.", ["Urgent clinical correlation."])
    good = _draft_json("A pneumothorax is present on automated screening.", ["Urgent clinical correlation."])
    transport, seen = _responding_sequence([bad, good])
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is not None
    assert out.impression_text == "A pneumothorax is present on automated screening."
    assert len(seen) == 2


async def test_a_negated_critical_term_is_not_an_assertion(monkeypatch):
    """Same negation-aware scanner as the flag derivation: naming a finding only to rule it out
    states nothing, and rejecting it would cost the LLM draft for an accurate sentence."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present. No fracture is seen.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is not None


async def test_a_recommendation_naming_another_finding_is_not_scanned(monkeypatch):
    """The scanner reads "CT to rule out pulmonary embolism" as asserting the embolism, so scanning
    recommendations would reject ordinary next-step advice. impressionText is the finding line;
    this pins that the recommendations are deliberately left out of the #141 check."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present.",
        ["Urgent clinical correlation; consider CT to rule out pulmonary embolism."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is not None


async def test_a_flagged_finding_never_counts_as_unflagged(monkeypatch, caplog):
    """The check compares LABELS: a keyword whose label is flagged ("embolism" -> "pulmonary
    embolism") is the flag itself, not an extra finding."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    flags = [{"label": "pulmonary embolism", "severity": "critical"}]
    transport, seen = _responding(content=_draft_json(
        "Findings are consistent with a pulmonary embolism.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pulmonary embolism",
                                 critical_flags=flags, ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is not None
    assert len(seen) == 1
    assert "flags do not contain" not in caplog.text


async def test_with_a_report_the_draft_is_kept_and_counted_by_default(monkeypatch, caplog):
    """#141's open PI call. Here the keyword scan missed the report's "PTX" (no flag), but the model
    read it correctly. Rejecting would put the template's "No acute findings identified" in place
    of a correct draft, so unless the switch is on the draft rides and the case is counted."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json("Small apical pneumothorax."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Small apical PTX.", finding_labels=[],
                                 critical_flags=[], ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is not None
    assert out.impression_text == "Small apical pneumothorax."
    assert len(seen) == 1
    # The count goes back to the caller, which knows the study and logs it; this module, which is
    # never told the study, logs nothing about a draft it kept.
    assert out.unflagged_critical == 1
    assert "flags do not contain" not in caplog.text


async def test_with_a_report_the_switch_rejects_the_draft(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    monkeypatch.setenv(_REJECT_ENV, "1")
    transport, seen = _responding(content=_draft_json("Small apical pneumothorax."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Small apical PTX.", finding_labels=[],
                                 critical_flags=[], ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None
    assert len(seen) == 2


async def test_the_switch_accepts_only_the_documented_truthy_values(monkeypatch):
    """The same truthy set as IMPRESSION_LLM_ALLOW_INSECURE, so an operator's "0" or "false" never
    turns the reject on by being non-empty."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    for value in ("0", "false", "no", ""):
        monkeypatch.setenv(_REJECT_ENV, value)
        transport, _ = _responding(content=_draft_json("Small apical pneumothorax."))
        _install(monkeypatch, transport)
        out = await draft_impression(conclusion="Small apical PTX.", finding_labels=[],
                                     critical_flags=[], ehr_context={},
                                     critical_keywords=_CRITICAL_KEYWORDS)
        assert out is not None, value
    for value in ("1", "true", "TRUE", " yes "):
        monkeypatch.setenv(_REJECT_ENV, value)
        transport, _ = _responding(content=_draft_json("Small apical pneumothorax."))
        _install(monkeypatch, transport)
        out = await draft_impression(conclusion="Small apical PTX.", finding_labels=[],
                                     critical_flags=[], ehr_context={},
                                     critical_keywords=_CRITICAL_KEYWORDS)
        assert out is None, value


async def test_a_normal_post_sign_draft_is_untouched(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch)
    monkeypatch.setenv(_REJECT_ENV, "1")
    transport, _ = _responding(
        content=_draft_json("No acute cardiopulmonary abnormality.", recommendations=[]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Lungs are clear.", finding_labels=[],
                                 critical_flags=[], ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is not None
    assert out.unflagged_critical == 0
    assert "flags do not contain" not in caplog.text


@pytest.mark.parametrize("prose", [
    "Findings are suspicious for neoplasm.",          # the LABEL of the keyword "tumor"
    "Findings are consistent with acute infarction.",  # the label of "infarct", and a keyword since #178
    "Findings are suspicious for a tumor.",
    "Findings are consistent with an acute infarct.",
    "Findings are consistent with an acute haemorrhage.",  # the other spelling of "hemorrhage" (#178)
])
async def test_the_label_spelling_of_a_finding_is_caught_as_well_as_the_keyword(monkeypatch, prose):
    """The flag table maps a keyword to a label that does not always contain it. The prompt shows
    the model LABELS, so a draft names a finding by its label; scanning keywords alone let
    "neoplasm" through, and "infarction" until #178 made it a keyword as well."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json(prose))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels=[], critical_flags=[], ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None
    assert len(seen) == 2


async def test_with_a_report_a_label_spelling_is_counted_once(monkeypatch):
    """ "Mass lesion" matches both the keyword "mass" and its label: one finding, counted once."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json("Mass lesion with acute infarction."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="Space-occupying process with acute CVA.",
                                 finding_labels=[], critical_flags=[], ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is not None
    assert out.unflagged_critical == 2


async def test_every_unflagged_finding_is_counted(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present, with an acute rib fracture and a lung mass.",
        ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={},
                                 critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None
    assert "2 critical finding(s) the flags do not contain" in caplog.text


async def test_a_finding_behind_a_negative_about_something_else_counts_as_asserted(monkeypatch):
    """Same scanner as the flag derivation: "no mediastinal shift from the pneumothorax" says that the
    pneumothorax is there, so in a draft without its flag it is an extra finding."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json("Pleural effusion. No mediastinal shift from the pneumothorax."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels=[EFFUSION_LABEL], critical_flags=[],
                                 ehr_context={}, critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None


async def test_a_hedged_finding_counts_as_asserted(monkeypatch):
    """Same scanner as the flag derivation, where a hedge does not soften a finding: "possible
    pneumothorax" in a report raises the flag, so in a draft without one it is an extra finding."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json("Pleural effusion with possible pneumothorax."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels=[EFFUSION_LABEL], critical_flags=[],
                                 ehr_context={}, critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None


async def test_a_negative_the_scanner_does_not_recognise_is_refused_too(monkeypatch):
    """The known cost of reusing the conservative scanner: "No pneumothorax." is a negation it
    reads (accepted, above), "nothing to suggest" is one it does not, so this accurate sentence costs
    the LLM draft and the template takes its place. The safe direction, pinned so a change to it is
    deliberate. Measured on 74 saved pre-sign drafts of a local llama3.2:3b: none is refused."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json("Pleural effusion. Nothing to suggest pneumothorax."))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels=[EFFUSION_LABEL], critical_flags=[],
                                 ehr_context={}, critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None


async def test_without_a_report_a_finding_lifted_from_the_ehr_summary_is_refused(monkeypatch):
    """The prompt also carries the coded problem list, so "no report" does not mean "no other
    source". A critical finding named from that list is history, not a finding of this study, and
    in an impression it reads as one: refused, like an invented finding."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json(
        "Pleural effusion in a patient with pulmonary embolism."))
    _install(monkeypatch, transport)
    ehr = {"activeProblems": [{"code": "I26.99", "display": "Pulmonary embolism"}]}
    out = await draft_impression(conclusion="", finding_labels=[EFFUSION_LABEL], critical_flags=[],
                                 ehr_context=ehr, critical_keywords=_CRITICAL_KEYWORDS)
    assert out is None
    assert "Pulmonary embolism" in seen[0]["body"]["messages"][1]["content"], "the model was shown it"


async def test_without_the_keyword_table_the_check_cannot_run(monkeypatch):
    """Why handler.py passing the table has a test of its own: a caller that omits it gets the
    draft back unchecked, with no error."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present, with an acute rib fracture.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await draft_impression(conclusion="", finding_labels="Pneumothorax",
                                 critical_flags=CRITICAL_FLAGS, ehr_context={})
    assert out is not None and out.unflagged_critical == 0


# --- #141 through the real handler: payload in, impression out, only the model's HTTP faked -------

import handler as _handler  # noqa: E402

_PRE_SIGN = {
    "studyContext": {
        "schemaVersion": "1.0.0", "workflowId": "wf_141",
        "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc123", "modality": "DX",
                  "studyDescription": "CHEST (PA AND LAT)"},
        "patient": {"fhirPatientId": "Patient/1"}, "order": {"priority": "routine"},
        "meta": {"traceId": "trc_x", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
    },
    "aiFindings": {"findings": [{"toolId": "pneumothorax-detect", "status": "COMPLETE",
                                 "label": "Pneumothorax (screening p=0.91)"}]},
}
_TEMPLATE = ("Findings are consistent with pneumothorax. "
             "Urgent clinical correlation and appropriate follow-up recommended.")


async def test_pre_sign_the_handler_falls_back_to_the_template_on_an_invented_finding(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, seen = _responding(content=_draft_json(
        "A pneumothorax is present, with an acute rib fracture.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await _handler.handle("impression.generate", _PRE_SIGN)
    assert len(seen) == 2, "the model was asked, and asked once more"
    assert out["impressionText"] == _TEMPLATE
    assert out["criticalFlags"] == CRITICAL_FLAGS


async def test_pre_sign_the_handler_uses_a_draft_that_adds_no_finding(monkeypatch):
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json(
        "A pneumothorax is present on automated screening.", ["Urgent clinical correlation."]))
    _install(monkeypatch, transport)
    out = await _handler.handle("impression.generate", _PRE_SIGN)
    # Used, as a line for the radiologist to accept (#213).
    assert out["impressionText"] == "[[A pneumothorax is present on automated screening.]]"
    assert out["criticalFlags"] == CRITICAL_FLAGS


async def test_post_sign_the_handler_logs_a_kept_draft_with_the_study_and_no_prose(monkeypatch, caplog):
    """The PI's open call needs the cases, not just a number: the line names the workflow and the
    count, and never the finding or the prose."""
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(content=_draft_json("Small apical pneumothorax."))
    _install(monkeypatch, transport)
    payload = {"studyContext": _PRE_SIGN["studyContext"], "report": {"conclusion": "Small apical PTX."}}
    out = await _handler.handle("impression.generate", payload)
    assert out["impressionText"] == "Small apical pneumothorax."
    assert out["criticalFlags"] == [], "the draft never changes a flag"
    lines = [r.getMessage() for r in caplog.records if "#141" in r.getMessage()]
    assert len(lines) == 1
    assert "wf_141" in lines[0] and "asserts 1 critical finding(s)" in lines[0] and "kept" in lines[0]
    assert "apical" not in lines[0] and "pneumothorax" not in lines[0].lower()


async def test_post_sign_the_handler_logs_nothing_for_an_ordinary_draft(monkeypatch, caplog):
    _clear(monkeypatch)
    _configure(monkeypatch)
    transport, _ = _responding(
        content=_draft_json("No acute cardiopulmonary abnormality.", recommendations=[]))
    _install(monkeypatch, transport)
    payload = {"studyContext": _PRE_SIGN["studyContext"], "report": {"conclusion": "Lungs are clear."}}
    out = await _handler.handle("impression.generate", payload)
    assert out["impressionText"] == "No acute cardiopulmonary abnormality."
    assert [r for r in caplog.records if "#141" in r.getMessage()] == []

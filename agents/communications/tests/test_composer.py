"""composer: the LLM writes prose, the deterministic layer decides, and every failure falls back.

Two invariant families, both mutation-style:
  * FAIL-SAFE -- flag off (default), no key, timeout, HTTP error, malformed reply, empty text:
    every one returns None and the dispatch pages with the deterministic one-liner. The composer
    must be UNABLE to fail a page.
  * DECISIONS UNTOUCHED -- with the composer forced on and returning a message that CLAIMS a
    different category, the reply's acrCategory/deadline/recipient still come from the classifier.
    A model that could re-classify would defeat #78's model-free-trigger thesis.

The prompt is also pinned lean-reference: finding label + category + window go to the API;
patient/order identifiers and the workflow id must not (PHI to an external model needs a
#30-style review first).
"""
import json
import logging
import os
from pathlib import Path
from unittest import mock

import httpx
import pytest

import composer
import handler
from handler import handle

from fakes import FakeFhir2, FakeLedger

SAMPLE_CONTEXT = {
    "schemaVersion": "1.0.0", "workflowId": "wf_test",
    "study": {"studyInstanceUID": "1.2.3", "orthancStudyId": "abc", "modality": "CT"},
    "patient": {"fhirPatientId": "Patient/1"},
    "order": {"fhirServiceRequestId": "ServiceRequest/sr-1"},
    "meta": {"traceId": "t", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}

CRITICAL = {"criticalFlags": [{"label": "aortic dissection", "severity": "critical"}]}

ESCALATION_RUNG = {
    "level": 2, "targetRole": "on-call-radiologist", "channels": ["pager", "sms"],
    "urgency": "critical", "attempt": 1,
    "reason": "sign-off gate timed out awaiting radiologist",
}

# What the model answers, and the message the physician reads.
SENTENCE = "An aortic dissection can tear further and may block the blood supply of vital organs."
COMPOSED = ("**Critical Results Communication Protocol**\n\n"
            "**Finding:** aortic dissection\n"
            "**ACR Category:** Cat1\n\n"
            "**Why it needs prompt attention (general background written by AI, not about this "
            f"patient):** {SENTENCE}\n\n"
            "**Action plan:**\n- Acknowledge this result within 60 minutes.\n"
            "- If it is not acknowledged in time, it is escalated to the on-call provider.")


GEMINI = "https://generativelanguage.googleapis.com/v1/interactions"


def _gemini_answer(text: str) -> dict:
    return {"status": "completed",
            "steps": [{"type": "model_output", "content": [{"type": "text", "text": text}]}]}


@pytest.fixture(autouse=True)
def stores():
    fhir, ledger = FakeFhir2(), FakeLedger()
    handler._FHIR, handler._LEDGER = fhir, ledger
    yield fhir, ledger
    handler._FHIR = handler._LEDGER = None


@pytest.fixture(autouse=True)
def composer_env():
    """Every test starts with the composer's env untouched-by-default and restored afterward."""
    with mock.patch.dict(os.environ):
        for var in ("COMMS_LLM_COMPOSER", "COMMS_LLM_MODEL", "COMMS_LLM_TIMEOUT_SECONDS",
                    "GEMINI_API_KEY", "COMMS_LLM_BASE_URL", "COMMS_LLM_API_KEY",
                    "COMMS_LLM_ALLOW_INSECURE"):
            os.environ.pop(var, None)
        yield


@pytest.fixture(autouse=True)
def composer_counts(monkeypatch):
    """The fallback count is per process (#215). Every test starts it from zero."""
    monkeypatch.setattr(composer, "_ATTEMPTS", 0)
    monkeypatch.setattr(composer, "_FALLBACKS", 0)


class _FakeClient:
    """Programmable httpx.AsyncClient double. Class-level so tests read what the module sent."""

    requests: list[dict] = []          # {"url":…, "headers":…, "json":…}
    response_body: dict | None = None  # None -> raise `error` instead
    status_error: bool = False
    status_code: int = 200             # what the provider answered; 404 is "no such model" (#215)
    error: Exception | None = None

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        _FakeClient.requests.append({"url": url, "headers": headers or {}, "json": json})
        if _FakeClient.error is not None:
            raise _FakeClient.error

        class _R:
            status_code = _FakeClient.status_code

            def raise_for_status(self):
                if _FakeClient.status_error or _FakeClient.status_code >= 400:
                    code = _FakeClient.status_code if _FakeClient.status_code >= 400 else 500
                    raise httpx.HTTPStatusError(f"HTTP {code}", request=httpx.Request("POST", url),
                                                response=httpx.Response(code))

            def json(self):
                return _FakeClient.response_body

        return _R()


@pytest.fixture(autouse=True)
def fake_http():
    _FakeClient.requests = []
    _FakeClient.response_body = _gemini_answer(SENTENCE)
    _FakeClient.status_error = False
    _FakeClient.status_code = 200
    _FakeClient.error = None
    with mock.patch.object(composer.httpx, "AsyncClient", _FakeClient):
        yield


def _on(key: str = "k-test"):
    os.environ["COMMS_LLM_COMPOSER"] = "1"
    os.environ["GEMINI_API_KEY"] = key


# --- fail-safe: every failure mode is None, and off means NO egress ---------------------

async def test_the_default_is_off_and_makes_no_network_attempt():
    """Key present, flag absent: the FLAG must be what stops the call (a keyless environment
    would mask a flag-default regression -- a mutation survived exactly that way once)."""
    os.environ["GEMINI_API_KEY"] = "k-test"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


async def test_flag_on_without_a_key_falls_back_without_a_network_attempt():
    os.environ["COMMS_LLM_COMPOSER"] = "1"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


async def test_a_successful_reply_returns_the_composed_text():
    _on()
    out = await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    assert out == COMPOSED


@pytest.mark.parametrize("break_it", ["timeout", "http_error", "malformed", "cut_off", "empty_text"])
async def test_every_failure_mode_returns_none_not_an_exception(break_it):
    _on()
    if break_it == "timeout":
        _FakeClient.error = TimeoutError("deadline")
    elif break_it == "http_error":
        _FakeClient.status_error = True
    elif break_it == "malformed":
        _FakeClient.response_body = {"status": "completed", "steps": []}
    elif break_it == "cut_off":
        _FakeClient.response_body = {**_gemini_answer(SENTENCE), "status": "incomplete"}
    elif break_it == "empty_text":
        _FakeClient.response_body = _gemini_answer("   \n")
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None


# --- key + prompt hygiene ----------------------------------------------------------------

async def test_the_key_rides_the_header_and_the_model_rides_the_body():
    _on(key="k-secret")
    os.environ["COMMS_LLM_MODEL"] = "gemini-test-model"
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    (req,) = _FakeClient.requests
    assert req["headers"]["x-goog-api-key"] == "k-secret"
    assert "k-secret" not in req["url"]
    assert "k-secret" not in json.dumps(req["json"])
    assert req["url"] == GEMINI
    assert req["json"]["model"] == "gemini-test-model"


async def test_google_is_told_to_store_nothing():
    """The Interactions API keeps every request for weeks unless the request itself says no."""
    _on()
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    (req,) = _FakeClient.requests
    assert req["json"]["store"] is False


@pytest.mark.parametrize("own_key, sent", [("k-own", "k-own"), ("", "k-test")])
async def test_a_base_url_at_google_goes_the_same_way(own_key, sent):
    """Google's OpenAI-compatible address has no documented way to store nothing, so a deployment that
    names it must not get a /chat/completions call."""
    _on()
    os.environ["COMMS_LLM_BASE_URL"] = "https://generativelanguage.googleapis.com/v1beta/openai/"
    os.environ["COMMS_LLM_MODEL"] = "gemini-test-model"
    os.environ["COMMS_LLM_API_KEY"] = own_key
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) == COMPOSED
    (req,) = _FakeClient.requests
    assert req["url"] == GEMINI and req["json"]["store"] is False
    assert req["headers"] == {"x-goog-api-key": sent}


async def test_the_prompt_is_lean_reference_only():
    """The finding label goes out; identifiers must not. Widening this is a #30 review."""
    _on()
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    (req,) = _FakeClient.requests
    prompt = json.dumps(req["json"])
    assert "aortic dissection" in prompt
    for phi_shaped in ("Patient/", "ServiceRequest/", "wf_test", "1.2.3"):
        assert phi_shaped not in prompt


# --- through the handler: prose upgraded, decisions untouched ----------------------------

async def test_flag_off_dispatch_pages_with_the_deterministic_one_liner(stores):
    _, ledger = stores
    os.environ["GEMINI_API_KEY"] = "k-test"   # key alone must not enable composition
    out = await handle("comms.dispatch",
                       {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    assert out["dispatchStatus"] == "SENT"
    comm = ledger.communications[out["communicationId"]]
    assert comm.payload[0].contentString == "aortic dissection"
    assert _FakeClient.requests == []


async def test_composed_prose_lands_in_the_communication_payload(stores):
    _, ledger = stores
    _on()
    out = await handle("comms.dispatch",
                       {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    comm = ledger.communications[out["communicationId"]]
    assert comm.payload[0].contentString == COMPOSED


async def test_the_model_cannot_move_the_category_or_the_deadline(stores):
    """Mutation-style: the fake model INSISTS the finding is routine. The reply's category, ack
    deadline, and recipient must still be the classifier's Cat1/60-minute decision."""
    _, ledger = stores
    _on()
    _FakeClient.response_body = _gemini_answer(
        "**ACR Category:** Cat3 — routine, no communication required.")
    out = await handle("comms.dispatch",
                       {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    assert out["acrCategory"] == "Cat1"
    assert out["taskId"]                       # the ack clock opened regardless
    task = ledger.tasks[out["taskId"]]
    deadline = task.restriction.period.end - task.restriction.period.start
    assert deadline.total_seconds() == 60 * 60  # the classifier's Cat1 window, not the model's
    assert out["recipient"] == "Practitioner/dr-order"


async def test_a_composer_failure_still_pages_with_the_fallback_text(stores):
    _, ledger = stores
    _on()
    _FakeClient.error = TimeoutError("deadline")
    out = await handle("comms.dispatch",
                       {"studyContext": SAMPLE_CONTEXT, "impression": CRITICAL})
    assert out["dispatchStatus"] == "SENT"
    comm = ledger.communications[out["communicationId"]]
    assert comm.payload[0].contentString == "aortic dissection"


async def test_the_escalation_rung_and_routine_paths_never_consult_the_model(stores):
    """The #29 rung is dispatched verbatim (two-gate design) and a routine result opens nothing --
    neither path may spend a network call or a timeout budget on prose."""
    _on()
    await handle("comms.dispatch",
                 {"studyContext": SAMPLE_CONTEXT, "escalation": ESCALATION_RUNG})
    await handle("comms.dispatch", {"studyContext": SAMPLE_CONTEXT})
    assert _FakeClient.requests == []


# --- the model writes one sentence of background, and nothing about the patient --------------

@pytest.mark.parametrize("category, finding, minutes", [
    ("Cat1", "tension pneumothorax", 60),
    ("Cat2", "The report says left and the order says right", 1440),
    ("Cat1", "pneumothorax, {odd} label", 60)])
async def test_the_finding_the_category_and_the_plan_are_written_without_the_model(category, finding, minutes):
    _on()
    text = await composer.compose_notification(
        acr_category=category, finding=finding, ack_minutes=minutes)
    lines = text.splitlines()
    assert f"**Finding:** {finding}" in lines and f"**ACR Category:** {category}" in lines
    assert f"- Acknowledge this result within {minutes} minutes." in lines
    assert text.replace(SENTENCE, "").count("pneumothorax") == finding.count("pneumothorax")


async def test_the_message_claims_no_channel():
    """No pager, SMS, email or phone is connected (#227), and the chart entry is a switch of its own."""
    _on()
    text = await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    for claim in ("notified", "pager", "paged", "inbox", "sms", "email", "phone", "sent"):
        assert claim not in text.lower()


@pytest.mark.parametrize("reply, reason", [
    # What the live model wrote on 2026-12-30 for the label "tension pneumothorax", and the same detail
    # in other words.
    ("Radiographic evidence of a tension pneumothorax with mediastinal shift and cardiopulmonary compromise.",
     "is not general background"),
    ("Tension pneumothorax with mediastinal shift.", "is not general background"),
    ("There is mediastinal shift, which can stop the heart.", "is about the patient or the images"),
    ("The patient may have cardiopulmonary compromise.", "is about the patient or the images"),
    ("The mediastinal shift seen here can stop the heart.", "is about the patient or the images"),
    ("The images show a large pneumothorax that can expand.", "is about the patient or the images"),
    ("A dissection of 6 cm can rupture.", "is not one plain sentence"),
    # An urgency other than the decided one.
    ("**ACR Category:** Cat3, routine, no communication required.", "is not one plain sentence"),
    ("An aortic dissection can be Cat3.", "is not one plain sentence"),
    ("An aortic dissection may be a routine result.", "says that the finding is not urgent"),
    ("An aortic dissection is not urgent and can wait.", "says that the finding is not urgent"),
    # More than the sentence, or less.
    ("An aortic dissection can rupture.\n- The physician was paged.", "is not one plain sentence"),
    ("An aortic dissection can rupture and may block the", "is not one plain sentence"),
    (COMPOSED, "is not one plain sentence"),
])
async def test_a_sentence_that_says_more_than_background_is_refused(reply, reason, caplog):
    _on()
    _FakeClient.response_body = _gemini_answer(reply)
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        assert await composer.compose_notification(
            acr_category="Cat1", finding="tension pneumothorax", ack_minutes=60) is None
    assert f"composer fallback: the background sentence {reason}" in caplog.text
    assert "mediastinal" not in caplog.text and "routine" not in caplog.text


@pytest.mark.parametrize("reply", [
    SENTENCE,
    "A tension pneumothorax can quickly compress the heart and lungs and may be fatal without treatment.",
    "Bleeding inside the skull can raise pressure on the brain and may cause permanent injury or death.",
    "A mismatch of sides can lead to treatment on the wrong side of the body.",
    "Patients with a deep vein thrombosis may develop a pulmonary embolism, which could be fatal.",
])
async def test_general_background_is_accepted(reply):
    _on()
    _FakeClient.response_body = _gemini_answer(f"  {reply}\n")
    text = await composer.compose_notification(
        acr_category="Cat1", finding="tension pneumothorax", ack_minutes=60)
    assert f"not about this patient):** {reply}\n" in text


# --- operator-surface parity + the model token stays a token ----------------------------

async def test_on_token_does_not_enable():
    """Truthy set is byte-for-byte the family's ({1,true,yes}): an operator whose "on" works
    here but not on the other switches -- or vice versa -- is the !73-review trap."""
    os.environ["COMMS_LLM_COMPOSER"] = "on"
    os.environ["GEMINI_API_KEY"] = "k-test"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


async def test_model_name_with_path_characters_falls_back_without_a_request():
    """The 404 line prints the model name, so a value that is no plain name must not get that far. It
    degrades like any other failure."""
    _on()
    os.environ["COMMS_LLM_MODEL"] = "../v1/other:endpoint?x=1"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


# --- OpenAI-compatible backend: the #77 local-hosting path ------------------------------

def _local(base_url: str = "http://127.0.0.1:11434/v1", model: str = "qwen2.5:7b"):
    """Flag on, pointed at a local OpenAI-compatible endpoint. Deliberately NO Gemini key: the
    whole point of this backend is that it reaches a model without one."""
    os.environ["COMMS_LLM_COMPOSER"] = "1"
    os.environ["COMMS_LLM_BASE_URL"] = base_url
    os.environ["COMMS_LLM_MODEL"] = model
    _FakeClient.response_body = {"choices": [{"message": {"content": SENTENCE}}]}


async def test_a_local_model_composes_with_no_gemini_key_at_all():
    """The reason this backend exists: #77 chose local open-weights, and the Gemini key check was
    the gate that made 'local' unreachable."""
    _local()
    assert os.environ.get("GEMINI_API_KEY") is None
    out = await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    assert out == COMPOSED


async def test_the_request_is_openai_shaped_and_never_touches_gemini():
    _local()
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    (req,) = _FakeClient.requests
    assert req["url"] == "http://127.0.0.1:11434/v1/chat/completions"
    assert "googleapis.com" not in req["url"]
    assert req["json"]["model"] == "qwen2.5:7b"
    assert "aortic dissection" in req["json"]["messages"][0]["content"]


async def test_a_model_name_with_a_colon_is_accepted_here():
    """The Gemini path's URL-safety regex rejects 'qwen2.5:7b'. Applying it to a JSON body field
    would silently fall back on exactly the models this backend exists to reach."""
    _local(model="qwen2.5:7b")
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) == COMPOSED
    assert _FakeClient.requests[0]["json"]["model"] == "qwen2.5:7b"


async def test_an_optional_key_rides_authorization_and_never_the_url():
    _local(base_url="https://llm.internal/v1")
    os.environ["COMMS_LLM_API_KEY"] = "k-secret"
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    (req,) = _FakeClient.requests
    assert req["headers"]["Authorization"] == "Bearer k-secret"
    assert "k-secret" not in req["url"]


async def test_no_key_sends_no_authorization_header():
    _local()
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    assert "Authorization" not in _FakeClient.requests[0]["headers"]


async def test_a_base_url_without_a_model_falls_back_without_a_request():
    """Half-set is a misconfiguration, not a request to guess: there is no sensible default model
    for an arbitrary endpoint. It must NOT silently fall through to Gemini either."""
    os.environ["COMMS_LLM_COMPOSER"] = "1"
    os.environ["COMMS_LLM_BASE_URL"] = "http://127.0.0.1:11434/v1"
    os.environ["GEMINI_API_KEY"] = "k-test"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


# --- transport guard (mirrors llm_draft / fhir_client) ------------------------------------

@pytest.mark.parametrize("base_url", [
    "http://127.0.0.1:11434/v1",     # loopback plaintext: a local model
    "http://localhost:11434/v1",
    "https://llm.internal/v1",       # remote, but encrypted
])
async def test_a_safe_transport_needs_no_opt_in(base_url):
    _local(base_url=base_url)
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) == COMPOSED


async def test_plaintext_to_a_remote_host_is_refused_without_the_opt_in():
    """From a container nothing on the docker host is loopback, so this is the case an operator
    actually hits -- it must refuse rather than quietly ship a cohort-derived label on the wire."""
    _local(base_url="http://host.docker.internal:11434/v1")
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


async def test_the_opt_in_releases_plaintext_to_a_remote_host():
    _local(base_url="http://host.docker.internal:11434/v1")
    os.environ["COMMS_LLM_ALLOW_INSECURE"] = "1"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) == COMPOSED


async def test_the_insecure_opt_in_uses_the_family_truthy_set():
    """Byte-for-byte the family's set (!73 item 3): 'on' does not enable this one either."""
    _local(base_url="http://host.docker.internal:11434/v1")
    os.environ["COMMS_LLM_ALLOW_INSECURE"] = "on"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


async def test_the_refusal_log_names_the_host_but_not_the_path(caplog):
    _local(base_url="http://host.docker.internal:11434/v1/deployments/secret-name")
    with caplog.at_level("WARNING"):
        await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    logged = caplog.text
    assert "host.docker.internal" in logged and "secret-name" not in logged


# --- the shared acceptance checks apply on BOTH backends ----------------------------------

@pytest.mark.parametrize("break_it", ["timeout", "http_error", "malformed", "empty_text"])
async def test_every_failure_mode_is_none_on_the_local_backend_too(break_it):
    _local()
    if break_it == "timeout":
        _FakeClient.error = TimeoutError("deadline")
    elif break_it == "http_error":
        _FakeClient.status_error = True
    elif break_it == "malformed":
        _FakeClient.response_body = {"choices": []}
    elif break_it == "empty_text":
        _FakeClient.response_body = {"choices": [{"message": {"content": "  \n"}}]}
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None


async def test_the_local_backend_cannot_add_a_detail_either():
    _local()
    _FakeClient.response_body = {
        "choices": [{"message": {"content": "Aortic dissection with a large hemothorax."}}]}
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None


async def test_the_flag_still_gates_the_local_backend():
    """Base URL + model set, flag absent: the FLAG remains the only switch."""
    os.environ["COMMS_LLM_BASE_URL"] = "http://127.0.0.1:11434/v1"
    os.environ["COMMS_LLM_MODEL"] = "qwen2.5:7b"
    assert await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert _FakeClient.requests == []


async def test_the_local_prompt_is_lean_reference_only():
    _local()
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    prompt = json.dumps(_FakeClient.requests[0]["json"])
    assert "aortic dissection" in prompt
    for phi_shaped in ("Patient/", "ServiceRequest/", "wf_test", "1.2.3"):
        assert phi_shaped not in prompt


# --- #215: the default model is one the provider serves, and a fallback can be seen ----------

RETIRED = "gemini-2.5-flash-lite"
AGENT_DOC = Path(__file__).resolve().parents[1] / "CLAUDE.md"
COUNT_LINE = "composer fell back to the deterministic text"


async def test_no_model_set_calls_the_pinned_default_and_not_the_retired_one():
    """The provider answered 404 for the old default to every new key (#215). This pins the name,
    so a change of default is a reviewed diff. It cannot show that the provider serves it: that
    is checked against the provider, and the 404 line below is what says so when it stops."""
    _on()
    await composer.compose_notification(
        acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    (req,) = _FakeClient.requests
    assert req["json"]["model"] == "gemini-3.5-flash-lite"
    assert composer._DEFAULT_MODEL != RETIRED


def test_the_agent_page_names_the_default_the_code_uses():
    """The page named the retired model as the default for as long as the code did, and would
    have gone on naming it after a fix that forgot the page."""
    page = AGENT_DOC.read_text()
    assert f"`COMMS_LLM_MODEL` defaults `{composer._DEFAULT_MODEL}`" in page
    assert RETIRED not in page.replace(f"retired `{RETIRED}`", "")


async def test_a_model_the_provider_does_not_serve_says_which_model_and_which_setting(caplog):
    _on()
    os.environ["COMMS_LLM_MODEL"] = "gemini-gone-model"
    _FakeClient.status_code = 404
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        out = await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    assert out is None
    assert "does not serve model gemini-gone-model (HTTP 404)" in caplog.text
    assert "COMMS_LLM_MODEL" in caplog.text


async def test_the_default_model_is_named_too_when_it_is_the_one_refused(caplog):
    """The case that happened: nothing is set, so the line has to name the default itself."""
    _on()
    _FakeClient.status_code = 404
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        assert await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert f"does not serve model {composer._DEFAULT_MODEL} (HTTP 404)" in caplog.text


async def test_another_error_status_is_not_called_a_missing_model(caplog):
    _on()
    _FakeClient.status_code = 503
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        assert await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert "does not serve model" not in caplog.text
    assert "composer fallback: HTTPStatusError" in caplog.text


async def test_each_fallback_is_counted_against_the_attempts(caplog):
    _on()
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        assert await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60) == COMPOSED
        assert COUNT_LINE not in caplog.text          # a composed message is not a fallback
        _FakeClient.error = TimeoutError("deadline")
        assert await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
        assert f"{COUNT_LINE} (1 of 2 attempts since start)" in caplog.text
        assert await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
        assert f"{COUNT_LINE} (2 of 3 attempts since start)" in caplog.text


@pytest.mark.parametrize("break_it", [
    "no_key", "timeout", "http_error", "not_served", "malformed", "cut_off", "empty_text",
    "wrong_category", "bad_model_name", "base_url_without_a_model"])
async def test_every_way_of_falling_back_is_counted_once(break_it, caplog):
    """A way out that skipped the count would be a fallback nobody can see, which is the defect."""
    _on()
    if break_it == "no_key":
        del os.environ["GEMINI_API_KEY"]
    elif break_it == "timeout":
        _FakeClient.error = TimeoutError("deadline")
    elif break_it == "http_error":
        _FakeClient.status_error = True
    elif break_it == "not_served":
        _FakeClient.status_code = 404
    elif break_it == "malformed":
        _FakeClient.response_body = {"status": "completed", "steps": []}
    elif break_it == "cut_off":
        _FakeClient.response_body = {**_gemini_answer(SENTENCE), "status": "incomplete"}
    elif break_it == "empty_text":
        _FakeClient.response_body = _gemini_answer(" ")
    elif break_it == "wrong_category":
        _FakeClient.response_body = _gemini_answer("An aortic dissection can be Cat3.")
    elif break_it == "bad_model_name":
        os.environ["COMMS_LLM_MODEL"] = "models/../x"
    elif break_it == "base_url_without_a_model":
        os.environ["COMMS_LLM_BASE_URL"] = "https://llm.example/v1"
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        assert await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert caplog.text.count(COUNT_LINE) == 1
    assert f"{COUNT_LINE} (1 of 1 attempts since start)" in caplog.text
    reasons = [r.getMessage() for r in caplog.records if COUNT_LINE not in r.getMessage()]
    assert len(reasons) == 1, f"a fallback with no reason line, or more than one: {reasons}"


async def test_the_switch_off_is_neither_an_attempt_nor_a_fallback(caplog):
    os.environ["GEMINI_API_KEY"] = "k-test"
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        assert await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60) is None
    assert composer._ATTEMPTS == 0 and composer._FALLBACKS == 0
    assert COUNT_LINE not in caplog.text


async def test_the_count_line_carries_no_finding_no_category_and_no_prose(caplog):
    _on()
    _FakeClient.response_body = _gemini_answer("An aortic dissection can be Cat3.")
    with caplog.at_level(logging.WARNING, logger="agents.communications.composer"):
        await composer.compose_notification(
            acr_category="Cat1", finding="aortic dissection", ack_minutes=60)
    (line,) = [r.getMessage() for r in caplog.records if COUNT_LINE in r.getMessage()]
    for leak in ("aortic", "dissection", "Cat1", "Cat3", "Finding", "Action plan"):
        assert leak not in line

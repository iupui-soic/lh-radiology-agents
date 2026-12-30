"""Optional LLM prose for the physician-facing notification (CritCom protocol format).

The deterministic layer stays authoritative for everything that pages: WHO is notified, the ACR
category, the ack deadline, and escalation are classifier/rule decisions (the #78 thesis -- the
safety trigger must be auditable without a model). This module upgrades exactly ONE string: the
Communication payload text a physician reads. It writes the finding, the category and the action
plan itself. The model writes one sentence of general background, which is marked as that and is
refused when it speaks of the patient (_why_refused).

Fail-safe by construction: flag off (the default), no key, timeout, transport error, HTTP error,
or an empty/malformed reply all return None, and the caller falls back to the deterministic
one-line summary. Paging never waits on and never fails because of the LLM -- the composer gets
one bounded attempt (COMMS_LLM_TIMEOUT_SECONDS, default 5) inside a dispatch that was going to
send either way.

Lean-reference prompt (golden rule 2 applied to an EXTERNAL model): the prompt carries the finding
label and nothing else -- never the report narrative, never patient or order identifiers. Widening
it to the narrative would send PHI to an external API and needs a #30-style review first.

TWO BACKENDS, one behaviour. Setting COMMS_LLM_BASE_URL points the composer at any
OpenAI-compatible /chat/completions endpoint (a locally hosted open-weights model, vLLM, ollama);
leaving it unset asks the Gemini API, through radagent_common.gemini, which tells it to store nothing
(`store: false`). A base URL that names Google's own host goes the same way. The #77 hosting decision --
local open-weights on the demo host, no third-party cloud -- could not be honoured while this
module could only reach Google, and the finding label it sends is
cohort-derived, so "off" was the only DUA-safe setting. Now "local" is a setting too.

Keys come from the operator's environment only (compose passes ${...:-} through), never a file.
GEMINI_API_KEY rides the x-goog-api-key header and COMMS_LLM_API_KEY (optional -- a local model
usually wants none) rides Authorization, so no URL or log line ever carries either. With a base URL at
Google, COMMS_LLM_API_KEY is the Gemini key, and GEMINI_API_KEY is used when it is unset.
"""
from __future__ import annotations

import logging
import os
import re
from urllib.parse import urlparse

import httpx

from radagent_common import gemini

_log = logging.getLogger("agents.communications.composer")

# A PINNED name, on purpose, and not the provider's `gemini-flash-lite-latest` alias: the alias
# moves to another model with no change here, and the wording of a critical-result notification
# should change only through a reviewed change. The price is that a pinned name retires. The last
# one did (#215): the provider answered 404 to every new key while its model list still showed the
# name, and a stack that set no model composed nothing. So a retirement is made loud below (the
# 404 line names the model and the setting) and every fallback is counted. When this one retires,
# the provider's 404 message names the successor. A lite model, because this is one short
# rewrite inside a page that is waiting for it: measured on the demo host on 2026-12-19, this
# one answered in under a second and a thinking model sat on the 5 s limit.
_DEFAULT_MODEL = "gemini-3.5-flash-lite"
# Byte-for-byte the family truthy set (FHIR2_ALLOW_INSECURE_WRITE / EHR_INBOX_WRITE_ENABLED /
# IMPRESSION_LLM_ALLOW_INSECURE): two switches with different token sets is an operator trap
# (!73 review, item 3) -- "on" deliberately does NOT enable this one either.
_TRUTHY = {"1", "true", "yes"}

# On the GEMINI path a COMMS_LLM_MODEL that is no plain model name is refused before a request: the
# 404 line below prints the name, so it must be safe to print. The OpenAI-compatible path
# deliberately does NOT apply this: the real names there carry characters this pattern rejects
# ("qwen2.5:7b" -- a colon), so enforcing it would silently fall back on exactly the models this
# backend exists to reach.
_MODEL_TOKEN = re.compile(r"^[A-Za-z0-9._-]+$")

# How often the composer was asked and how often the deterministic text went out instead (#215).
# The fallback is safe by design, which is exactly why it needs a number: on the hosted stack the
# composer fell back on every dispatch for months (a certificate failure, #189) and looked like a
# composer that works. The same lesson as impression-generation's counter (#103). Since process
# start, so a restart resets both.
_ATTEMPTS = 0
_FALLBACKS = 0

# Same host set and same reasoning as impression-generation's llm_draft (#77): from a CONTAINER
# nothing on the docker host is loopback, so a local model reached as host.docker.internal or by
# compose service name is plaintext-remote and needs the explicit opt-in below.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# What the physician reads. This module writes all of it but one sentence, so the finding is the label
# word for word, and the action plan says only what is true for every recipient. It names no channel: no
# pager is connected, and the chart entry is a setting of its own.
_MESSAGE = """**Critical Results Communication Protocol**

**Finding:** {finding}
**ACR Category:** {category}

**Why it needs prompt attention (general background written by AI, not about this patient):** {background}

**Action plan:**
- Acknowledge this result within {ack_minutes} minutes.
- If it is not acknowledged in time, it is escalated to the on-call provider."""

# What the model writes: the background sentence. It gets the label and nothing else. When it wrote the
# whole message it restated "tension pneumothorax" as one "with mediastinal shift and cardiopulmonary
# compromise", which nobody had reported, and that prompt already told it not to invent anything.
_PROMPT = """You help a radiology service tell a physician about an important result.

Below is the label of one finding. Write one sentence, at most 25 words, on why a finding of this kind
needs prompt attention in general. Say what it can or may lead to. The sentence is printed next to the
finding as general background.

You know nothing about the patient or the images, so do not write about them. Do not say how large or
how severe this finding is, where it is, or what else was seen. Use no number, no category and no
instruction. Output only the sentence, with a full stop at the end, no heading and no markdown.

Finding label: {finding}"""

# The checks on that sentence. A refused one costs the prose and never the page, so they are strict.
_ONE_PLAIN_SENTENCE = re.compile(r"[A-Z][^\n*#\d]{10,300}\.")
# What happens in general. "Tension pneumothorax with mediastinal shift." has no such word: it describes
# a finding, and the only finding the message may describe is the label.
_IN_GENERAL = re.compile(r"\b(?:can|may|could|might)\b", re.I)
_ABOUT_THE_PATIENT = re.compile(
    r"\b(?:(?:this|the|your|our)\s+(?:patient|case|study|scan|image|imaging|exam|radiograph|report)|"
    r"evidence\s+of|consistent\s+with|there\s+(?:is|are|was|were)|shows?|showed|shown|demonstrat\w+|"
    r"reveal\w*|seen|noted|identified|detected|observed)", re.I)
_NOT_URGENT = re.compile(
    r"\b(?:routine|benign|incidental|harmless|non-?urgent|not\s+(?:urgent|serious|dangerous|critical)|"
    r"no\s+(?:urgen\w+|immediate|action|communication|concern))\b", re.I)


def _enabled() -> bool:
    return os.environ.get("COMMS_LLM_COMPOSER", "").strip().lower() in _TRUTHY


def _why_refused(sentence: str) -> str | None:
    """What is wrong with the background sentence, in words that are safe to log, or None.

    Two things must not reach the physician: a detail of the patient that nobody reported, and an
    urgency other than the one the classifier decided (the #77 precedent: prose that contradicts the
    decision is rejected). A digit is refused with the shape, so no ACR category and no measurement
    gets through."""
    if not _ONE_PLAIN_SENTENCE.fullmatch(sentence):
        return "is not one plain sentence"
    if not _IN_GENERAL.search(sentence):
        return "is not general background"
    if _ABOUT_THE_PATIENT.search(sentence):
        return "is about the patient or the images"
    if _NOT_URGENT.search(sentence):
        return "says that the finding is not urgent"
    return None


def _timeout_seconds() -> float:
    try:
        return float(os.environ.get("COMMS_LLM_TIMEOUT_SECONDS", "5"))
    except ValueError:
        return 5.0


def _egress_transport_is_secure(base_url: str) -> bool:
    """May we POST the finding label to this base URL?

    Mirrors llm_draft's guard (#77) and fhir_client's write guard before it, deliberately as a
    third local copy rather than a shared helper -- same precedent as the truthy set above. What
    goes out here is narrower than the impression module's (a finding label, no narrative, no
    identifiers), but a cohort-derived label on the wire is still a DUA exposure. `https` is fine,
    so is a genuine loopback target; plaintext to anything else needs the operator to accept the
    risk, which on a single demo host (docker bridge, never leaves the machine) is a real answer
    rather than a rubber stamp."""
    parsed = urlparse(base_url)
    if parsed.scheme == "https" or (parsed.hostname or "").lower() in _LOOPBACK_HOSTS:
        return True
    return os.environ.get("COMMS_LLM_ALLOW_INSECURE", "").strip().lower() in _TRUTHY


def _openai_compatible_target() -> tuple[str, str, str] | None:
    """(base_url, model, api_key) for the OpenAI-compatible backend, or None to use Gemini.

    Base URL unset -> Gemini, silently: that is the default and the pre-existing behaviour.
    Base URL set without a model is a misconfiguration, not a request to guess -- there is no
    sensible default model for an arbitrary endpoint, so warn and fall back (same half-set rule
    as IMPRESSION_LLM_BASE_URL/MODEL)."""
    base_url = os.environ.get("COMMS_LLM_BASE_URL", "").strip()
    if not base_url:
        return None
    model = os.environ.get("COMMS_LLM_MODEL", "").strip()
    if not model:
        _log.warning("composer fallback: COMMS_LLM_BASE_URL is set but COMMS_LLM_MODEL is not")
        return None
    if not _egress_transport_is_secure(base_url):
        # Host only -- the path may name a deployment, and the refusal must not echo it back.
        _log.warning("composer fallback: refusing plaintext egress to remote host %r; set "
                     "COMMS_LLM_ALLOW_INSECURE to accept the risk", urlparse(base_url).hostname)
        return None
    return base_url, model, os.environ.get("COMMS_LLM_API_KEY", "").strip()


async def _compose_openai_compatible(target: tuple[str, str, str], prompt: str) -> str | None:
    base_url, model, api_key = target
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with httpx.AsyncClient(timeout=_timeout_seconds()) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers=headers,
            json={
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            },
        )
        resp.raise_for_status()
        body = resp.json()
    return body["choices"][0]["message"]["content"]


async def _compose_gemini(prompt: str, key: str = "") -> str | None:
    key = key or os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        # Flag on with no key is a config gap, but the dispatch must still page: fall back loudly.
        _log.warning("COMMS_LLM_COMPOSER is on but GEMINI_API_KEY is unset; using fallback text")
        return None
    model = os.environ.get("COMMS_LLM_MODEL", "").strip() or _DEFAULT_MODEL
    if not _MODEL_TOKEN.fullmatch(model):
        _log.warning("composer fallback: COMMS_LLM_MODEL is not a plain model name; ignoring it")
        return None
    try:
        return await gemini.generate(model=model, prompt=prompt, api_key=key, timeout=_timeout_seconds())
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        # The host and the route are fixed, so a 404 here is about the model: a typo, or a name the
        # provider has retired (#215). Say which model and which setting, instead of the generic
        # line. `model` passed _MODEL_TOKEN, so it is safe to print. The provider's own message is
        # not logged: it is remote text.
        _log.warning(
            "composer fallback: the provider does not serve model %s (HTTP 404); set "
            "COMMS_LLM_MODEL to a model it serves", model)
        return None


def _note_fallback() -> None:
    """Count a fallback and say so (#215). Counts only: no prose, no finding, no category."""
    global _FALLBACKS
    _FALLBACKS += 1
    _log.warning(
        "composer fell back to the deterministic text (%d of %d attempts since start)",
        _FALLBACKS, _ATTEMPTS)


async def compose_notification(*, acr_category: str, finding: str,
                               ack_minutes: int | None) -> str | None:
    """The physician-facing notification text, or None meaning "use the deterministic fallback".

    None is the answer to EVERY failure mode -- this function must never raise into a dispatch.
    The backend choice changes only WHERE the prose comes from: the flag, the lean-reference
    prompt, and every acceptance check below are identical on both paths.

    An attempt is a call made with the switch on. Off is not an attempt and not a fallback."""
    if not _enabled():
        return None
    global _ATTEMPTS
    _ATTEMPTS += 1
    text = await _compose(acr_category=acr_category, finding=finding, ack_minutes=ack_minutes)
    if text is None:
        _note_fallback()
    return text


async def _compose(*, acr_category: str, finding: str, ack_minutes: int | None) -> str | None:
    """One attempt. A path that returns None logs its own reason first, here or in the backend
    that decided it, so the count line that follows always has a reason line above it."""
    prompt = _PROMPT.format(finding=finding)
    try:
        target = _openai_compatible_target()
        if target is not None and gemini.is_gemini(target[0]):
            composed = await _compose_gemini(prompt, key=target[2])
        elif target is not None:
            composed = await _compose_openai_compatible(target, prompt)
        elif os.environ.get("COMMS_LLM_BASE_URL", "").strip():
            return None  # base URL set but unusable: _openai_compatible_target already warned.
        else:
            composed = await _compose_gemini(prompt)
        if composed is None:
            return None
        background = composed.strip()
        if not background:
            _log.warning("composer fallback: the model returned no text")
            return None
        refused = _why_refused(background)
        if refused:
            # Content-free by design: the reason, never the model's prose.
            _log.warning("composer fallback: the background sentence %s", refused)
            return None
        return _MESSAGE.format(finding=finding, category=acr_category, background=background,
                               ack_minutes=ack_minutes if ack_minutes is not None else 60)
    except Exception as exc:  # noqa: BLE001 -- any failure means "fall back", never "fail the page"
        # Exception type + message only; keys live in headers, never in a URL or str(exc).
        _log.warning("composer fallback: %s: %s", type(exc).__name__, exc)
        return None

"""Shared client for decision models (#142): ask one choose-among-options question, get a
probability per option back, or None.

A decision model (Mammoth-1, Microsoft-Decision-1.1, MANTA-27B; facts in
`docs/decision-models.md`) does not generate text. It is given a case and a fixed table of
options and returns a probability for every option in one forward pass. All three accept the
same request shape (Baseten and Microsoft both name the endpoint `systemone`):

    {"model": "...", "state": "<the case>",
     "questions": {"decision": {"type": "choice", "instructions": "<the question>",
                                "criteria": {"<option id>": "<one-line purpose>", ...}}}}

so one client serves any of them. The spikes that use it (#143-#146) each own their question,
their option table and their abstain threshold; this module owns the transport and the
discipline, which is the same as the impression LLM's (`agents/impression-generation/llm_draft.py`):

* **Off unless configured, per caller.** A caller passes its own env prefix (for example
  `EHR`), and the client reads `<PREFIX>_DECISION_URL` and `<PREFIX>_DECISION_MODEL`. Neither
  set is the default and means off. One without the other is a misconfiguration: warned once,
  treated as off.
* **Never raises.** Every failure (config, transport, timeout, HTTP status, a malformed or
  out-of-table answer) returns None, so the caller keeps its deterministic path. Nothing here
  may be the reason a study stalls.
* **Only the caller's ids come back.** An answer naming an option the caller did not offer is
  rejected whole, never filtered: an endpoint answering a different question is a failure, not a
  partial answer. Options the answer leaves out count as probability 0, and the result always
  carries every offered id.
* **No clinical text in logs.** Logs carry the prefix, counts, the caller's own option ids and
  probabilities, and exception type names. Never the state, the question, or an exception's
  message (an HTTP error's message embeds the URL).
* **Transport guard.** Plaintext `http` to a non-loopback host is refused unless
  `<PREFIX>_DECISION_ALLOW_INSECURE` is set, exactly as `llm_draft` refuses it: the request body
  can carry report text, which is MIMIC data under the PhysioNet DUA (run-book 3a decides which
  hosts may receive it at all; this guard only refuses the unencrypted wire).
* **Or one endpoint for one call (#221).** A caller that acts for a signed-in user passes that
  user's own address and key as an `Endpoint`. The environment is then not read at all, so a
  refused endpoint never falls back to the deployment's model or key. The rules are stricter,
  because the values are a user's: https only, with no loopback exception and no waiver, and a key
  is required. The key is in no log line and not in the object's `repr()`.

  The caller also passes `allowed_hosts`, the host name endings this deployment may call. A user
  typed the address, so without that list a service would call whatever a user names, another
  service on its own network included. With no list nothing is sent. The list reads the way the
  RIS module reads its setting `radiology.modelAccountAllowedHosts`, so one value serves both.
  The list says which hosts may be called. It does not say which may receive cohort text: run-book
  3a decides that, as for the transport guard above, and Modal is not authorized for it (#221).

  The server at that address is the user's too, so what it sends back is bounded: the whole call
  ends at the timeout, and an answer over `MAX_ENDPOINT_ANSWER_BYTES` or a compressed one is
  refused without reading the rest. The timeout is at most `MAX_ENDPOINT_TIMEOUT_SECONDS`,
  whatever the endpoint asks for.

Not called from `orchestrator/workflow.py` (golden rule 5: it is I/O) and imports nothing from
`a2a` (golden rule 4), so agent handlers that use it stay pure.

The response nesting (`answers.<question>.probabilities`) is what the vendors' documentation and
examples show as far as they show it (Baseten's model card, Microsoft's Learn page and SDK
sample, MANTA's card). Confirm it against a live endpoint before a spike relies on it; any other
shape returns None here rather than a guess.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

_log = logging.getLogger("radagent_common.decision_client")

QUESTION_NAME = "decision"   # the one question this client asks, as the request and answer key it
MAX_OPTIONS = 255            # Baseten documents 1 to 255 options for a choice question
DEFAULT_TIMEOUT_SECONDS = 10.0
# The longest a per-call endpoint may hold a call. Its own `timeout_seconds` can shorten the call
# and never lengthen it, so the deadline holds even when a caller fills that field from what a user
# saved. Raise it here, and nowhere else, if a real model needs longer.
MAX_ENDPOINT_TIMEOUT_SECONDS = DEFAULT_TIMEOUT_SECONDS
# The most that is read of a per-call endpoint's answer, the same as the RIS module reads
# (`RadiologyModelServerCheck.MAX_ANSWER_BYTES`). An answer over all 255 options is well under it.
MAX_ENDPOINT_ANSWER_BYTES = 65536
SUM_TOLERANCE = 0.02         # probabilities must sum to 1 within this, after missing ids count as 0

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_TRUTHY = {"1", "true", "yes"}
_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

# How the API key is sent, per vendor. Baseten: "Authorization: Api-Key <key>". Microsoft
# Foundry: an "api-key" header. Anything OpenAI-style, and the default: a bearer token.
_AUTH_SCHEMES = {
    "bearer": lambda key: {"Authorization": f"Bearer {key}"},
    "baseten": lambda key: {"Authorization": f"Api-Key {key}"},
    "azure": lambda key: {"api-key": key},
}

_warned: set[tuple[str, str]] = set()


def _env(prefix: str, name: str) -> str:
    return os.environ.get(f"{prefix}_DECISION_{name}", "").strip()


def _warn_once(prefix: str, key: str, message: str, *args) -> None:
    if (prefix, key) not in _warned:
        _warned.add((prefix, key))
        _log.warning(message, *args)


def _is_plaintext_remote(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme != "https" and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS


def _timeout_seconds(prefix: str) -> float:
    raw = _env(prefix, "TIMEOUT_SECONDS")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not math.isfinite(value) or value <= 0:
        _warn_once(prefix, "timeout", "%s_DECISION_TIMEOUT_SECONDS=%r is not a positive number; "
                   "using the %.0fs default", prefix, raw, DEFAULT_TIMEOUT_SECONDS)
        return DEFAULT_TIMEOUT_SECONDS
    return value


def configured(prefix: str) -> tuple[str, str, dict[str, str], float] | None:
    """(url, model, auth headers, timeout) for this caller, or None when the client is off.

    Every way of being misconfigured is a warning (once per prefix and problem) and off, never
    an exception: this sits beside a deterministic path that must keep working on a config typo.
    """
    if not isinstance(prefix, str) or not _PREFIX_RE.match(prefix):
        _log.warning("decision client called with an invalid env prefix; treated as off")
        return None
    url, model = _env(prefix, "URL"), _env(prefix, "MODEL")
    if not url and not model:
        return None  # the default: off, silently
    if bool(url) != bool(model):
        _warn_once(prefix, "half", "%s_DECISION_URL and %s_DECISION_MODEL must both be set; "
                   "decision client off", prefix, prefix)
        return None
    if urlparse(url).scheme not in ("http", "https"):
        _warn_once(prefix, "scheme", "%s_DECISION_URL is not an http(s) URL; decision client off",
                   prefix)
        return None
    if _is_plaintext_remote(url) and _env(prefix, "ALLOW_INSECURE").lower() not in _TRUTHY:
        _warn_once(prefix, "plaintext", "%s_DECISION_URL is plaintext http to a non-loopback host; "
                   "refused (set %s_DECISION_ALLOW_INSECURE only for a trusted internal hop)",
                   prefix, prefix)
        return None
    scheme = (_env(prefix, "AUTH_SCHEME") or "bearer").lower()
    if scheme not in _AUTH_SCHEMES:
        _warn_once(prefix, "auth", "%s_DECISION_AUTH_SCHEME must be one of %s; decision client off",
                   prefix, sorted(_AUTH_SCHEMES))
        return None
    key = _env(prefix, "API_KEY")
    headers = _AUTH_SCHEMES[scheme](key) if key else {}
    return url, model, headers, _timeout_seconds(prefix)


@dataclass(frozen=True)
class Endpoint:
    """One model endpoint, handed to `choose()` for a single call in place of the environment (#221).

    This is how a signed-in user's own model is called. The address and the key are that user's,
    read for the one request, and never the deployment's. `repr()` leaves the key out, so an
    Endpoint that reaches a log line or a traceback does not carry it.

    It may hold what a user saved, so nothing in it is trusted. Which hosts may be called is the
    deployment's rule, and it goes to `choose()` beside this, as `allowed_hosts`. `timeout_seconds`
    can shorten the call and never lengthen it: a value over `MAX_ENDPOINT_TIMEOUT_SECONDS` is cut
    to that, because a longer wait would let the user's server hold the call.
    """
    url: str
    model: str
    api_key: str = field(repr=False)
    auth_scheme: str = "bearer"
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


_HOST_ENDING_RE = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
# A plain host name: labels of letters, digits and hyphens, with one dot between them. urllib and
# httpx both let much more through in a host ("%", "_", "$", "~" and others). Java's URI, which
# the RIS module reads an address with, does not.
_HOST_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
_HOST_NAME_RE = re.compile(rf"{_HOST_LABEL}(\.{_HOST_LABEL})*")


def host_endings(allowed_hosts) -> tuple[str, ...]:
    """The host name endings a per-call endpoint may be on, from a setting's text or a list.

    Read the way the RIS module reads `radiology.modelAccountAllowedHosts` (its `hostEndings`):
    entries are split at commas and white space, lower-cased, and lose a leading "*." or ".". An
    entry that is not a plain host name is dropped, because it would match more than its writer
    meant. Nothing usable gives an empty tuple, and then no per-call endpoint is called.
    """
    if isinstance(allowed_hosts, str):
        entries = re.split(r"[,\s]+", allowed_hosts)
    elif isinstance(allowed_hosts, Iterable) and not isinstance(allowed_hosts, (bytes, Mapping)):
        entries = [entry for entry in allowed_hosts if isinstance(entry, str)]
    else:
        entries = []
    endings = []
    for entry in entries:
        ending = entry.strip().lower()
        if ending.startswith("*."):
            ending = ending[2:]
        ending = ending.lstrip(".")
        if _HOST_ENDING_RE.fullmatch(ending) and ending not in endings:
            endings.append(ending)
    return tuple(endings)


def _host_allowed(host: str, endings: tuple[str, ...]) -> bool:
    """A host is allowed when it is an entry, or ends in a dot and an entry. So "modal.example"
    allows "novak.modal.example" and not "evilmodal.example"."""
    lower = host.lower()
    return any(lower == ending or lower.endswith("." + ending) for ending in endings)


def _plain_https_host(url: str) -> str | None:
    """The host of a plain https address, or None when the address is anything else.

    Plain means what the RIS module accepts when a user saves one: printable ASCII with no space,
    https, a host, and no user name, password or "#" part. A backslash is refused too, and so is
    an address whose host httpx reads differently from urllib: httpx makes the call, and the host
    that is checked against the list must be the host that is called.

    The host itself must be a plain host name. "evil.test%40x.modal.example" ends in an allowed
    entry and reads like another host, so it is refused before the list is looked at.
    """
    if any(not ("!" <= char <= "~") for char in url) or "\\" in url or "#" in url:
        return None
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        parsed.port                                   # raises on a port that is not a number
        called = httpx.URL(url).host
    except Exception:  # noqa: BLE001 - whatever cannot be parsed is not a plain address
        return None
    if parsed.scheme != "https" or not host or "@" in parsed.netloc:
        return None
    if not _HOST_NAME_RE.fullmatch(host):
        return None
    return host if called.lower() == host.lower() else None


def _endpoint_timeout(prefix: str, raw) -> float:
    """The deadline for a call to a per-call endpoint: its `timeout_seconds` when that is a
    positive number, and never more than MAX_ENDPOINT_TIMEOUT_SECONDS."""
    if (isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw != raw or raw <= 0
            or raw == math.inf):
        return min(DEFAULT_TIMEOUT_SECONDS, MAX_ENDPOINT_TIMEOUT_SECONDS)
    if raw > MAX_ENDPOINT_TIMEOUT_SECONDS:
        _warn_once(prefix, "endpoint-timeout", "decision %s: the per-call timeout is over the "
                   "%.0fs limit; the limit is used", prefix, MAX_ENDPOINT_TIMEOUT_SECONDS)
        return MAX_ENDPOINT_TIMEOUT_SECONDS
    return float(raw)


def _from_endpoint(prefix: str, endpoint,
                   allowed_hosts=None) -> tuple[str, str, dict[str, str], float] | None:
    """(url, model, auth headers, timeout) for a per-call endpoint, or None when it is refused.

    Nothing here reads the environment. Each refusal is logged with the caller's prefix and the
    reason, never with the address, its host or the key.
    """
    if not isinstance(prefix, str) or not _PREFIX_RE.match(prefix):
        _log.warning("decision client called with an invalid env prefix; treated as off")
        return None
    if not isinstance(endpoint, Endpoint):
        _log.warning("decision %s: the per-call endpoint is not an Endpoint; no decision", prefix)
        return None
    values = (endpoint.url, endpoint.model, endpoint.api_key)
    if not all(isinstance(value, str) and value.strip() for value in values):
        _log.warning("decision %s: the per-call endpoint lacks an address, a model or a key; "
                     "no decision", prefix)
        return None
    url, model, key = (value.strip() for value in values)
    host = _plain_https_host(url)
    if host is None:
        _log.warning("decision %s: the per-call endpoint is not a plain https address; refused",
                     prefix)
        return None
    if any(char.isspace() or not char.isprintable() for char in key):
        _log.warning("decision %s: the per-call key holds a space or a control character; refused",
                     prefix)
        return None
    scheme = endpoint.auth_scheme.lower() if isinstance(endpoint.auth_scheme, str) else ""
    if scheme not in _AUTH_SCHEMES:
        _log.warning("decision %s: the per-call auth scheme must be one of %s; no decision", prefix,
                     sorted(_AUTH_SCHEMES))
        return None
    endings = host_endings(allowed_hosts)
    if not endings:
        _log.warning("decision %s: no host is allowed for a per-call endpoint, so calls to one are "
                     "off; no decision", prefix)
        return None
    if not _host_allowed(host, endings):
        _log.warning("decision %s: the host of the per-call endpoint is not an allowed one; "
                     "refused", prefix)
        return None
    timeout = _endpoint_timeout(prefix, endpoint.timeout_seconds)
    return url, model, _AUTH_SCHEMES[scheme](key), timeout


class AnswerRefused(Exception):
    """A per-call endpoint sent more than an answer needs, or sent it compressed."""


async def _bounded_answer(client: httpx.AsyncClient, url: str, headers: dict[str, str],
                          payload: dict):
    """POST to a per-call endpoint and return its JSON, reading at most MAX_ENDPOINT_ANSWER_BYTES.

    The server is a user's, so its answer may be endless. The bytes are counted as they arrive and
    the rest is never read. They are counted as sent, so a compressed answer is refused: a few
    kilobytes of it can unpack to any size.
    """
    async with client.stream("POST", url, headers={**headers, "Accept-Encoding": "identity"},
                             json=payload) as resp:
        resp.raise_for_status()
        if resp.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise AnswerRefused("compressed")
        answer = bytearray()
        async for chunk in resp.aiter_bytes():        # nothing left to unpack: see above
            if len(answer) + len(chunk) > MAX_ENDPOINT_ANSWER_BYTES:
                raise AnswerRefused("too large")
            answer += chunk
    return json.loads(bytes(answer))


def _valid_options(options) -> bool:
    return (isinstance(options, Mapping) and 0 < len(options) <= MAX_OPTIONS
            and all(isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
                    for k, v in options.items()))


def _probabilities(body, options: Mapping[str, str]) -> dict[str, float] | None:
    """The answer's per-option probabilities over exactly the offered ids, or None."""
    try:
        raw = body["answers"][QUESTION_NAME]["probabilities"]
    except (KeyError, TypeError, IndexError):
        return None
    if not isinstance(raw, Mapping):
        return None
    if any(option_id not in options for option_id in raw):
        return None  # an id the caller never offered: the endpoint answered something else
    out: dict[str, float] = {}
    for option_id in options:
        value = raw.get(option_id, 0.0)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        value = float(value)
        if not math.isfinite(value) or value < 0.0 or value > 1.0 + 1e-9:
            return None
        out[option_id] = value
    if abs(sum(out.values()) - 1.0) > SUM_TOLERANCE:
        return None
    return out


async def choose(prefix: str, *, state: str, question: str, options: Mapping[str, str],
                 endpoint: Endpoint | None = None,
                 allowed_hosts: Iterable[str] | str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> dict[str, float] | None:
    """Ask the configured decision model which of `options` fits `state`.

    `prefix` names the caller's env block (`EHR` reads `EHR_DECISION_URL` and so on). `state` is
    the case, `question` the instruction, `options` the fixed `{id: one-line purpose}` table.
    Returns `{id: probability}` over exactly the offered ids, or None for off or any failure.
    `transport` exists for tests. Apply an abstain threshold with `pick()`.

    With `endpoint`, the call goes to that address with that key and the environment is not read
    (#221). `prefix` is then only the caller's name in the logs. `allowed_hosts` is required with
    it: the host name endings this deployment may call, as a list or as the text of the RIS
    module's setting (see `host_endings`). Without it, or for a host that is not on it, nothing
    is sent. A redirect is not followed, so an allowed host cannot pass the key on to another.
    The list is not a decision on which host may receive cohort text: that is run-book 3a's.
    The endpoint's timeout is then for the whole call and at most `MAX_ENDPOINT_TIMEOUT_SECONDS`,
    and its answer is read up to `MAX_ENDPOINT_ANSWER_BYTES`. In the environment form it is
    httpx's, for each read. `allowed_hosts` is not read for the environment form.
    """
    try:
        config = (configured(prefix) if endpoint is None
                  else _from_endpoint(prefix, endpoint, allowed_hosts))
        if config is None:
            return None
        if not (isinstance(state, str) and state.strip() and isinstance(question, str)
                and question.strip() and _valid_options(options)):
            _log.warning("decision %s: refused a malformed request (%s options)", prefix,
                         len(options) if isinstance(options, Mapping) else "no")
            return None
        url, model, headers, timeout = config
        payload = {
            "model": model,
            "state": state,
            "questions": {QUESTION_NAME: {"type": "choice", "instructions": question,
                                          "criteria": dict(options)}},
        }
        # follow_redirects stays off, and is said here so that it cannot be turned on unseen: a
        # redirect would send the key to a host that was never checked.
        async with httpx.AsyncClient(timeout=timeout, transport=transport,
                                     follow_redirects=False) as client:
            if endpoint is None:
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                body = resp.json()
            else:
                # httpx's own timeout starts again at every read, so a server that sends a byte now
                # and then would hold the call open. This one covers the call from start to end.
                async with asyncio.timeout(timeout):
                    body = await _bounded_answer(client, url, headers, payload)
        probabilities = _probabilities(body, options)
        if probabilities is None:
            _log.warning("decision %s: the answer was missing, malformed or named an option that "
                         "was not offered; no decision", prefix)
            return None
        top = max(probabilities, key=probabilities.get)
        _log.info("decision %s: %d options, top %s at %.2f", prefix, len(options), top,
                  probabilities[top])
        return probabilities
    except Exception as exc:  # noqa: BLE001 - the contract is: never raise, fall back
        _log.warning("decision %s: call failed (%s); no decision", prefix, type(exc).__name__)
        return None


def pick(probabilities: Mapping[str, float] | None, threshold: float) -> str | None:
    """The top option when its probability reaches `threshold`, else None (abstain).

    A tie at the top abstains: a model that cannot separate two options has not decided.
    None in means None out, so `pick(await choose(...), t)` is safe whether or not the client ran.
    """
    if not probabilities:
        return None
    ranked = sorted(probabilities.items(), key=lambda item: item[1], reverse=True)
    best_id, best_p = ranked[0]
    if len(ranked) > 1 and ranked[1][1] == best_p:
        return None
    return best_id if best_p >= threshold else None

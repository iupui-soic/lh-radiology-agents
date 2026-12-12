"""Study -> subspecialty routing for on-call paging (#58). Owner: Pranathi (lead).

"WHICH on-call rota should hear about this critical finding?" The classifier decides how urgent a
result is; this module decides who its page is aimed at. Both on-call paths (the no-requester
fallback in comms.dispatch and comms.escalate) used to search the directory with no specialty and
take whoever came back first, so a critical intracranial finding could page the on-call
mammographer -- and the ledger would then record that as a delivered communication.

The mapping itself is clinical config, not code: it lives in specialty-routing.yaml beside this
module (CI-validated against contracts/specialty-routing.schema.json), and a deployment edits that
file or points SPECIALTY_ROUTING_PATH at its own. Read fresh per call, no cache, for the same
reason the orchestrator reads its escalation policy fresh per gate entry: a config edit (or a
re-pointed path) takes effect without a restart.

A routing-config disaster must not silence a critical-result page: any load failure degrades to
"no specialty" (the unnarrowed directory search this agent always did) and is logged loudly,
rather than failing the dispatch and leaving the workflow retrying with no page sent at all.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import yaml

_log = logging.getLogger("agents.communications.routing")

# The two directions the out-of-specialty fallback can fail in (issue #58 item 3). This default is
# a starting point, not a ruling -- the dial is in the YAML precisely so the PI can set it.
FALLBACK_ANY_ON_CALL = "any-on-call"  # page whoever is on call; the record says it was the wrong someone
FALLBACK_NONE = "none"                # page nobody; the miss is recorded (SKIPPED / escalated:false), nothing re-pages


def _routing_path() -> Path:
    """Env override -> the in-repo default (baked into the agent image)."""
    default = Path(__file__).resolve().parent / "specialty-routing.yaml"
    return Path(os.environ.get("SPECIALTY_ROUTING_PATH", default))


def _config() -> dict:
    try:
        with _routing_path().open() as f:
            data = yaml.safe_load(f)
    except Exception as e:  # noqa: BLE001 -- see the module docstring: degrade, never block a page
        _log.error("specialty routing config unreadable (%s); on-call searches run unnarrowed", e)
        return {}
    if not isinstance(data, dict):
        _log.error("specialty routing config is not a mapping; on-call searches run unnarrowed")
        return {}
    return data


_MODALITY_SEPARATORS = re.compile(r"[\\,]")


def _modalities_of(study: dict) -> set[str]:
    """Every modality code the study names. `modality` may arrive as `ModalitiesInStudy`,
    multi-valued and unordered (`MG\\SR`, `SR\\MG`, or comma-joined), so it is split the way
    triage splits it since #133, and a rule matches when ANY of the values is in its list (#197)."""
    raw = study.get("modality") or ""
    return {m.strip().upper() for m in _MODALITY_SEPARATORS.split(raw) if m.strip()}


def _phrase(text: str) -> re.Pattern[str]:
    """A keyword matches where it STARTS or ENDS a word, never only inside one (#197).

    Every such match is also a plain substring match, so this only takes matches away, and the
    ones it takes are the accidents: "liver" inside "delivery". A keyword still matches as a word
    prefix ("mammo" in "mammogram") and as a word suffix ("cranial" in "intracranial", "renal" in
    "adrenal", "thorax" in "pneumothorax"), which a whole-word match would have lost."""
    body = re.escape(text.lower())
    return re.compile(rf"(?<![a-z0-9]){body}|{body}(?![a-z0-9])")


def _mentions(description: str, keywords: list[str], excluded: list[str]) -> bool:
    """Whether a keyword matches outside every excluded phrase (#197).

    A match that touches an excluded phrase does not count. The phrases are not cut out and the
    rest searched, because a cut inside a word leaves a new word edge ("hydropneumothorax" without
    "thorax" ends in "pneumo"), and an exclusion could then make a rule match."""
    hidden = [m.span() for phrase in excluded for m in _phrase(phrase).finditer(description)]
    return any(all(m.end() <= start or end <= m.start() for start, end in hidden)
               for keyword in keywords for m in _phrase(keyword).finditer(description))


def _strings(container) -> list[str]:
    """The usable entries of a live-edited list: only non-empty string items, stripped. A
    non-list container contributes nothing, so a scalar string can never char-match."""
    return [x.strip() for x in (container if isinstance(container, list) else [])
            if isinstance(x, str) and x.strip()]


def derive_specialty(study: dict) -> str | None:
    """The subspecialty code for a study, from its modality and description -- or None.

    Rules are evaluated in file order and the FIRST match wins; a rule matches when any of the
    study's modalities is listed in its `modalities`, or its studyDescription contains one of its
    `keywords` at the start or the end of a word (both case-insensitive). A rule's
    `excludeKeywords` are phrases its keywords are not read inside: the neuro rule does not read
    the "head" in "femoral head" (#197). None means "no rule matched":
    the on-call search runs unnarrowed, exactly the pre-#58 behaviour, so a site with a single
    general rota is unaffected.
    """
    modalities = _modalities_of(study)
    description = (study.get("studyDescription") or "").lower()
    rules = _config().get("rules")
    for rule in (rules if isinstance(rules, list) else []):
        # Junk in a live-edited table costs at most ITS OWN rule, never the scan: the except is
        # per-rule, so a stray non-dict entry, or a matching rule whose `specialty` is missing,
        # null, empty or not a string, is logged and skipped while every LATER valid rule still
        # runs (#197: a null or "" specialty used to end the scan). Junk CONTAINERS must not bleed
        # either -- a scalar-string `keywords:` would char-iterate, and single-character
        # substrings match almost every description (the "" disaster wearing a new coat) -- so a
        # non-list container contributes nothing. Only non-empty string ITEMS may match, and
        # matching strips, so a padded entry is a working rule, not a silently dead one (CI's
        # schema only validates the in-repo file).
        try:
            if not isinstance(rule, dict):
                raise TypeError(f"rule is a {type(rule).__name__}, not a mapping")
            matched = bool(modalities & {m.upper() for m in _strings(rule.get("modalities"))})
            if not matched and description:
                matched = _mentions(description, _strings(rule.get("keywords")),
                                    _strings(rule.get("excludeKeywords")))
            if matched:
                specialty = rule["specialty"]
                if not isinstance(specialty, str) or not specialty.strip():
                    raise ValueError(f"specialty is {specialty!r}, not a non-empty string")
                return specialty
        except Exception as e:  # noqa: BLE001 -- this rule is malformed; the table survives
            _log.error("specialty routing rule malformed (%s); rule skipped, scan continues", e)
    return None


def out_of_specialty_fallback() -> str:
    """The configured dial for "a specialty was derived but nobody in it is on call".

    An unknown value falls back to FALLBACK_ANY_ON_CALL rather than raising: the in-repo file is
    CI-validated, so this only guards a live edit or SPECIALTY_ROUTING_PATH override -- and of the
    two failure directions, the one where someone hears the page is the one a typo should buy.
    """
    value = _config().get("outOfSpecialtyFallback", FALLBACK_ANY_ON_CALL)
    if value not in (FALLBACK_ANY_ON_CALL, FALLBACK_NONE):
        _log.error("unknown outOfSpecialtyFallback %r; treating as %r", value, FALLBACK_ANY_ON_CALL)
        return FALLBACK_ANY_ON_CALL
    return value

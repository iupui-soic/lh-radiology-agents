"""Contract + signal tests for the Worklist Triage handler.

The contract test (unchanged from v1) guards the schema; the signal tests
document each rule so a clinical reviewer can grep-audit what moves a study
up the reading list. Fixture-corpus tests pin end-to-end tier assignments
against the shared mocks/fixtures so a scoring change never quietly reorders
the demo studies.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from handler import (
    BASE_SCORE,
    handle,
    _description_signals,
    _instance_count_signal,
    _modality_signal,
    _priority_signal,
    _reason_code_signals,
    _score_to_tier,
)
from radagent_common.validation import validate_skill_output

FIXTURES = Path(__file__).resolve().parents[3] / "mocks" / "fixtures"

SAMPLE_CONTEXT = {
    "schemaVersion": "1.0.0",
    "workflowId": "wf_test",
    "study": {
        "studyInstanceUID": "1.2.3",
        "orthancStudyId": "abc123",
        "modality": "CT",
        "studyDescription": "CT CHEST W/O",
    },
    "patient": {"fhirPatientId": "Patient/1"},
    "order": {"priority": "routine", "reasonCode": ["R91.8"]},
    "meta": {"traceId": "trc_x", "emittedAt": "2026-06-26T00:00:00Z", "source": "test"},
}


# --- Contract (unchanged v1 guarantee) ---------------------------------------

async def test_output_conforms_to_contract():
    out = await handle("triage.score", {"studyContext": SAMPLE_CONTEXT})
    validate_skill_output("triage.score", out)  # raises ContractError on violation
    assert out["workflowId"] == "wf_test"


async def test_unexpected_skill_rejected():
    with pytest.raises(ValueError):
        await handle("triage.notAScore", {"studyContext": SAMPLE_CONTEXT})


async def test_rationale_is_never_empty():
    """CLAUDE.md: rationale[] is how radiologists trust the ordering. Even the
    lightest-signal study must return at least the base-score line."""
    minimal_ctx = {
        **SAMPLE_CONTEXT,
        "study": {"studyInstanceUID": "x", "orthancStudyId": "x", "modality": ""},
        "order": {},
    }
    out = await handle("triage.score", {"studyContext": minimal_ctx})
    assert len(out["rationale"]) >= 1
    assert any("base score" in line for line in out["rationale"])


# --- Individual signals ------------------------------------------------------


class TestPrioritySignal:
    def test_stat_bumps(self):
        w, note = _priority_signal({"priority": "stat"})
        assert w == 30 and "stat" in note

    def test_routine_penalised(self):
        w, note = _priority_signal({"priority": "routine"})
        assert w == -5 and "routine" in note

    def test_missing_is_neutral_with_rationale(self):
        w, note = _priority_signal({})
        assert w == 0 and "neutral" in note

    def test_unknown_priority_is_neutral(self):
        w, _ = _priority_signal({"priority": "whenever"})
        assert w == 0


class TestReasonCodeSignals:
    def test_stat_category_hit(self):
        signals = _reason_code_signals({"reasonCode": ["I21.9"]})
        assert len(signals) == 1
        w, note = signals[0]
        assert w == 25 and "STAT" in note and "myocardial infarction" in note

    def test_urgent_category_hit(self):
        signals = _reason_code_signals({"reasonCode": ["S72.001A"]})
        assert len(signals) == 1
        assert signals[0][0] == 15 and "URGENT" in signals[0][1]

    def test_unknown_code_ignored(self):
        assert _reason_code_signals({"reasonCode": ["Z99.999"]}) == []

    def test_exact_stat_code_hit(self):
        """J95.811 (postprocedural pneumothorax) promotes exactly, not J95-wide."""
        signals = _reason_code_signals({"reasonCode": ["J95.811"]})
        assert len(signals) == 1
        assert signals[0][0] == 25 and "postprocedural pneumothorax" in signals[0][1]

    def test_exact_stat_code_siblings_not_promoted(self):
        """Other J95.* codes stay unscored -- the category is too broad to promote."""
        assert _reason_code_signals({"reasonCode": ["J95.1"]}) == []

    def test_exact_stat_code_survives_category_sibling(self):
        """A sibling J95.* earlier in the list must not swallow the J95.811 promotion,
        and the pair must not stack twice."""
        signals = _reason_code_signals({"reasonCode": ["J95.1", "J95.811", "J95.811"]})
        assert len(signals) == 1
        assert signals[0][0] == 25

    def test_multiple_categories_stack(self):
        """MI + shock is more urgent than either alone."""
        signals = _reason_code_signals({"reasonCode": ["I21.9", "R57.0"]})
        assert sum(w for w, _ in signals) == 50  # two STAT categories

    def test_same_category_deduped(self):
        """Five leg-fracture codes should not stack five URGENT bumps."""
        signals = _reason_code_signals({"reasonCode": ["S72.0", "S72.1", "S72.2", "S72.3", "S72.4"]})
        assert len(signals) == 1
        assert signals[0][0] == 15

    def test_non_string_code_tolerated(self):
        """Malformed inputs must not crash the handler (ingress runs on every study)."""
        assert _reason_code_signals({"reasonCode": [None, 123, "I21.9"]}) == \
               [(25, s) for _, s in _reason_code_signals({"reasonCode": ["I21.9"]})]


class TestModalitySignal:
    def test_ct_gets_bump(self):
        w, note = _modality_signal({"modality": "CT"})
        assert w == 5 and "CT" in note

    def test_angio_higher_than_baseline(self):
        w, _ = _modality_signal({"modality": "CTA"})
        assert w == 10

    def test_multi_modality_takes_the_highest_weight_token(self):
        """#133. `ModalitiesInStudy` may arrive as DICOM VR CS backslash-joined, and DICOM
        defines NO ordering for it, so the score must not depend on which token came first.

        Uses modalities of DIFFERENT weights on purpose. The test this replaces used 'CT\\MR'
        and CT and MR both weigh 5, so it passed whether the implementation took the first
        token or the highest-weight one. It was named after a behaviour it never pinned, which
        is why this drifted with no red test."""
        for raw in ("CTA\\CR", "CR\\CTA"):
            w, note = _modality_signal({"modality": raw})
            assert w == 10, f"{raw} lost the CTA weight"
            assert "CTA" in note, f"{raw} rationale must name the modality that scored"

    def test_a_same_weight_list_keeps_the_first_token_in_the_rationale(self):
        """Ties are not a judgement, so they stay stable: CT and MR both weigh 5 and the
        rationale reports the one the source listed first rather than an arbitrary winner."""
        w, note = _modality_signal({"modality": "CT\\MR"})
        assert w == 5 and "CT" in note
        w, note = _modality_signal({"modality": "MR\\CT"})
        assert w == 5 and "MR" in note

    def test_an_unknown_modality_does_not_beat_a_known_one(self):
        """An unlisted modality weighs 0 by default, so it must never win over a scoring one
        regardless of position."""
        for raw in ("XA\\CT", "CT\\XA"):
            w, note = _modality_signal({"modality": raw})
            assert w == 5 and "CT" in note

    def test_missing_modality_neutral(self):
        w, note = _modality_signal({})
        assert w == 0 and "unknown" in note


class TestDescriptionSignals:
    def test_stat_keyword(self):
        signals = _description_signals({"studyDescription": "CT HEAD STAT"})
        assert any(w == 15 for w, _ in signals)

    def test_stroke_workup(self):
        signals = _description_signals({"studyDescription": "MR BRAIN STROKE PROTOCOL"})
        assert any("stroke" in note for _, note in signals)

    def test_rule_out(self):
        assert any("rule-out" in note for _, note in _description_signals(
            {"studyDescription": "CT CHEST R/O PE"}))
        assert any("rule-out" in note for _, note in _description_signals(
            {"studyDescription": "CT chest rule out dissection"}))

    def test_word_boundary_prevents_false_positive(self):
        """'stat' inside 'static' must not fire the STAT rule."""
        assert _description_signals({"studyDescription": "STATIC KUB IMAGING"}) == []

    def test_missing_description_no_signals(self):
        assert _description_signals({}) == []


class TestInstanceCountSignal:
    def test_high_count_nudges(self):
        assert _instance_count_signal({"numberOfInstances": 800})[0] == 3

    def test_low_count_no_signal(self):
        assert _instance_count_signal({"numberOfInstances": 40}) is None

    def test_missing_count_no_signal(self):
        assert _instance_count_signal({}) is None

    # #194: over A2A the payload rides in a protobuf Struct, which delivers every number as a
    # float (5000 arrives as 5000.0). The handler reads the raw dict, so the signal must accept an
    # integral float. Sent here as that float directly: handler tests never import the A2A stack
    # (golden rule 4, libs/radagent-common/pyproject.toml).
    def test_a_count_delivered_as_a_float_over_a2a_still_signals(self):
        weight, note = _instance_count_signal({"numberOfInstances": 5000.0})
        assert weight == 3
        assert "(5000 >= 500)" in note  # printed as an integer, not 5000.0

    def test_the_threshold_itself_as_a_float_signals(self):
        assert "(500 >= 500)" in _instance_count_signal({"numberOfInstances": 500.0})[1]

    def test_a_bool_is_not_a_count(self):
        assert _instance_count_signal({"numberOfInstances": True}) is None

    def test_a_non_integral_float_is_not_a_count(self):
        assert _instance_count_signal({"numberOfInstances": 5000.5}) is None


class TestScoreToTier:
    @pytest.mark.parametrize("score,tier", [
        (0, "ROUTINE"), (49, "ROUTINE"), (64, "ROUTINE"),
        (65, "URGENT"), (84, "URGENT"),
        (85, "STAT"), (100, "STAT"),
    ])
    def test_boundaries(self, score, tier):
        assert _score_to_tier(score) == tier


# --- End-to-end boundaries and edge cases -----------------------------------


@pytest.mark.parametrize(
    ("priority", "modality", "expected_score", "expected_tier"),
    [
        ("stat", "CT", 85, "STAT"),
        ("urgent", "DX", 65, "URGENT"),
    ],
)
async def test_reachable_tier_cutoffs_through_handler(
    priority, modality, expected_score, expected_tier,
):
    ctx = {
        **SAMPLE_CONTEXT,
        "study": {
            **SAMPLE_CONTEXT["study"],
            "modality": modality,
            "studyDescription": "",
        },
        "order": {"priority": priority, "reasonCode": []},
    }

    out = await handle("triage.score", {"studyContext": ctx})

    validate_skill_output("triage.score", out)
    assert out["priorityScore"] == expected_score
    assert out["priorityTier"] == expected_tier


@pytest.mark.parametrize(
    ("reason_code", "expected_score", "rationale_fragment"),
    [
        ("I63.9", 75, "cerebral infarction"),
        ("Z00.0", 50, None),
    ],
)
async def test_reason_code_prefix_matching(
    reason_code, expected_score, rationale_fragment,
):
    ctx = {
        **SAMPLE_CONTEXT,
        "study": {
            **SAMPLE_CONTEXT["study"],
            "modality": "DX",
            "studyDescription": "",
        },
        "order": {"reasonCode": [reason_code]},
    }

    out = await handle("triage.score", {"studyContext": ctx})

    validate_skill_output("triage.score", out)
    assert out["priorityScore"] == expected_score
    if rationale_fragment:
        assert any(rationale_fragment in line for line in out["rationale"])
    else:
        assert not any(reason_code in line for line in out["rationale"])


@pytest.mark.parametrize(
    ("order", "modality"),
    [
        (None, "DX"),
        ({"reasonCode": []}, "DX"),
        ({}, "UNKNOWN"),
    ],
    ids=["missing-order", "empty-reason-code", "unknown-modality"],
)
async def test_sparse_and_unknown_inputs_return_valid_payload(order, modality):
    ctx = {
        **SAMPLE_CONTEXT,
        "study": {
            **SAMPLE_CONTEXT["study"],
            "modality": modality,
            "studyDescription": "",
        },
    }
    if order is None:
        ctx.pop("order", None)
    else:
        ctx["order"] = order

    out = await handle("triage.score", {"studyContext": ctx})

    validate_skill_output("triage.score", out)
    assert out["priorityScore"] == BASE_SCORE
    assert out["priorityTier"] == "ROUTINE"
    assert out["rationale"]


# --- End-to-end scoring across the shared demo fixtures ----------------------


def _load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


async def _score(fixture_name: str) -> dict:
    ctx = _load_fixture(fixture_name)
    return await handle("triage.score", {"studyContext": ctx})


async def test_ct_aortic_dissection_scores_stat():
    """STAT priority + I71 (dissection) STAT category + CT bump: expected STAT."""
    out = await _score("studycontext.ct_aortic_dissection.json")
    assert out["priorityTier"] == "STAT"
    assert out["priorityScore"] == 100  # 50 + 30 + 5 + 25 (capped)
    assert any("I71" in line for line in out["rationale"])


async def test_cxr_pneumothorax_scores_stat():
    """Pneumothorax (J93) belongs in the STAT category — this pinned test
    catches a future edit that quietly demotes it."""
    out = await _score("studycontext.cxr_pneumothorax.json")
    assert out["priorityTier"] == "STAT"
    assert any("J93" in line for line in out["rationale"])


async def test_mammo_routine_scores_routine():
    """Screening mammography must never route above ED cross-sectional imaging."""
    out = await _score("studycontext.mammo_routine.json")
    assert out["priorityTier"] == "ROUTINE"
    assert out["priorityScore"] < _routine_cutoff()


async def test_mr_brain_routine_ms_workup_scores_routine():
    """G35 (MS) with routine priority: the study is important but not time-critical."""
    out = await _score("studycontext.mr_brain.json")
    assert out["priorityTier"] == "ROUTINE"


async def test_sample_ct_chest_routine_stays_routine():
    """The walking-skeleton demo fixture must not silently change tier — otherwise
    the pipeline demo suddenly reports a different tier and confuses reviewers."""
    out = await _score("studycontext.sample.json")
    assert out["priorityTier"] == "ROUTINE"


def _routine_cutoff() -> int:
    from handler import _URGENT_CUTOFF
    return _URGENT_CUTOFF


async def test_score_clamps_at_100_and_records_each_bonus():
    """STAT priority + stroke + CT totals 110 before clamping."""
    ctx = {
        **SAMPLE_CONTEXT,
        "study": {
            "studyInstanceUID": "x", "orthancStudyId": "x",
            "modality": "CT",
            "studyDescription": "",
        },
        "order": {"priority": "stat", "reasonCode": ["I63.9"]},
    }

    out = await handle("triage.score", {"studyContext": ctx})

    validate_skill_output("triage.score", out)
    assert out["priorityScore"] == 100
    assert out["priorityTier"] == "STAT"
    assert any("order priority=stat (+30)" in line for line in out["rationale"])
    assert any("modality=CT (+5)" in line for line in out["rationale"])
    assert any("reason I63.9" in line and "+25" in line for line in out["rationale"])


async def test_modality_order_does_not_change_the_tier_through_the_handler():
    """#133 end to end. The unit pin above proves the weight; this proves the thing that
    actually reaches the worklist. A suspected PE scored 85/STAT as 'CTA\\CR' and 75/URGENT
    as 'CR\\CTA', which is a tier flip on nothing but how the source serialised a DICOM
    multi-valued attribute that has no defined order."""
    results = []
    for raw in ("CTA\\CR", "CR\\CTA"):
        ctx = {
            **SAMPLE_CONTEXT,
            "study": {**SAMPLE_CONTEXT["study"], "modality": raw, "studyDescription": "",
                      "numberOfInstances": 1},
            "order": {"priority": "", "reasonCode": ["I26.99"]},
        }
        out = await handle("triage.score", {"studyContext": ctx})
        validate_skill_output("triage.score", out)
        results.append((out["priorityScore"], out["priorityTier"]))
        assert any("modality=CTA" in line for line in out["rationale"]), (
            f"{raw}: the rationale must name the modality the score came from")
    assert results[0] == results[1], f"tier flipped on token order: {results}"
    assert results[0][1] == "STAT"

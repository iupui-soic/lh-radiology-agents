"""The ACR classifier (#52, MR 3): how urgent, and how long may the physician take to answer?

v1 is deterministic on purpose (see classifier.py). These pin the category boundaries and the ack
windows they imply, because those two numbers are the whole escalation contract: get the category
wrong and a tension pneumothorax waits 24 hours.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from classifier import ABOUT_THE_REPORT, ACRCategory, classify

CRITICAL = {"criticalFlags": [{"label": "tension pneumothorax", "severity": "critical"}]}


@pytest.mark.parametrize("label", ["tension pneumothorax", "pneumoperitoneum"])
def test_a_critical_flag_is_cat1_with_a_60_minute_clock(label):
    """The impression only flags findings on the critical list, and they are all immediate-contact
    findings. v1 cannot honestly sort them into Cat1 vs Cat2 without reading the narrative, so it
    takes the faster page: a wrong Cat1 costs an unnecessary page, a wrong Cat2 costs an hour."""
    result = classify({"criticalFlags": [{"label": label, "severity": "critical"}]}, {})
    assert result.category is ACRCategory.CAT1
    assert result.is_critical
    assert result.ack_minutes == 60
    assert result.finding == label


def test_several_flags_are_all_named_in_the_finding():
    result = classify(
        {"criticalFlags": [{"label": "pneumothorax", "severity": "critical"},
                           {"label": "aortic dissection", "severity": "critical"}]}, {})
    assert result.finding == "pneumothorax, aortic dissection"


def test_a_failed_verification_is_cat2_with_a_24_hour_clock():
    """A human must look, but that is not the same as a confirmed life-threatening finding."""
    result = classify({}, {"verificationStatus": "FAIL", "requiresHumanReview": True,
                           "issues": [{"message": "critical finding not communicated"}]})
    assert result.category is ACRCategory.CAT2
    assert result.is_critical
    assert result.ack_minutes == 1440
    assert result.finding == "critical finding not communicated"


def test_a_clean_study_is_not_critical_and_gets_no_clock():
    """No ack clock on a normal study — that is how alert fatigue starts."""
    result = classify({"criticalFlags": []}, {"verificationStatus": "PASS"})
    assert result.category is ACRCategory.NONE
    assert not result.is_critical
    assert result.ack_minutes is None


def test_a_critical_flag_outranks_a_passing_verification():
    """Verification can PASS while the impression still flagged a critical finding (the finding was
    properly communicated). It is still a critical result."""
    result = classify(CRITICAL, {"verificationStatus": "PASS"})
    assert result.category is ACRCategory.CAT1


def test_ack_windows_are_deployment_overridable(monkeypatch):
    """A tertiary centre's Cat1 window is not a rural clinic's."""
    monkeypatch.setenv("CRITCOM_CAT1_ACK_TIMEOUT_MINUTES", "15")
    monkeypatch.setenv("CRITCOM_CAT2_ACK_TIMEOUT_MINUTES", "240")
    assert classify(CRITICAL, {}).ack_minutes == 15
    assert classify({}, {"verificationStatus": "FAIL"}).ack_minutes == 240


# --- #230: who hears about a warning when the hold has ended ---------------------------------------

RELEASED, UNANSWERED = "ACKNOWLEDGED", "ABANDONED"
_RULES = Path(__file__).resolve().parents[2] / "report-verification" / "rules"


def _warned(*rule_ids, severity="WARN"):
    return {"verificationStatus": "WARN", "requiresHumanReview": True,
            "issues": [{"ruleId": r, "severity": severity, "message": f"message of {r}"}
                       for r in rule_ids]}


@pytest.mark.parametrize("rule_id", ["draft-field-left", "empty-impression",
                                     "impression-section-present", "mammo-density-stated"])
def test_230_a_released_warning_about_the_report_itself_is_a_routine_result(rule_id):
    """A radiologist looked and let the report go, so the physician gets the report and no clock."""
    result = classify({}, _warned(rule_id), RELEASED)
    assert result.category is ACRCategory.NONE
    assert not result.is_critical and result.ack_minutes is None


@pytest.mark.parametrize("rule_id", ["critical-finding-unflagged", "anticoagulant-bleed-unaddressed",
                                     "mammo-actionable-needs-followup", "laterality-consistency",
                                     "mammo-birads-code-valid", "a-rule-somebody-adds-later"])
def test_230_a_released_warning_that_can_change_care_still_goes_to_the_physician(rule_id):
    result = classify({}, _warned(rule_id), RELEASED)
    assert result.category is ACRCategory.CAT2 and result.ack_minutes == 1440
    assert result.finding == f"message of {rule_id}"


@pytest.mark.parametrize("outcome", [UNANSWERED, None, "something new"])
@pytest.mark.parametrize("rule_id", sorted(ABOUT_THE_REPORT))
def test_230_without_a_release_every_warning_goes_to_the_physician(rule_id, outcome):
    """Nobody answered, so no radiologist has looked. None is what an older orchestrator sends."""
    result = classify({}, _warned(rule_id), outcome)
    assert result.category is ACRCategory.CAT2 and result.finding == f"message of {rule_id}"


@pytest.mark.parametrize("outcome", [RELEASED, UNANSWERED])
def test_230_among_several_warnings_the_one_about_the_patient_is_named(outcome):
    verdict = _warned("impression-section-present", "critical-finding-unflagged", "empty-impression")
    result = classify({}, verdict, outcome)
    assert result.category is ACRCategory.CAT2
    assert result.finding == "message of critical-finding-unflagged"


def test_230_an_info_line_never_sends_a_warning_out():
    verdict = _warned("impression-section-present")
    verdict["issues"] += _warned("a-rule-that-only-informs", severity="INFO")["issues"]
    assert classify({}, verdict, RELEASED).category is ACRCategory.NONE


def test_230_a_fail_that_names_no_rule_still_goes_out():
    result = classify({}, {"verificationStatus": "FAIL", "requiresHumanReview": True}, RELEASED)
    assert result.category is ACRCategory.CAT2
    assert result.finding == "report verification failed; human review required"


def test_230_a_critical_flag_goes_out_however_the_hold_ended():
    assert classify(CRITICAL, _warned("empty-impression"), RELEASED).category is ACRCategory.CAT1


def test_230_every_rule_on_the_list_exists():
    """A renamed rule would drop off the list without a word and go to the physician again."""
    known = {m for f in _RULES.glob("custom/*.py")
             for m in re.findall(r'"ruleId": "([a-z-]+)"', f.read_text(encoding="utf-8"))}
    known |= {m for f in _RULES.glob("*.yaml")
              for m in re.findall(r"^id: ([a-z-]+)$", f.read_text(encoding="utf-8"), re.M)}
    assert "critical-finding-unflagged" in known        # the search above still finds the rules
    assert ABOUT_THE_REPORT <= known

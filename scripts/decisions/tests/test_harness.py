"""The evaluation harness for decision models (#142 step 3): what it counts, and what it keeps private.

Every number is worked out by hand here. No network: the model is an httpx.MockTransport.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import harness as h  # noqa: E402
from radagent_common.decision_client import pick  # noqa: E402

TIERS = {"STAT": "now", "URGENT": "today", "ROUTINE": "in turn"}
TRIAGE = h.Decision("triage", "TRIAGE", "How soon?", TIERS, thresholds=(0.5, 0.8))
# #145's shape: five readings of a report, compared as flag or no flag.
READINGS = {"asserted": "a", "negated": "b", "not_mentioned": "c", "uncertain": "d", "query": "e"}
FLAG = h.Decision("flag", "NEGATION", "Is it asserted?", READINGS, thresholds=(0.5, 0.8),
                  outcomes={"asserted": "flag", "uncertain": "flag", "negated": "none",
                            "not_mentioned": "none", "query": "none"})


def one(*names: str) -> frozenset[str]:
    return frozenset(names)


def case(id_, baseline, label=None, **kw):
    return h.Case(id_, f"state of {id_}", one(baseline), None if label is None else one(label), **kw)


def tiers(stat, urgent, routine):
    return {"STAT": stat, "URGENT": urgent, "ROUTINE": routine}


# --- the abstain rule ------------------------------------------------------------------------------

@pytest.mark.parametrize("probabilities", [
    {"a": 0.6, "b": 0.3, "c": 0.1}, {"a": 0.5, "b": 0.5}, {"a": 0.4, "b": 0.4, "c": 0.2}, {"a": 1.0},
    {"a": 0.8, "b": 0.2}, {"a": 0.34, "b": 0.33, "c": 0.33},
])
@pytest.mark.parametrize("threshold", [0.0, 0.34, 0.5, 0.8, 1.0])
def test_one_pick_is_the_client_s_own_rule(probabilities, threshold):
    """A threshold chosen with this harness has to mean the same thing in the code that uses it."""
    choice = pick(probabilities, threshold)
    assert h.picks(probabilities, threshold) == (frozenset() if choice is None else {choice})


def test_several_picks_stop_at_the_limit_the_threshold_and_a_tie():
    p = {"a": 0.4, "b": 0.25, "c": 0.15, "d": 0.15, "e": 0.05}
    assert h.picks(p, 0.2, limit=3) == {"a", "b"}
    assert h.picks(p, 0.1, limit=2) == {"a", "b"}
    # c and d are tied for the third place: the model has not said which, so neither is picked.
    assert h.picks(p, 0.1, limit=3) == {"a", "b"}
    assert h.picks(p, 0.1, limit=4) == {"a", "b", "c", "d"}


def test_options_that_count_as_one_outcome_add_up():
    p = h.by_outcome(FLAG, {"asserted": 0.1, "uncertain": 0.7, "negated": 0.1, "not_mentioned": 0.1, "query": 0.0})
    assert p == {"flag": 0.8, "none": 0.2}
    # 0.1 + 0.7 is 0.7999999999999999: unrounded, this would miss the threshold it meets.
    assert h.picks(p, 0.8) == {"flag"}


# --- the counts ------------------------------------------------------------------------------------

def test_agreement_abstentions_and_failures_are_counted_apart():
    cases = [case("1", "STAT"), case("2", "STAT"), case("3", "ROUTINE"), case("4", "ROUTINE"),
             case("5", "URGENT")]
    answers = [tiers(0.9, 0.1, 0.0),   # agrees, surely
               tiers(0.3, 0.6, 0.1),   # differs, at 0.6
               tiers(0.1, 0.2, 0.7),   # agrees, at 0.7
               tiers(0.4, 0.3, 0.3),   # agrees with nobody at 0.5: abstains
               None]                   # the call failed
    m = h.score(TRIAGE, cases, answers)["model"]
    assert (m["answered"], m["failed"], m["tied"]) == (4, 1, 0)
    low, high = m["thresholds"]
    assert (low["picked"], low["abstained"], low["agree"], low["differ"]) == (3, 1, 2, 1)
    assert low["agreement"] == pytest.approx(2 / 3)
    assert (high["picked"], high["abstained"], high["agree"], high["differ"]) == (1, 3, 1, 0)
    # One study of five differs. The failed and the abstained ones stay in the denominator.
    assert low["studiesDifferPer100"] == 20.0 and high["studiesDifferPer100"] == 0.0


def test_a_study_with_several_cases_counts_once():
    cases = [case("1a", "none", study="1"), case("1b", "none", study="1"), case("2", "none")]
    says_flag = {"asserted": 0.9, "negated": 0.1, "not_mentioned": 0.0, "uncertain": 0.0, "query": 0.0}
    m = h.score(FLAG, cases, [says_flag, says_flag, None])["model"]
    assert m["thresholds"][0]["differ"] == 2 and m["thresholds"][0]["studiesDifferPer100"] == 50.0


def test_with_labels_it_says_who_is_right():
    cases = [case("1", "none", "flag"), case("2", "flag", "none"), case("3", "none", "none"),
             case("4", "flag", "flag"), case("5", "none")]
    yes = {"asserted": 0.6, "negated": 0.2, "not_mentioned": 0.0, "uncertain": 0.2, "query": 0.0}
    no = {"asserted": 0.1, "negated": 0.8, "not_mentioned": 0.0, "uncertain": 0.0, "query": 0.1}
    #          model right, baseline wrong | both wrong | model wrong, baseline right | both right | no label
    s = h.score(FLAG, cases, [yes, yes, yes, yes, yes])
    assert s["baseline"]["right"] == 2 and s["labelled"] == 4
    assert s["baseline"]["byLabel"] == [
        {"reference": "flag", "cases": 2, "right": 1, "instead": {"none": 1}},
        {"reference": "none", "cases": 2, "right": 1, "instead": {"flag": 1}}]
    row = s["model"]["thresholds"][1]   # every "yes" is flag at 0.8
    assert (row["picked"], row["labelled"], row["modelRight"], row["baselineRight"]) == (5, 4, 2, 2)
    assert s["model"]["whoIsRightWhenTheyDiffer"] == {"model": 1, "baseline": 1, "no label": 1}
    # The direction of every difference, for a flag the missed and the extra ones apart.
    assert s["model"]["firstChoiceByBaseline"] == [
        {"reference": "none", "cases": 3, "right": 0, "instead": {"flag": 3}},
        {"reference": "flag", "cases": 2, "right": 2, "instead": {}}]
    assert h.score(FLAG, cases, [no, no, no, no, no])["model"]["whoIsRightWhenTheyDiffer"] == {
        "model": 1, "baseline": 1}


def test_answers_that_are_sets():
    """#144: the rules return every tool of a region. #143: up to three reads, or none."""
    reads = h.Decision("reads", "EHR", "Which?", {"a": "a", "b": "b", "c": "c", "d": "d"}, max_picks=3,
                       thresholds=(0.2,))
    cases = [h.Case("1", "s", one("a", "b"), one("a", "b", "c")), h.Case("2", "s", one("a", "b")),
             h.Case("3", "s", one(), one()), h.Case("4", "s", one(), one()), h.Case("5", "s", one(), one("a"))]
    only_a = {"a": 0.9, "b": 0.1, "c": 0.0, "d": 0.0}
    s = h.score(reads, cases, [{"a": 0.5, "b": 0.3, "c": 0.1, "d": 0.1}, {"a": 0.6, "b": 0.1, "c": 0.3, "d": 0.0},
                               {"a": 0.25, "b": 0.25, "c": 0.25, "d": 0.25}, only_a, only_a])
    row = s["model"]["thresholds"][0]
    # 1: the same two. 2: a fits, c is extra, b is missed. 3: a four-way tie, so nothing. 4: a, where the
    # baseline and the label both say none. 5: a, which is right, where the baseline says none.
    assert (row["picked"], row["abstained"], row["agree"]) == (4, 1, 1)
    assert (row["extraPicks"], row["missedPicks"]) == (3, 1)
    assert (row["labelled"], row["modelRight"], row["baselineRight"]) == (3, 2, 2)
    # Saying nothing is not right when the label says something. This looks at the first choice only, so
    # case 2, whose second pick is the odd one, does not count as differing.
    assert s["model"]["whoIsRightWhenTheyDiffer"] == {"baseline": 1, "model": 1}
    # On its own the baseline has to give the whole label: case 1 leaves one out. "None" is an answer.
    assert s["baseline"]["right"] == 2 and s["baseline"]["answers"] == {"(nothing)": 3, "a + b": 2}


def test_calibration_numbers():
    cal = h.calibration([(0.95, True), (0.95, True), (0.85, False), (0.8, True), (0.3, False)])
    assert [(b["from"], b["cases"], b["right"]) for b in cal["bins"]] == [(0.3, 1, 0), (0.8, 2, 1), (0.9, 2, 2)]
    # Gaps: |0.3 - 0|, |0.825 - 0.5| twice, |0.95 - 1| twice, over 5 cases.
    assert cal["ece"] == pytest.approx((0.3 + 2 * 0.325 + 2 * 0.05) / 5)
    assert cal["brier"] == pytest.approx((2 * 0.05 ** 2 + 0.85 ** 2 + 0.2 ** 2 + 0.3 ** 2) / 5)
    assert h.calibration([(1.0, True)])["bins"][0]["from"] == 0.9   # a certain answer is in the last row
    assert h.calibration([]) == {"cases": 0, "bins": [], "ece": None, "brier": None}


def test_calibration_uses_the_labels_when_there_are_any():
    """Agreeing with a wrong baseline is not being right."""
    sure = tiers(0.9, 0.1, 0.0)
    unlabelled = h.score(TRIAGE, [case("1", "STAT"), case("2", "STAT")], [sure, sure])["model"]
    assert unlabelled["judgedAgainst"] == "baseline" and unlabelled["calibration"]["bins"][0]["right"] == 2
    labelled = h.score(TRIAGE, [case("1", "STAT", "URGENT"), case("2", "STAT")], [sure, sure])["model"]
    assert labelled["judgedAgainst"] == "label"
    assert (labelled["calibration"]["cases"], labelled["calibration"]["bins"][0]["right"]) == (1, 0)


def test_the_interval_is_wilson_s():
    low, high = h.wilson(8, 10)   # the textbook example
    assert (round(low, 3), round(high, 3)) == (0.490, 0.943)
    assert h.wilson(0, 0) is None
    assert h.wilson(5, 5)[1] == 1.0 and h.wilson(0, 5)[0] == 0.0


# --- no model --------------------------------------------------------------------------------------

def test_without_a_model_the_baseline_is_scored_alone():
    cases = [case("1", "STAT", "STAT"), case("2", "STAT", "URGENT"), case("3", "ROUTINE")]
    s = h.score(TRIAGE, cases)
    assert s["model"] is None and (s["baseline"]["right"], s["labelled"]) == (1, 2)
    report = h.render(s)
    assert "Right on 1 of 2 (50%) labelled cases" in report and "baseline only" in report
    assert [r["id"] for r in h.difference_rows(TRIAGE, cases)] == ["2"]
    assert "No labels" in h.render(h.score(TRIAGE, [case("1", "STAT")]))


# --- what is written where -------------------------------------------------------------------------

def test_the_report_has_no_case_ids_and_nothing_the_model_was_shown():
    """The report is for pasting into an issue. A cohort study id is data under the DUA."""
    cases = [h.Case("ID-ONE", "STATE-ONE", one("STAT"), one("URGENT"), study="STUDY-ONE"),
             h.Case("ID-TWO", "STATE-TWO", one("STAT"))]
    answers = [tiers(0.1, 0.8, 0.1), None]
    summary = h.score(TRIAGE, cases, answers)
    for text in (h.render(summary, "a-model"), json.dumps(summary)):
        assert not any(secret in text for secret in ("ID-", "STUDY-", "STATE-"))
    rows = json.dumps([h.case_rows(cases, answers), h.difference_rows(TRIAGE, cases, answers)])
    assert "ID-ONE" in rows and "STATE-" not in rows   # the files name the cases, never their text


def test_differences_are_listed_by_id_surest_first():
    cases = [case("1", "STAT"), case("2", "STAT", "URGENT"), case("3", "STAT"), case("4", "STAT", "ROUTINE")]
    answers = [tiers(0.3, 0.6, 0.1), tiers(0.1, 0.9, 0.0), tiers(0.9, 0.1, 0.0), None]
    rows = h.difference_rows(TRIAGE, cases, answers)
    assert [(r["id"], r["baseline"], r["model"], r["probability"], r["label"], r["right"]) for r in rows] == [
        ("2", "STAT", "URGENT", 0.9, "URGENT", "model"),
        ("1", "STAT", "URGENT", 0.6, "", "no label"),
        ("4", "STAT", "", "", "ROUTINE", "")]   # the model failed here; the baseline is still wrong


def test_a_decision_with_many_answers_folds_the_ones_that_were_always_right():
    options = {f"t{i:02}": "x" for i in range(20)}
    many = h.Decision("many", "X", "?", options)
    cases = [h.Case(str(i), "s", one(t), one("t01" if t == "t00" else t)) for i, t in enumerate(options)]
    report = h.render(h.score(many, cases))
    assert "| t01 | 1 of 2 (50%) | t00 x1 |" in report
    assert "| (18 others) | 18 of 18 (100%) |" in report and "t07" not in report


# --- input that would give a tidy but meaningless report ---------------------------------------------

@pytest.mark.parametrize("cases, message", [
    ([], "no cases"),
    ([case("1", "STAT"), case("1", "URGENT")], "case 2 repeats"),
    ([h.Case(" ", "s", one("STAT"))], "empty id"),
    ([h.Case("1", "  ", one("STAT"))], "empty state"),
    ([case("1", "Stat")], "its baseline has"),
    ([case("1", "STAT", "NOW")], "its label has"),
    ([h.Case("1", "s", one("a"), options={"a": "only"})], "nothing to choose"),
])
def test_bad_input_is_refused(cases, message):
    with pytest.raises(ValueError, match=message):
        h.check(TRIAGE, cases)


def test_options_that_all_count_as_the_same_outcome_are_refused():
    same = h.Decision("x", "X", "?", {"a": "a", "b": "b"}, outcomes={"a": "flag", "b": "flag"})
    with pytest.raises(ValueError, match="nothing to choose"):
        h.check(same, [h.Case("1", "s", one("flag"))])


def test_an_error_names_a_position_not_an_id():
    with pytest.raises(ValueError) as e:
        h.check(TRIAGE, [case("00000001", "STAT"), case("00000001", "STAT")])
    assert "00000001" not in str(e.value)


# --- asking ------------------------------------------------------------------------------------------

@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setenv("TRIAGE_DECISION_URL", "http://127.0.0.1:9/v1/systemone")
    monkeypatch.setenv("TRIAGE_DECISION_MODEL", "m")


def _transport(reply, seen):
    def handle(request):
        seen.append(json.loads(request.content))
        return reply(len(seen))
    return httpx.MockTransport(handle)


def _ok(_n=None, probabilities=None):
    return httpx.Response(200, json={"answers": {"decision": {"probabilities": probabilities or tiers(0.7, 0.2, 0.1)}}})


def test_every_case_is_asked_with_its_own_table(endpoint):
    seen: list[dict] = []
    cases = [case("1", "STAT"), h.Case("2", "state 2", one("a"), options={"a": "one", "b": "two"})]
    answers = asyncio.run(h.ask(TRIAGE, cases, transport=_transport(
        lambda n: _ok() if n == 1 else _ok(probabilities={"a": 0.9, "b": 0.1}), seen)))
    assert [a["STAT"] if "STAT" in a else a["a"] for a in answers] == [0.7, 0.9]
    asked = [body["questions"]["decision"] for body in seen]
    assert [a["criteria"] for a in asked] == [TIERS, {"a": "one", "b": "two"}]
    assert [body["state"] for body in seen] == ["state of 1", "state 2"]


def test_one_failed_call_is_a_gap_not_the_end(endpoint):
    answers = asyncio.run(h.ask(TRIAGE, [case(str(i), "STAT") for i in range(4)], transport=_transport(
        lambda n: httpx.Response(500) if n == 1 else _ok(), [])))
    assert answers[0] is None and len(answers) == 4 and all(answers[1:])


@pytest.mark.parametrize("total, asked", [(40, h.GIVE_UP_AFTER), (3, 3)])
def test_a_model_that_never_answers_is_not_a_comparison(endpoint, total, asked):
    """Zero usable answers must not become a report that reads as "the model abstained"."""
    seen: list[dict] = []
    with pytest.raises(h.NoAnswers):
        asyncio.run(h.ask(TRIAGE, [case(str(i), "STAT") for i in range(total)],
                          transport=_transport(lambda n: httpx.Response(503), seen)))
    assert len(seen) == asked

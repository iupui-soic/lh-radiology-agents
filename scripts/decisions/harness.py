"""Offline evaluation of decision models (#142 step 3): ask a model about a list of cases and score it
beside the deterministic code it might help.

A spike (#143 to #146) describes one `Decision`, the question and its fixed option table, and lists
its `Case`s: what the model is shown, what today's deterministic code answers (the baseline), and the
right answer where one is known (the label). This module asks the model about every case through the
shared client (`radagent_common.decision_client`) and reports

* how often the model agrees with the baseline at each abstain threshold, and who is right when a
  label exists;
* the cases where they differ, by id, for reading by hand;
* calibration: whether an answer given 0.8 is right about 80 times in 100.

Without a model it scores the baseline alone. `evaluate.py` is the command, and
`docs/decision-models.md` says how to read the numbers and how to add a decision.

Two rules hold for everything this module produces. What the model was shown is never written or
printed. The printed report holds counts only, so it can go into an issue as it is; case ids go to the
result files, because a cohort study id is data under the PhysioNet DUA.

Offline only: no agent and no workflow imports this, and it changes nothing a deployment does.
"""
from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from radagent_common.decision_client import choose

# A model that fails this many cases in a row from the start is down or misconfigured, not abstaining.
GIVE_UP_AFTER = 5
_CALIBRATION_BINS = 10


class NoAnswers(Exception):
    """The model is configured but gave no usable answer, so there is nothing to compare."""


@dataclass(frozen=True)
class Decision:
    """One choose-among-options question, as a spike wants to ask it."""

    name: str
    prefix: str                  # env prefix of the endpoint, as decision_client.choose() takes it
    question: str
    options: Mapping[str, str]   # {option id: one-line purpose}; a Case may bring its own table
    # What an option counts as when it is compared. An option not listed stands for itself. #145
    # offers five readings of a report but compares two: "asserted" and "uncertain" are both a flag.
    outcomes: Mapping[str, str] = field(default_factory=dict)
    max_picks: int = 1           # how many options a caller would act on (#143 takes up to 3)
    thresholds: tuple[float, ...] = (0.5, 0.6, 0.7, 0.8, 0.9, 0.95)

    def outcome(self, option_id: str) -> str:
        return self.outcomes.get(option_id, option_id)


@dataclass(frozen=True)
class Case:
    """One thing to decide. Answers are sets of outcomes, so a baseline that returns several tools
    (or none, the empty set) is as easy to say as one that returns a single tier."""

    id: str                                    # unique; goes to the result files, never to the report
    state: str                                 # what the model is shown; never written or printed
    baseline: frozenset[str]                   # what the deterministic code answers
    label: frozenset[str] | None = None        # the right answer, where one is known
    study: str | None = None                   # groups several cases of one study; the id by default
    options: Mapping[str, str] | None = None   # this case's own option table

    @property
    def study_key(self) -> str:
        return self.study or self.id


def check(decision: Decision, cases: Sequence[Case]) -> None:
    """Refuse input that would produce a tidy but meaningless report. Positions, not ids, are named."""
    if not cases:
        raise ValueError("there are no cases")
    seen: set[str] = set()
    for n, case in enumerate(cases, 1):
        if not case.id.strip() or not case.state.strip():
            raise ValueError(f"case {n} has an empty id or an empty state")
        if case.id in seen:
            raise ValueError(f"case {n} repeats an earlier case's id")
        seen.add(case.id)
        # An answer no option stands for can never be agreed with: a typo here would read as a model
        # that is always wrong. With one possible answer it could only ever agree.
        possible = {decision.outcome(o) for o in (case.options or decision.options)}
        if len(possible) < 2:
            raise ValueError(f"case {n} offers nothing to choose between")
        for what, answer in (("baseline", case.baseline), ("label", case.label or frozenset())):
            unknown = sorted(answer - possible)
            if unknown:
                raise ValueError(f"case {n}: its {what} has {unknown}, which no option stands for")


async def ask(decision: Decision, cases: Sequence[Case], *,
              transport=None) -> list[dict[str, float] | None]:
    """Each case's option probabilities, in order, one call at a time. None where the call failed or
    the answer was unusable (the client logs why). `transport` exists for tests."""
    answers: list[dict[str, float] | None] = []
    for case in cases:
        answers.append(await choose(decision.prefix, state=case.state, question=decision.question,
                                    options=case.options or decision.options, transport=transport))
        if not any(answers) and len(answers) in (GIVE_UP_AFTER, len(cases)):
            raise NoAnswers(f"the first {len(answers)} of {len(cases)} cases got no usable answer")
    return answers


def by_outcome(decision: Decision, probabilities: Mapping[str, float]) -> dict[str, float]:
    """Option probabilities added up into outcome probabilities. Sums are rounded, because 0.1 + 0.7 is
    0.7999999999999999 and would miss a 0.8 threshold; an option that stands alone is left as it came."""
    parts: dict[str, list[float]] = {}
    for option_id, p in probabilities.items():
        parts.setdefault(decision.outcome(option_id), []).append(p)
    return {outcome: ps[0] if len(ps) == 1 else round(math.fsum(ps), 9) for outcome, ps in parts.items()}


def picks(probabilities: Mapping[str, float], threshold: float, limit: int = 1) -> frozenset[str]:
    """What a caller would act on: up to `limit` outcomes, each at or above `threshold`. Empty means
    the model abstains.

    For one pick this is `decision_client.pick()`, so a threshold chosen here means the same thing in
    the code that later uses it. A tie at the cut-off is dropped, as there: a model that cannot
    separate two options has not decided between them.
    """
    ranked = sorted(probabilities.values(), reverse=True)
    best_left_out = ranked[limit] if len(ranked) > limit else -1.0
    return frozenset(o for o, p in probabilities.items() if p >= threshold and p > best_left_out)


def _fits(answer: frozenset[str], reference: frozenset[str]) -> bool:
    """Everything the answer names is in the reference, and both or neither name something. For
    single answers this is equality. A model held to a few picks can still fit a baseline of five."""
    return answer <= reference and bool(answer) == bool(reference)


def wilson(k: int, n: int) -> tuple[float, float] | None:
    """95% confidence interval of k out of n (Wilson score): honest at the sizes a cohort of 100 gives."""
    if n == 0:
        return None
    z, p = 1.959964, k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def _name(answer: frozenset[str]) -> str:
    return " + ".join(sorted(answer)) or "(nothing)"


def _by_reference(pairs, right) -> list[dict]:
    """One row per reference answer: how many cases, how many were right, what the rest said."""
    rows: dict[frozenset[str], dict] = {}
    for reference, answer in pairs:
        row = rows.setdefault(reference, {"cases": 0, "right": 0, "instead": Counter()})
        row["cases"] += 1
        if right(answer, reference):
            row["right"] += 1
        else:
            row["instead"][_name(answer)] += 1
    ordered = sorted(rows.items(), key=lambda kv: (-kv[1]["cases"], _name(kv[0])))
    return [{"reference": _name(ref), "cases": r["cases"], "right": r["right"],
             "instead": dict(r["instead"].most_common())} for ref, r in ordered]


def calibration(hits: Sequence[tuple[float, bool]]) -> dict:
    """(probability given, was it right) pairs, binned by probability.

    `ece` is the expected calibration error: the gap between the probability given and the share that
    was right, averaged over the bins by size. `brier` is the mean squared error of the probability
    given to the first choice. 0 is perfect for both.
    """
    binned: dict[int, list[tuple[float, bool]]] = {}
    for p, right in hits:
        bin_ = min(int(round(p, 9) * _CALIBRATION_BINS), _CALIBRATION_BINS - 1)
        binned.setdefault(bin_, []).append((p, right))
    bins = [{"from": b / _CALIBRATION_BINS, "to": (b + 1) / _CALIBRATION_BINS, "cases": len(rows),
             "meanProbability": sum(p for p, _ in rows) / len(rows),
             "right": sum(right for _, right in rows)} for b, rows in sorted(binned.items())]
    n = len(hits)
    return {
        "cases": n,
        "bins": bins,
        "ece": sum(abs(b["meanProbability"] * b["cases"] - b["right"]) for b in bins) / n if n else None,
        "brier": sum((p - right) ** 2 for p, right in hits) / n if n else None,
    }


def _verdict(model: frozenset[str], case: Case) -> str:
    if case.label is None:
        return "no label"
    model_right, baseline_right = _fits(model, case.label), _fits(case.baseline, case.label)
    if model_right and baseline_right:
        return "both"
    return "model" if model_right else "baseline" if baseline_right else "neither"


def _first_choices(decision: Decision, cases, answers):
    """(case, outcome probabilities, first choice) for every answered case. The choice is empty on a tie."""
    for case, answer in zip(cases, answers, strict=True):
        if answer is not None:
            probabilities = by_outcome(decision, answer)
            yield case, probabilities, picks(probabilities, 0.0)


def _flag_comparison(labelled, first) -> list[dict]:
    """Compare all three strategies on the same cases, including failures and ties."""
    model_flags = {case.id for case, _, choice in first if "flag" in choice}
    rule_flags = {case.id for case in labelled if "flag" in case.baseline}
    positives = {case.id for case in labelled if "flag" in case.label}
    negatives = {case.id for case in labelled} - positives

    def rate(flags, reference):
        k, n = len(flags & reference), len(reference)
        return {"count": k, "total": n, "ci95": wilson(k, n)}

    return [{"strategy": name, "caught": rate(flags, positives), "falseAlarms": rate(flags, negatives)}
            for name, flags in (("Rules only", rule_flags), ("Model only", model_flags),
                                ("Both together", rule_flags | model_flags))]


def score(decision: Decision, cases: Sequence[Case],
          answers: Sequence[dict[str, float] | None] | None = None) -> dict:
    """The counts, with no case ids in them. `answers` is what `ask()` returned, or None for the
    baseline alone."""
    labelled = [c for c in cases if c.label is not None]
    studies = {c.study_key for c in cases}
    summary: dict = {
        "decision": decision.name,
        "cases": len(cases),
        "studies": len(studies),
        "labelled": len(labelled),
        "baseline": {
            "answers": dict(Counter(_name(c.baseline) for c in cases).most_common()),
            # Exactly the label: a baseline that returns two of three tools has missed one.
            "right": sum(c.baseline == c.label for c in labelled),
            "byLabel": _by_reference([(c.label, c.baseline) for c in labelled], lambda a, r: a == r),
        },
        "model": None,
    }
    if answers is None:
        return summary

    first = list(_first_choices(decision, cases, answers))
    if labelled and decision.name in ("negation", "negation-verification"):
        summary["flagComparison"] = _flag_comparison(labelled, first)
    # Judged against the labels when there are any, else against the baseline. The second measures
    # agreement with the code we have, not correctness, and the report says which it was.
    against = "label" if labelled else "baseline"
    judged = [(case, probabilities, choice, case.label if labelled else case.baseline)
              for case, probabilities, choice in first
              if choice and (case.label is not None or not labelled)]
    rows = []
    for threshold in decision.thresholds:
        acted = [(case, answer) for case, probabilities, _ in first
                 if (answer := picks(probabilities, threshold, decision.max_picks))]
        agree = sum(_fits(answer, case.baseline) for case, answer in acted)
        with_label = [(case, answer) for case, answer in acted if case.label is not None]
        differing = {case.study_key for case, answer in acted if not _fits(answer, case.baseline)}
        rows.append({
            "threshold": threshold,
            "picked": len(acted),
            "abstained": len(first) - len(acted),
            "agree": agree,
            "differ": len(acted) - agree,
            "agreement": agree / len(acted) if acted else None,
            "agreementCi95": wilson(agree, len(acted)),
            "labelled": len(with_label),
            "modelRight": sum(_fits(answer, case.label) for case, answer in with_label),
            "baselineRight": sum(_fits(case.baseline, case.label) for case, _ in with_label),
            "extraPicks": sum(len(answer - case.baseline) for case, answer in acted),
            "missedPicks": sum(len(case.baseline - answer) for case, answer in acted),
            # Out of every study, the ones the model abstained on or failed included (#145).
            "studiesDifferPer100": 100 * len(differing) / len(studies),
        })
    summary["model"] = {
        "answered": len(first),
        "failed": len(cases) - len(first),
        "tied": sum(not choice for _, _, choice in first),
        "maxPicks": decision.max_picks,
        "thresholds": rows,
        "judgedAgainst": against,
        "calibration": calibration([(probabilities[next(iter(choice))], _fits(choice, reference))
                                    for _, probabilities, choice, reference in judged]),
        # Where the model goes when it leaves the baseline: for a flag, missed and extra flags apart (#145).
        "firstChoiceByBaseline": _by_reference(
            [(case.baseline, choice) for case, _, choice in first if choice], _fits),
        "firstChoiceByLabel": _by_reference(
            [(case.label, choice) for case, _, choice in first if choice and case.label is not None], _fits),
        "whoIsRightWhenTheyDiffer": dict(Counter(
            _verdict(choice, case) for case, _, choice in first
            if choice and not _fits(choice, case.baseline))),
    }
    return summary


def case_rows(cases: Sequence[Case], answers=None) -> list[dict]:
    """Every case by id, with the model's raw option probabilities. For the result file only."""
    return [{"id": c.id, "study": c.study_key, "baseline": sorted(c.baseline),
             "label": None if c.label is None else sorted(c.label), "probabilities": answer}
            for c, answer in zip(cases, answers or [None] * len(cases), strict=True)]


def difference_rows(decision: Decision, cases: Sequence[Case], answers=None) -> list[dict]:
    """The cases worth reading by hand, by id, surest model answer first: the model's first choice does
    not fit the baseline, or the baseline is not the label. For the result file only."""
    choices = {case.id: (choice, probabilities) for case, probabilities, choice
               in _first_choices(decision, cases, answers or [None] * len(cases))}
    rows = []
    for case in cases:
        choice, probabilities = choices.get(case.id, (frozenset(), {}))
        model_differs = bool(choice) and not _fits(choice, case.baseline)
        if not model_differs and (case.label is None or case.baseline == case.label):
            continue
        rows.append({
            "id": case.id, "study": case.study_key, "baseline": _name(case.baseline),
            "model": _name(choice) if choice else "",
            "probability": round(probabilities[next(iter(choice))], 4) if choice else "",
            "label": "" if case.label is None else _name(case.label),
            "right": _verdict(choice, case) if model_differs else "",
        })
    return sorted(rows, key=lambda r: (-(r["probability"] or 0.0), r["id"]))


def _share(k: int, n: int) -> str:
    return f"{k} of {n} ({100 * k / n:.0f}%)" if n else "-"


def _table(header: Sequence[str], rows) -> list[str]:
    return ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header),
            *("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows), ""]


def _reference_table(rows: list[dict], reference: str, verdict: str) -> list[str]:
    if len(rows) > 8:   # many possible answers: one line for the ones that were always right
        fine = [r for r in rows if r["right"] == r["cases"]]
        rows = [r for r in rows if r["right"] < r["cases"]]
        if fine:
            total = sum(r["cases"] for r in fine)
            rows.append({"reference": f"({len(fine)} others)", "cases": total, "right": total, "instead": {}})
    return _table([reference, verdict, "said instead"],
                  [(r["reference"], _share(r["right"], r["cases"]),
                    ", ".join(f"{name} x{n}" for name, n in r["instead"].items())) for r in rows])


def _flag_rate(rate: dict) -> str:
    if rate["ci95"] is None:
        return "-"
    low, high = rate["ci95"]
    return f"{_share(rate['count'], rate['total'])}, {100 * low:.0f} to {100 * high:.0f}%"


def render(summary: dict, model: str = "") -> str:
    """The counts as Markdown. Holds no case ids and nothing the model was shown."""
    baseline, n = summary["baseline"], summary["labelled"]
    out = [f"## {summary['decision']}: {summary['cases']} cases, {summary['studies']} studies", "",
           "### Baseline (the deterministic code)", ""]
    if n:
        low, high = wilson(baseline["right"], n)
        out += [f"Right on {_share(baseline['right'], n)} labelled cases, 95% interval {100 * low:.0f} to "
                f"{100 * high:.0f}%.", ""]
        out += _reference_table(baseline["byLabel"], "label", "baseline right")
    else:
        out += ["No labels, so this says what the baseline answers, not whether it is right.", ""]
        out += _table(["answer", "cases"], baseline["answers"].items())
    m = summary["model"]
    if m is None:
        return "\n".join(out + ["No model configured: baseline only."])

    out += [f"### Model{': ' + model if model else ''}", "",
            f"{summary['cases']} cases: {m['answered']} answered, {m['failed']} failed"
            + (f", {m['tied']} tied at the top." if m["tied"] else "."), ""]
    if "flagComparison" in summary:
        out += ["Offline comparison (first choice, 95% Wilson intervals). "
                "Ties and failed calls add no model flag.", ""]
        out += _table(["Strategy", "Findings caught", "False alarms"],
                      [(r["strategy"], _flag_rate(r["caught"]), _flag_rate(r["falseAlarms"]))
                       for r in summary["flagComparison"]])
    header = ["threshold", "picked", "abstained", "agrees with baseline", "95% interval",
              "studies that differ, per 100"]
    header += ["model right", "baseline right, same cases"] if n else []
    header += ["extra picks", "missed picks"] if m["maxPicks"] > 1 else []
    rows = []
    for t in m["thresholds"]:
        ci = t["agreementCi95"]
        row = [f"{t['threshold']:.2f}", t["picked"], t["abstained"], _share(t["agree"], t["picked"]),
               f"{100 * ci[0]:.0f} to {100 * ci[1]:.0f}%" if ci else "", f"{t['studiesDifferPer100']:.1f}"]
        row += [_share(t["modelRight"], t["labelled"]), _share(t["baselineRight"], t["labelled"])] if n else []
        row += [t["extraPicks"], t["missedPicks"]] if m["maxPicks"] > 1 else []
        rows.append(row)
    out += _table(header, rows)

    cal = m["calibration"]
    out += [f"Calibration of the first choice against the {m['judgedAgainst']}"
            + ("" if n else " (agreement, not correctness)") + f", {cal['cases']} cases"
            + (f": expected calibration error {cal['ece']:.3f}, Brier score {cal['brier']:.3f}."
               if cal["cases"] else "."), ""]
    out += _table(["probability given", "cases", "mean", "right"],
                  [(f"{b['from']:.1f} to {b['to']:.1f}", b["cases"], f"{b['meanProbability']:.2f}",
                    _share(b["right"], b["cases"])) for b in cal["bins"]])
    out += ["The model's first choice, whatever its probability:", ""]
    out += _reference_table(m["firstChoiceByBaseline"], "baseline", "model agrees")
    if n:
        out += _reference_table(m["firstChoiceByLabel"], "label", "model right")
    differ = m["whoIsRightWhenTheyDiffer"]
    out += [f"It differs from the baseline on {sum(differ.values())} cases"
            + (". Who is right there: " + ", ".join(f"{who} {k}" for who, k in sorted(differ.items())) + "."
               if differ and n else ".")]
    return "\n".join(out)

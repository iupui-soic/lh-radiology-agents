# Writing a custom verification rule

Report Verification runs two kinds of rules, both owned by the PI:

- **YAML rules** in `agents/report-verification/rules/*.yaml`, for a condition on one or two
  fields. The format is in `agents/report-verification/CLAUDE.md`.
- **Custom rules** in `agents/report-verification/rules/custom/<id>.py`, for anything the YAML
  operators cannot say. This page is about these.

## Every file in `rules/custom/` is live

The engine loads every `.py` file in `rules/custom/` whose name does not start with an underscore,
and calls its `check` on every `report.verify` and every `report.presignCheck`. There is no
registry and no switch. A file that is there runs.

So an example does not belong in that folder. The example that used to sit there
(`example_followup.py`, removed in #187) ran on every report and warned on "No pulmonary nodule."
Keep sketches and examples here in the docs, or in a branch.

## What a WARN costs

A WARN is not a note in a log. `run_rules` sets `requiresHumanReview` for WARN as well as FAIL.
The workflow then holds the study at the sign-off gate. When the hold ends without a corrected
report and there is no critical flag, Communications sends the warning to the referring physician as
ACR Cat2 with its acknowledgement clock. A rule that warns on a normal report costs a radiologist a
hold and a referring physician a notice.

A rule that is about the report itself (a missing section, a draft line left in) does not need the
referring physician once a radiologist has released the hold. Add its id to `ABOUT_THE_REPORT` in
`agents/communications/classifier.py` (#230). Leave out a rule that can change what the physician does
next, such as a side that disagrees or a BI-RADS code out of range. An id that is not there is sent
on, so a new rule does not go quiet by accident.

Use FAIL only for something that must stop the sign-off, as `critical-comm-required` does.

## The shape of a rule

A custom rule is one function. It gets the context and returns an issue or `None`.

```python
def check(ctx: dict) -> dict | None: ...
```

`ctx` has four keys:

| Key | What it holds |
|---|---|
| `report` | The signed report. `report.body` is the parsed narrative: `present`, `text`, `sections`, `laterality`, `biradsAssessment`, `breastDensity`. |
| `impression` | The impression agent's output. This is the AI draft, not what the radiologist signed. |
| `ehrContext` | The EHR packet, for example `medicationFlags.onAnticoagulant`. |
| `aiFindings` | The interpretation tools' findings. |

An issue is a dict with `ruleId`, `severity` (`WARN` or `FAIL`), `message` and `location`. The
message never quotes the report: it travels in A2A messages, and those carry no PHI (golden
rule 2).

## Four habits that keep a rule quiet on a normal report

1. **Stay silent when there is no report text.** Check `report.body.present` first. fhir2 can be
   down, and a rule that fires on absence turns an outage into a wave of holds.
2. **Read what the radiologist signed, not the AI draft.** `signed_text(body)` from
   `rules.report_body` returns the IMPRESSION and RECOMMENDATION sections, or the narrative
   without INDICATION, HISTORY, TECHNIQUE and COMPARISON when the report has neither header
   (#179). `impression.impressionText` is the draft.
3. **Do not match a bare word.** "No pulmonary nodule." contains "nodule". Use
   `find_asserted_terms` from `radagent_common.negation`, which leaves out a negated mention and
   a rule-out question. When the words name findings, pass `findings=True`: "no edema around the
   nodule" then counts as a nodule. Leave it out for a next step or a side, because "no hematoma
   from the biopsy" recommends no biopsy.
4. **Decide which side a doubt falls on, and say so in the docstring.** A rule that looks for a
   problem should lean toward finding it. A rule that can be silenced by text, such as "the
   report already dealt with this", should lean toward reading less.

## A worked example

This is the removed example, written the way a live rule has to be. It is not in `rules/custom/`
and it does not run. `tests/test_custom_rule_howto.py` in the agent runs this exact block, so the
page cannot drift from the code it describes.

<!-- howto-example:start -->
```python
"""Custom rule: an asserted nodule should carry a follow-up recommendation.

WARN, because it rests on term matching. Leans toward warning: a missed follow-up is the
problem the rule exists for, and an extra WARN costs one look.
"""
from __future__ import annotations

from radagent_common.negation import find_asserted_terms
from rules.report_body import signed_text

_FOLLOWUP_TERMS = ("follow-up", "follow up", "followup", "recommend", "recommended",
                   "surveillance")


def check(ctx: dict) -> dict | None:
    body = (ctx.get("report") or {}).get("body") or {}
    if not body.get("present"):
        return None  # no report text: never fire on absence
    signed = signed_text(body)  # what the radiologist signed, not the AI draft
    if not find_asserted_terms(signed, ("nodule",), findings=True):
        return None  # "No pulmonary nodule." is not a finding
    if find_asserted_terms(signed, _FOLLOWUP_TERMS):
        return None  # a next step is written down
    return {
        "ruleId": "nodule-followup-missing",
        "severity": "WARN",
        "message": "Nodule reported without a follow-up recommendation.",
        "location": "report.body.sections.recommendation",
    }
```
<!-- howto-example:end -->

Whether a nodule needs follow-up depends on its size, its density and the patient's risk, which
term matching cannot judge. That is why this stays an example and is not a rule.

## Before a rule goes in

- **Tests for both directions:** a report that should raise the issue, and the normal report
  that names the same word and should not. Add them to `tests/test_handler.py` through
  `report.verify`, so the rule is tested as the engine runs it.
- **Bump `AGENT_VERSION`** in `handler.py` and the version in
  `contracts/cards/report-verification.json` in the same change. Any edit under `rules/` changes
  what the agent does, and CI checks it (`agent-version-bumps`, #129).
- **Scan the cohort before a deploy.** Run the old and the new image over the showcase reports
  and compare verdicts, printing ids and verdicts only. The deploy note on #214 shows one. A rule
  that looks right on five test sentences can still hold twenty studies.

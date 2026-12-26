# CLAUDE.md — Report Verification Agent

**Engine owner:** Pranathi (lead) · **Rules owner:** Saptarshi (PI)
**Skills:** `report.verify` (post-sign), `report.presignCheck` (pre-sign, advisory, #164) · **Port:** 8105 · **Stage:** Report

## You own
- **Engine (lead):** `rules/engine.py`, `handler.py`, `server.py`, `tests/`, card.
- **Rules (PI):** `rules/*.yaml` and `rules/custom/*.py`. Add rules WITHOUT touching the engine.

## Contract
Return shape: `contracts/skills/report.schema.json` (`verificationStatus` PASS|WARN|FAIL,
`requiresHumanReview`, `issues[]` with `ruleId`/`severity`/`message`/`location`).

`report.presignCheck` returns `contracts/skills/report.presignCheck.schema.json`: `draftRead`,
`statusIfSigned` (PASS|WARN|FAIL, present only when the draft was read) and `issues[]` with
`ruleId`/`severity` only. It runs the same rule library through the same context builder as
`report.verify`, on a draft it fetches itself by `report.diagnosticReportId`; report text in the
request (`conclusion`, or a pre-parsed `body`) is refused. An unreadable or empty draft is
`draftRead: false`, never PASS. `tests/test_presign_check.py` pins parity with `report.verify` on the
fixture reports.

The RIS report form asks for it through the Worklist API (`integrations/worklist-api/presign_check.py`)
and the orchestrator (`orchestrator/presign_check.py`), which runs `impression.generate` on the draft
first, so a draft is checked on the inputs its signed report will be verified on.

## Authoring rules (PI)
Declarative YAML (format described below). A rule's `when` describes the **problem** condition; if it
evaluates true, an issue is emitted. Ops: exists, not_exists, empty, non_empty, equals,
not_equals, contains, gt, lt. Paths are dotted and may index lists
(`impression.structuredFindings.0.laterality`). A field that resolves to **null** is treated like a
missing one for equals/not_equals/contains/gt/lt (the rule does not fire), so gt/lt never raise on an
absent parsed field. Complex logic → `rules/custom/<id>.py` with `def check(ctx) -> dict | None`.
Context keys: `report`, `impression`, `ehrContext`, `aiFindings`.

**Every `.py` file in `rules/custom/` is live** (the engine loads them all), so no example or sketch
goes there (#187). The how-to, with a worked example that a test runs, is
`docs/verification-custom-rules.md`.

**Parsed report body (#22).** The handler fetches the finalized report's `conclusion` from fhir2, or
its full text when the report was too long for that field (#168), and
`rules/report_body.py` structures it into `report.body`, so rules can match on:
`report.body.present` (bool — gate custom rules on this so they stay inert when fhir2 gave nothing),
`report.body.laterality` (left|right|bilateral|null), `report.body.sections` (`{findings, impression,
technique, comparison, clinicalHistory, recommendation, notification}` — a CONCLUSION header folds
into `impression`; NOTIFICATION is the MIMIC result-communication section, #92),
`report.body.biradsAssessment` (int, NOT range-clamped — an out-of-range value is left visible so a
validity rule can flag it), `report.body.breastDensity` (A–D), and `report.body.text` (the raw
narrative, for keyword scans). The impression's own laterality is derived from its text into
`impression.derivedLaterality` for the laterality cross-check (the impression agent emits none).

Status: FAIL if any FAIL issue, else WARN if any WARN, else PASS. `requiresHumanReview` is true
for WARN/FAIL.

## v1 vs later
- **v1:** engine + sample YAML rules + custom rules.
- **M2 (#22, done):** `report_body.py` parses the fetched conclusion into `report.body`; the PI rule
  library fires on real reports (laterality mismatch, unflagged critical finding, missing impression
  section, mammography BI-RADS/density checks).
- **M3:** replace the keyword/regex parse with the LLM/structured extraction path (negation-aware);
  richer body sources than the conclusion (e.g. `presentedForm`).

## Versioning: when `AGENT_VERSION` must move (#129)
`AGENT_VERSION` in `handler.py` is stamped on every result this agent returns, so an auditor can
tell which build reached a verdict. It has to move whenever what the agent DOES changes, not only
when the handler file does. For this agent that is any edit under `rules/` (YAML rules, custom
rules, the engine, `report_body.py`) and any edit to the shared
`radagent_common/negation.py`, which decides which findings the rules scan, or
`radagent_common/draft_fields.py`, which decides what `draft-field-left` catches. Bump the minor
(`0.x.0`) and bump the card `contracts/cards/report-verification.json` in the same change;
`validate_contracts.py` fails when the two disagree (#124). Results already stamped with the old
number are never restamped, which is the point: the number marks a boundary, not a build date.

CI enforces it on merge requests (`scripts/check_agent_version_bumps.py`, the `agent-version-bumps`
job): a diff that touches a gated surface without moving the constant fails the pipeline. A
comment, docstring or test-only edit inside a surface is not a behaviour change; excuse it by
naming this agent in a commit message in the range, `[no-behaviour-change: report-verification]`. A bare
token excuses nothing, and a token never excuses an agent it does not name.

## Run / test
`cd agents/report-verification && python -m pytest -q`

## Do NOT touch
Other agents, `orchestrator/`, shared envelope, the A2A factory.

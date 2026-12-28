# Post-ack follow-up check (#139 step 2)

**Off by default.** Nothing below happens unless `FOLLOWUP_CHECK_HOURS` is set on the orchestrator.

## Why

Acknowledging a critical result is not acting on it (SIIM CAIMI26 feedback, #139). The ack loop
(#52) proves that someone saw the result. This check looks for evidence that someone did something
about it.

## What it does

When a study's critical-result loop ends **acknowledged**, the study archives exactly as before and
starts one `FollowUpCheckWorkflow` (workflow id `<study workflow id>-followup`). That workflow:

1. waits `FOLLOWUP_CHECK_HOURS`, counted from the acknowledgement (when this workflow starts), not
   from when the result was communicated;
2. asks fhir2 for the patient's resources of `FOLLOWUP_EVIDENCE_TYPES` last updated since the
   result was communicated, leaving out the study's own order and what is new although nobody
   followed up: a cancelled order, the encounter the RIS keeps with an order, and a visit that
   began before the result;
3. if it finds any, ends with `FOUND` and the references; if it finds none, sends **one** reminder
   to the ordering physician through the same `comms.dispatch` escalation path the sign-off ladder
   uses, on `FOLLOWUP_REMINDER_CHANNELS`, and ends with `NOT_FOUND`;
4. if fhir2 cannot be searched, ends with `CHECK_FAILED` and sends **no** reminder: "could not
   look" is not "nothing found".

An unacknowledged result is not checked (the ack loop has already escalated it), and neither is a
routine one. A result acknowledged between the loop's last check and its escalation is checked: that
escalation pages nobody, and the loop reads the Task once more before it decides (#208). Nor is a
study whose patient was never resolved, the `Patient/UNRESOLVED` placeholder:
fhir2 has no rows for it, which would read as "nothing was done", so `followUp` is `SKIPPED` and
nobody is reminded (#195). The check runs in its own workflow so the study still finishes on time; a
report addendum arriving after archive keeps reaching the dead-letter path, as before.

The answer given on the ack page (#139 step 1) can stop the check: after "Already known, no action
needed" there is nothing to follow up, so `followUp` is `SKIPPED`. After any other answer, or none, the
check runs, because the answer says what was done and the check looks for it in the chart.

## Settings (orchestrator)

| Variable | Default | Meaning |
|---|---|---|
| `FOLLOWUP_CHECK_HOURS` | unset (off) | Hours to wait after the acknowledgement. Must be more than 0 and at most 720 (a month); anything else leaves the check off. |
| `FOLLOWUP_EVIDENCE_TYPES` | `ServiceRequest,Encounter,Procedure` | Which new fhir2 resources count as action. Unknown names are ignored; none valid leaves the check off. |
| `FOLLOWUP_REMINDER_CHANNELS` | `in-app` | Reminder channels, from the escalation contract's list (`in-app`, `email`, `sms`, `pager`, `phone`). |

## What counts, checked on a running OpenMRS

Checked on 2026-12-28 with made-up patients on OpenMRS 2.8.7 with fhir2 4.2.0, the base of the
pinned image. Each step was done by itself, and then the check was asked what it found.

| After the result | Counts as follow-up |
|---|---|
| The RIS and the pipeline: a report opened, saved, signed, amended or deleted, the AI draft, the critical result in the chart, the page to on-call, the acknowledgement | no |
| A new imaging or lab order, also one planned for later | yes |
| A new visit, or a new note in a visit that is still open | yes |
| A visit that was open already ends, by hand or by OpenMRS's nightly task | no |
| An order is cancelled | no |
| An old note is corrected | yes |
| A medicine is started from an old visit note | no, fhir2 shows it as a `MedicationRequest` |
| A procedure | no, this fhir2 has no `Procedure` |

The RIS can also open a report for a patient without an order. It then places the order itself, and
that would count. On this image the page fails, because the concept it uses is not there.

## What the reminder is today

The reminder rides the same `comms.dispatch` escalation path as the sign-off ladder's pages, and
that path does not yet deliver to a person: no channel is connected, so the Communications Agent
answers `SKIPPED`, as it does for the ladder (#227), and the check ends with `NOT_FOUND` and
`reminded: false`. That outcome and the orchestrator's `ESCALATE` log line are the record. Real
delivery (for example into the chart, the way the critical result itself is delivered) is a
Communications Agent change that both the ladder and this check need.

## Decisions still open (PI)

- **The window**: how long after the result is "no action" a finding.
- **What counts as action**: the defaults are the three resource types #139 names, and the table
  above is what they find. Still to decide: whether a medicine that was started or stopped counts,
  and whether a corrected old note should.
- **Which answers stop the check**: today only "Already known, no action needed". A physician who
  answers "patient contacted" is still reminded when nothing of the evidence types is on record.
- **Who is reminded**: the ordering physician, once. Repeats or escalation beyond that are not built.

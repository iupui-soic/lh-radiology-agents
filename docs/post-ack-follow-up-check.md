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
   result was communicated, leaving out the study's own order (the RIS updates it on sign-off);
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

## What the reminder is today

The reminder rides the same `comms.dispatch` escalation path as the sign-off ladder's pages, and
that path does not yet deliver to a person: no channel is connected, so the Communications Agent
answers `SKIPPED`, as it does for the ladder (#227), and the check ends with `NOT_FOUND` and
`reminded: false`. That outcome and the orchestrator's `ESCALATE` log line are the record. Real
delivery (for example into the chart, the way the critical result itself is delivered) is a
Communications Agent change that both the ladder and this check need.

## Decisions still open (PI)

- **The window**: how long after the result is "no action" a finding.
- **What counts as action**: the defaults are the three resource types #139 names. Check them
  against the live fhir2 first: an Encounter or ServiceRequest that the pipeline or the RIS itself
  touches would read as action, and a type this fhir2 build does not expose simply never counts.
- **Which answers stop the check**: today only "Already known, no action needed". A physician who
  answers "patient contacted" is still reminded when nothing of the evidence types is on record.
- **Who is reminded**: the ordering physician, once. Repeats or escalation beyond that are not built.

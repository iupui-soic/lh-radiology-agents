/**
 * Where a study is, in words, for the worklist's Status column (#158).
 *
 * The orchestrator publishes a step at each point a reader acts on, and the Worklist API serves it
 * as `step` (+ `stepRuleIds` when held, `stepDeadline` while a critical result awaits
 * acknowledgement). Before #158 the column was binary ("to read" / "Read") and only changed at
 * ARCHIVED, so a signed study read "to read" until its ack window ended.
 *
 * Held studies carry rule ids only, never report text, and the words for them live here. An id
 * with no entry renders as the id itself, so a rule added later still shows up, just less kindly.
 * ASCII only: the column is plain text, and a non-ASCII glyph is one more thing to mis-encode.
 */
import type { WorklistItem } from './types';

/** Steps after the sign: no reading left to do, so the row sinks below unread work, as a finished
 *  read does (#108). AI_DRAFT_READY is before the sign and stays in the unread block. Keep in step
 *  with `_POST_SIGN_STEPS` in integrations/worklist-api/main.py. */
export const POST_SIGN_STEPS: ReadonlySet<string> = new Set(['SIGNED', 'HELD', 'AWAITING_ACK']);

/** #159: ris-sign-bridge refused the study's RIS sign, so the sign is in the RIS and nowhere else.
 *  The study still needs its radiologist, so it stays in the unread block, even on a row a
 *  rehearsal's workflow already archived. Same rule as the API's sort. */
export const SIGN_REFUSED = 'SIGN_REFUSED';

export function isPastSign(item: Pick<WorklistItem, 'readState' | 'step'>): boolean {
  if (item.step === SIGN_REFUSED) return false;
  return Boolean(item.readState) || POST_SIGN_STEPS.has(item.step ?? '');
}

/** Plain words for the bridge's refusal codes (scripts/mimic/ris_sign_bridge.py), each with the
 *  remedy from the run-book (docs/showcase-runbook.md, section 6). */
export const REFUSAL_WORDS: Readonly<Record<string, string>> = {
  impression_missing: 'the signed report has no impression; restage and sign again with one',
  stale_final: 'the chart already has a final report from a rehearsal; restage and sign again',
};

/** Where the Status column's "run-book" link goes on a refused sign: section 6 of the run-book,
 *  which says what each reason means and how to fix it. The double hyphen is GitLab's: it turns
 *  each space of "takes / sessions" into a hyphen after dropping the slash. With one hyphen the
 *  link opened the run-book at the top (found on the demo host, 2026-12-07). */
export const RUNBOOK_SIGN_REFUSED_URL =
  'https://gitlab.com/librehealth/radiology/lh-radiology-agents/-/blob/main/docs/showcase-runbook.md#6-reset-between-takes--sessions';

export function refusalWords(reason: string | null | undefined): string {
  return (reason && REFUSAL_WORDS[reason]) || reason || 'the sign bridge refused it';
}

/** Plain words for the report-verification rule ids (agents/report-verification/rules). */
export const RULE_WORDS: Readonly<Record<string, string>> = {
  'critical-comm-required': 'critical result not documented as communicated',
  'critical-finding-unflagged': 'critical finding in the report is not flagged',
  'impression-section-present': 'findings with no impression',
  'empty-impression': 'no impression text',
  'laterality-consistency': 'left/right differs between report and impression',
  'mammo-actionable-needs-followup': 'actionable BI-RADS with no follow-up',
  'mammo-density-stated': 'breast density not stated',
  'mammo-birads-code-valid': 'BI-RADS code out of range',
  'anticoagulant-bleed-unaddressed': 'bleed on an anticoagulated patient not addressed',
  'nodule-followup-missing': 'nodule with no follow-up recommendation',
};

export function ruleWords(ruleIds: readonly string[] | null | undefined): string {
  const words = (ruleIds ?? []).map((id) => RULE_WORDS[id] ?? id);
  return words.length > 0 ? words.join('; ') : 'verification needs review';
}

function formatMinutes(minutes: number): string {
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest > 0 ? `${hours} h ${rest} min` : `${hours} h`;
}

/** "ack due in 47 min" / "ack due now" / "ack overdue by 12 min", against `nowMs`. A missing or
 *  unparseable deadline says only that an ack is awaited: never a made-up time. */
export function formatAckTimeLeft(deadline: string | null | undefined, nowMs: number): string {
  const due = deadline ? Date.parse(deadline) : NaN;
  if (Number.isNaN(due)) return 'awaiting ack';
  const minutes = Math.round((due - nowMs) / 60000);
  if (minutes === 0) return 'ack due now';
  return minutes > 0 ? `ack due in ${formatMinutes(minutes)}` : `ack overdue by ${formatMinutes(-minutes)}`;
}

export type StatusKind = 'sign-refused' | 'read' | 'held' | 'awaiting-ack' | 'signed' | 'to-read';

export interface StudyStatus {
  kind: StatusKind;
  label: string;
  /** AWAITING_ACK past its deadline. */
  overdue?: boolean;
}

/** The Status column's content. A refused sign comes first (#159): an archived row with one is the
 *  stale-final case, where "Read" is exactly what hid the lost sign. Then readState: a finished
 *  read is "Read" whatever step was last published (the API clears the step at ARCHIVED, but an
 *  older response may not). */
export function statusFor(item: WorklistItem, nowMs: number): StudyStatus {
  if (item.step === SIGN_REFUSED) {
    return { kind: 'sign-refused', label: `Sign not received: ${refusalWords(item.stepReason)}` };
  }
  if (item.readState) return { kind: 'read', label: 'Read' };
  switch (item.step) {
    case 'HELD':
      return { kind: 'held', label: `Held: ${ruleWords(item.stepRuleIds)}` };
    case 'AWAITING_ACK': {
      const timeLeft = formatAckTimeLeft(item.stepDeadline, nowMs);
      return { kind: 'awaiting-ack', label: `Critical result sent, ${timeLeft}`,
               overdue: timeLeft.startsWith('ack overdue') };
    }
    case 'SIGNED':
      return { kind: 'signed', label: 'Signed, verifying' };
    case 'AI_DRAFT_READY':
      return { kind: 'to-read', label: 'to read (AI draft ready)' };
    default:
      return { kind: 'to-read', label: 'to read' };
  }
}

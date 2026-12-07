import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import {
  formatAckTimeLeft,
  isPastSign,
  REFUSAL_WORDS,
  RULE_WORDS,
  RUNBOOK_SIGN_REFUSED_URL,
  ruleWords,
  statusFor,
} from '../stepStatus';
import type { WorklistItem } from '../types';

const NOW = Date.parse('2026-11-28T10:00:00Z');

const item = (overrides: Partial<WorklistItem> = {}): WorklistItem => ({
  orthancStudyId: 'o-1',
  studyInstanceUID: 'uid-1',
  accessionNumber: 'ACC-1',
  modality: 'CR',
  studyDescription: 'CHEST',
  studyDate: '20261128',
  numberOfInstances: 2,
  priorityTier: 'STAT',
  priorityScore: 90,
  workflowId: 'wf_1',
  assignment: null,
  ...overrides,
});

describe('statusFor (#158)', () => {
  it('says "to read" with nothing published, and notes a waiting AI draft', () => {
    expect(statusFor(item(), NOW)).toEqual({ kind: 'to-read', label: 'to read' });
    expect(statusFor(item({ step: 'AI_DRAFT_READY' }), NOW)).toEqual(
      { kind: 'to-read', label: 'to read (AI draft ready)' });
  });

  it('says a signed study is being verified', () => {
    expect(statusFor(item({ step: 'SIGNED' }), NOW).label).toBe('Signed, verifying');
  });

  it('says why a study is held, in words', () => {
    const s = statusFor(item({ step: 'HELD',
      stepRuleIds: ['critical-comm-required', 'impression-section-present'] }), NOW);
    expect(s.kind).toBe('held');
    expect(s.label).toBe(
      'Held: critical result not documented as communicated; findings with no impression');
  });

  it('shows the time left on an acknowledgement, and when it is overdue', () => {
    const due = statusFor(item({ step: 'AWAITING_ACK', stepDeadline: '2026-11-28T10:47:00Z' }), NOW);
    expect(due).toEqual({ kind: 'awaiting-ack', label: 'Critical result sent, ack due in 47 min',
                          overdue: false });
    const late = statusFor(item({ step: 'AWAITING_ACK', stepDeadline: '2026-11-28T09:48:00Z' }), NOW);
    expect(late.label).toBe('Critical result sent, ack overdue by 12 min');
    expect(late.overdue).toBe(true);
  });

  it('lets a finished read win over any step left behind', () => {
    expect(statusFor(item({ readState: 'ARCHIVED', step: 'AWAITING_ACK' }), NOW).label).toBe('Read');
  });
});

describe('ruleWords', () => {
  it('falls back to the id for a rule it has no words for, and never renders empty', () => {
    expect(ruleWords(['a-rule-added-later'])).toBe('a-rule-added-later');
    expect(ruleWords([])).toBe('verification needs review');
    expect(ruleWords(undefined)).toBe('verification needs review');
  });

  it('has words for every rule in the verifier library', () => {
    // The rule ids in agents/report-verification/rules at #158. A rule added later still renders
    // (as its id); this list is the reminder to give it words.
    expect(Object.keys(RULE_WORDS).sort()).toEqual([
      'anticoagulant-bleed-unaddressed', 'critical-comm-required', 'critical-finding-unflagged',
      'empty-impression', 'impression-section-present', 'laterality-consistency',
      'mammo-actionable-needs-followup', 'mammo-birads-code-valid', 'mammo-density-stated',
      'nodule-followup-missing',
    ]);
  });
});

describe('formatAckTimeLeft', () => {
  it('formats minutes, hours, now, and an unusable deadline without inventing a time', () => {
    expect(formatAckTimeLeft('2026-11-28T10:00:20Z', NOW)).toBe('ack due now');
    expect(formatAckTimeLeft('2026-11-28T12:05:00Z', NOW)).toBe('ack due in 2 h 5 min');
    expect(formatAckTimeLeft('2026-11-29T10:00:00Z', NOW)).toBe('ack due in 24 h');
    expect(formatAckTimeLeft(null, NOW)).toBe('awaiting ack');
    expect(formatAckTimeLeft('soon', NOW)).toBe('awaiting ack');
  });
});

describe('isPastSign', () => {
  it('is true from the sign onwards and false before it', () => {
    expect(isPastSign({ readState: null, step: 'AI_DRAFT_READY' })).toBe(false);
    expect(isPastSign({ readState: null, step: null })).toBe(false);
    for (const step of ['SIGNED', 'HELD', 'AWAITING_ACK']) {
      expect(isPastSign({ readState: null, step })).toBe(true);
    }
    expect(isPastSign({ readState: 'ARCHIVED', step: null })).toBe(true);
  });
});


describe('a refused sign (#159)', () => {
  it('says the sign was not received, and why, in words', () => {
    const status = statusFor(item({ step: 'SIGN_REFUSED', stepReason: 'impression_missing' }), NOW);
    expect(status.kind).toBe('sign-refused');
    expect(status.label).toBe(`Sign not received: ${REFUSAL_WORDS.impression_missing}`);
  });

  it('wins over readState: an archived row with a refused sign is the stale-final case', () => {
    const status = statusFor(
      item({ readState: 'ARCHIVED', step: 'SIGN_REFUSED', stepReason: 'stale_final' }), NOW);
    expect(status.kind).toBe('sign-refused');
    expect(status.label).toContain('restage');
  });

  it('shows an unknown reason as its code, and a missing one generically', () => {
    expect(statusFor(item({ step: 'SIGN_REFUSED', stepReason: 'new_reason' }), NOW).label)
      .toBe('Sign not received: new_reason');
    expect(statusFor(item({ step: 'SIGN_REFUSED' }), NOW).label)
      .toBe('Sign not received: the sign bridge refused it');
  });

  it('is never past the sign, archived or not', () => {
    expect(isPastSign({ readState: null, step: 'SIGN_REFUSED' })).toBe(false);
    expect(isPastSign({ readState: 'ARCHIVED', step: 'SIGN_REFUSED' })).toBe(false);
  });

  it('links to a heading the run-book really has', () => {
    // GitLab's heading id: lower case, punctuation dropped, then EACH space becomes a hyphen, so
    // "takes / sessions" keeps two. A link with one opened the run-book at the top.
    // __dirname, not import.meta.url: under happy-dom the module URL is not a file: URL.
    const runbook = readFileSync(join(__dirname, '../../../../docs/showcase-runbook.md'), 'utf8');
    const headingId = (line: string) =>
      line.replace(/^#+ /, '').trim().toLowerCase().replace(/[^\w\- ]/g, '').replace(/ /g, '-');
    const ids = runbook.split('\n').filter((line) => /^#{1,6} /.test(line)).map(headingId);

    const [page, anchor] = RUNBOOK_SIGN_REFUSED_URL.split('#');
    expect(page.endsWith('/docs/showcase-runbook.md')).toBe(true);
    expect(ids).toContain(anchor);
  });
});

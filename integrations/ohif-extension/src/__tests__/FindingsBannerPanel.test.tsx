/**
 * FindingsBannerPanel render tests (#154).
 *
 * The panel leads with the finding, not the model: each positive card is the finding's name
 * (`display`) and a result line, critical heads come first with the word "Critical", negative
 * screens are listed in one line, and the numbers (tool id, p, raw, op) are composed from the
 * fields into one collapsed "Model details" row. Since interpretation 1.2.0 the label carries no
 * numbers, so nothing here may depend on parsing it.
 *
 *   * COMPLETE            -> card: name + "Screen positive[, N.Nx the operating point]"
 *   * STUBBED with a score -> "Negative: <names>"
 *   * STUBBED, no score    -> silent (could not look; not a claim)
 *   * ERROR                -> subdued "AI scan incomplete" under the name
 *   * loading / 404 / null -> subdued hint, no card
 */
import * as React from 'react';
import { describe, expect, it } from 'vitest';
import { render, screen, waitFor, cleanup } from '@testing-library/react';

import { FindingsBannerPanel } from '../components/FindingsBannerPanel';
import type { FindingsResponse } from '../api/findingsClient';

const finding = (overrides: Partial<FindingsResponse['findings'][number]> = {}) => ({
  toolId: 'pneumothorax-detect',
  label: 'Pneumothorax; screening signal only, not a read',
  display: 'Pneumothorax',
  critical: true,
  confidence: 0.51,
  rawScore: 0.0298,
  opThreshold: 0.0098,
  evidenceRef: 'orthanc:instance/i-1',
  status: 'COMPLETE',
  ...overrides,
});

const response = (findings: FindingsResponse['findings']): FindingsResponse => ({
  studyInstanceUID: 'uid-1',
  workflowId: 'wf-1',
  findings,
  overallStatus: findings.some((f) => f.status === 'COMPLETE') ? 'COMPLETE' : 'STUBBED',
  generatedAt: '2026-08-09T12:00:00Z',
  updatedAt:   '2026-08-09T12:00:00Z',
});

const fetchOk =
  (body: FindingsResponse | null) =>
  async (_uid: string, _signal?: AbortSignal): Promise<FindingsResponse | null> =>
    body;

const show = async (findings: FindingsResponse['findings']) => {
  render(<FindingsBannerPanel studyInstanceUID="uid-1" fetchImpl={fetchOk(response(findings))} />);
  await waitFor(() => screen.getByTestId('lhrad-findings-disclaimer'));
};

const effusion = (overrides: Partial<FindingsResponse['findings'][number]> = {}) =>
  finding({
    toolId: 'effusion-detect', label: 'Pleural effusion; screening signal only, not a read',
    display: 'Pleural effusion', critical: false, confidence: 0.77, rawScore: 0.531,
    opThreshold: 0.103, ...overrides,
  });

describe('FindingsBannerPanel', () => {
  afterEach(cleanup);

  it('leads each card with the finding name and a result line, not the tool id or numbers', async () => {
    await show([finding()]);
    const card = screen.getByTestId('lhrad-finding-complete');
    expect(card.textContent).toContain('Pneumothorax');
    // raw 0.0298 / op 0.0098 = 3.04
    expect(card.textContent).toContain('Screen positive, 3.0× the operating point');
    expect(card.textContent).not.toContain('pneumothorax-detect');
    expect(card.textContent).not.toContain('p=');
  });

  it('puts the numbers in one collapsed Model details row, composed from the fields', async () => {
    await show([finding(), effusion()]);
    const details = screen.getByTestId('lhrad-findings-details');
    expect(details.tagName).toBe('DETAILS');
    expect(details.hasAttribute('open')).toBe(false); // collapsed until the reader opens it
    expect(details.textContent).toContain('Model details');
    expect(details.textContent).toContain('pneumothorax-detect · p=0.51 · raw 0.0298 · op 0.00980');
    expect(details.textContent).toContain('effusion-detect · p=0.77 · raw 0.531 · op 0.103');
  });

  it('lists critical heads first, marked with the word, not only colour', async () => {
    await show([effusion(), finding()]); // producer order: effusion first
    const cards = screen.getAllByTestId('lhrad-finding-complete');
    expect(cards.map((c) => c.getAttribute('data-tool-id'))).toEqual([
      'pneumothorax-detect', 'effusion-detect']);
    expect(cards[0].getAttribute('data-critical')).toBe('true');
    expect(cards[0].textContent).toContain('Critical');
    expect(cards[1].getAttribute('data-critical')).toBe('false');
    expect(screen.getAllByTestId('lhrad-finding-critical-tag')).toHaveLength(1);
  });

  it('lists the heads that ran and screened negative, so no card is not read as not run', async () => {
    await show([
      effusion(),
      finding({ toolId: 'edema-detect', display: 'Pulmonary edema', critical: false,
                status: 'STUBBED', confidence: null, rawScore: 0.004, opThreshold: 0.05,
                label: 'Pulmonary edema screening negative; model ran, no finding at threshold -- screening signal only, not a read' }),
      // could not look (no score): silent, not listed as negative
      finding({ toolId: 'pe-detect', display: null, critical: null, label: '',
                status: 'STUBBED', confidence: null, rawScore: null, opThreshold: null }),
    ]);
    expect(screen.getByTestId('lhrad-findings-negative').textContent).toBe('Negative: Pulmonary edema');
    expect(screen.getByTestId('lhrad-findings-details').textContent).toContain(
      'edema-detect · raw 0.00400 · op 0.0500');
  });

  it('shows the disclaimer once for the panel, not once per card', async () => {
    await show([finding(), effusion()]);
    expect(screen.getAllByText(/not a radiologist read/)).toHaveLength(1);
  });

  it('has no fixed minimum width, so cards wrap inside the side panel', async () => {
    await show([finding()]);
    const panel = screen.getByTestId('lhrad-findings-banner-panel');
    expect(panel.style.minWidth).toBe('');
    expect(panel.style.width).toBe('100%');
  });

  it('names a referral-style 1.1.0 finding by its leading words, and says "Screen positive" without a margin', async () => {
    await show([finding({ display: undefined, critical: undefined, rawScore: null,
                          opThreshold: null, label: 'Suspected foo (referral reason)' })]);
    const card = screen.getByTestId('lhrad-finding-complete');
    expect(card.textContent).toBe('Suspected fooScreen positive');
    expect(card.getAttribute('data-critical')).toBe('false');
  });

  // Findings stored before interpretation 1.2.0 (#154): no display, no critical, and a label that
  // carries the numbers and the disclaimer. These are the real 1.1.0 label shapes.
  const LEGACY_POSITIVE =
    'Pneumothorax (screening p=0.51, raw 0.0298 vs op 0.0098); screening signal only, not a read';
  const LEGACY_NEGATIVE =
    'Pulmonary edema screening negative (p=0.12 < 0.5, raw 0.004 vs op 0.05); ' +
    'model ran, no finding at threshold -- screening signal only, not a read';

  it('names a stored 1.1.0 positive by the finding, not by its whole label', async () => {
    await show([finding({ display: undefined, critical: undefined, label: LEGACY_POSITIVE })]);
    const card = screen.getByTestId('lhrad-finding-complete');
    expect(card.textContent).toBe('PneumothoraxScreen positive, 3.0× the operating point');
    // critical is absent on a 1.1.0 finding, and the panel does not guess it
    expect(card.getAttribute('data-critical')).toBe('false');
    expect(screen.queryByTestId('lhrad-finding-critical-tag')).toBeNull();
    expect(screen.getByTestId('lhrad-findings-banner-panel').textContent).not.toContain('screening p=');
  });

  it('lists a stored 1.1.0 negative by the finding, not by its whole label', async () => {
    await show([
      finding({ display: undefined, critical: undefined, label: LEGACY_POSITIVE }),
      finding({ toolId: 'edema-detect', display: undefined, critical: undefined,
                status: 'STUBBED', confidence: null, rawScore: 0.004, opThreshold: 0.05,
                label: LEGACY_NEGATIVE }),
    ]);
    expect(screen.getByTestId('lhrad-findings-negative').textContent).toBe('Negative: Pulmonary edema');
  });

  it('a study with only an unscored STUBBED finding shows the empty hint', async () => {
    render(
      <FindingsBannerPanel
        studyInstanceUID="uid-1"
        fetchImpl={fetchOk(response([finding({ status: 'STUBBED', rawScore: null, confidence: null })]))}
      />,
    );
    await waitFor(() => screen.getByTestId('lhrad-findings-empty'));
    expect(screen.queryByTestId('lhrad-finding-complete')).toBeNull();
  });

  it('renders a subdued ERROR under the finding name, with no numbers', async () => {
    await show([finding({ status: 'ERROR', label: 'screening model failed: RuntimeError',
                          confidence: null, rawScore: null, opThreshold: null })]);
    const err = screen.getByTestId('lhrad-finding-error');
    expect(err.textContent).toContain('Pneumothorax');
    expect(err.textContent).toContain('AI scan incomplete');
    expect(err.textContent).not.toContain('RuntimeError');
  });
});

// Ambient afterEach comes from Vitest globals config, same as WorkList.test.tsx.
declare const afterEach: (fn: () => void) => void;

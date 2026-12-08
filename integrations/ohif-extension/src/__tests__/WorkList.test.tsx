/**
 * WorkList component render tests.
 *
 * Verifies the pieces that don't depend on OHIF being present:
 *   * loads via injected fetch, renders rows in priority order
 *   * error state renders when Worklist API returns 503
 *   * empty state renders when Worklist API returns 0 items
 *   * clicking a row calls onOpenStudy with the right UID
 *   * `data-priority-tier` attribute is set so visual styling can key off it
 *
 * Not covered here (deferred to Docker smoke test):
 *   * OHIF's customRoutes extension point mounts this at /reading (see index.ts preRegistration)
 *   * The 30 s refresh interval — asserting on timers with happy-dom is finicky
 *     and the risk/reward isn't there for a first MR
 *
 * All renders are wrapped in <MemoryRouter> because WorkList calls
 * `useNavigate()` at render time (see WorkList.tsx file-header comment for why);
 * without a Router in the tree the hook throws. The renderWithRouter helper
 * keeps every render() call inside the same MemoryRouter context so the
 * tests match how the component is used in production (mounted inside OHIF's
 * BrowserRouter via customRoutes).
 */
import * as React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { act, render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import { WorkList } from '../components/WorkList';
import type { WorklistItem } from '../types';
import { RUNBOOK_SIGN_REFUSED_URL } from '../stepStatus';

const item = (overrides: Partial<WorklistItem> = {}): WorklistItem => ({
  orthancStudyId: 'o-1',
  studyInstanceUID: 'uid-1',
  accessionNumber: 'ACC-1',
  modality: 'CT',
  studyDescription: 'CT CHEST',
  studyDate: '20260710',
  numberOfInstances: 100,
  priorityTier: 'ROUTINE',
  priorityScore: 50,
  workflowId: null,
  assignment: null,
  ...overrides,
});

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status });

// Patch global fetch for each test.
const withFetch = (
  handler: (url: RequestInfo | URL, init?: RequestInit) => Promise<Response>,
) => {
  vi.stubGlobal('fetch', vi.fn(handler));
};

/** Mount the component inside a MemoryRouter so useNavigate() resolves.
 *  See file-header comment for rationale. */
const renderWithRouter = (ui: React.ReactElement) =>
  render(<MemoryRouter>{ui}</MemoryRouter>);

afterEach(() => {
  vi.unstubAllGlobals();
  cleanup();
});

describe('<WorkList />', () => {
  it('marks a read study and leaves an unread one alone (#108)', async () => {
    // The #108 defect: before the read-state publish existed, a signed and archived study
    // rendered byte-identically to one still waiting to be read.
    withFetch(async () =>
      jsonResponse({
        generatedAt: '2026-08-07T19:11Z',
        items: [
          item({ studyInstanceUID: 'unread' }),
          item({ studyInstanceUID: 'done', readState: 'ARCHIVED', readAt: '2026-08-07T19:11:42Z' }),
        ],
      }),
    );
    renderWithRouter(<WorkList />);
    await waitFor(() =>
      expect(screen.queryByTestId('lhrad-worklist-loading')).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId('lhrad-row-done').getAttribute('data-read-state')).toBe('ARCHIVED');
    expect(screen.getByTestId('lhrad-row-unread').getAttribute('data-read-state')).toBe('');
    // The word, not just the styling: colour alone would not survive a screenshot in greyscale
    // and would tell a colour-blind reader nothing.
    expect(screen.getByTestId('lhrad-row-done').textContent).toContain('Read');
    expect(screen.getByTestId('lhrad-row-unread').textContent).toContain('to read');
  });

  it('shows a held study with its rule in words, and the time left on a critical ack (#158)', async () => {
    // Before #158 both rows read "to read" until ARCHIVED: up to 60 min (Cat1) after the sign,
    // and indefinitely while held.
    const inMinutes = (m: number) => new Date(Date.now() + m * 60000 + 20000).toISOString();
    withFetch(async () =>
      jsonResponse({
        generatedAt: '2026-11-28T10:00Z',
        items: [
          item({ studyInstanceUID: 'held', step: 'HELD', stepRuleIds: ['critical-comm-required'] }),
          item({ studyInstanceUID: 'acking', step: 'AWAITING_ACK', stepDeadline: inMinutes(47) }),
        ],
      }),
    );
    renderWithRouter(<WorkList />);
    await waitFor(() =>
      expect(screen.queryByTestId('lhrad-worklist-loading')).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId('lhrad-row-held').getAttribute('data-step')).toBe('HELD');
    expect(screen.getByTestId('lhrad-status-held').textContent).toBe(
      'Held: critical result not documented as communicated');
    expect(screen.getByTestId('lhrad-status-acking').textContent).toBe(
      'Critical result sent, ack due in 47 min');
  });

  it('links a refused sign to the run-book without opening the study (#159)', async () => {
    withFetch(async () =>
      jsonResponse({
        generatedAt: 't',
        items: [item({ studyInstanceUID: 'refused', step: 'SIGN_REFUSED', stepReason: 'stale_final' })],
      }),
    );
    const onOpenStudy = vi.fn();
    renderWithRouter(<WorkList onOpenStudy={onOpenStudy} />);
    await waitFor(() => screen.getByTestId('lhrad-row-refused'));
    const status = screen.getByTestId('lhrad-status-refused');
    expect(status.textContent).toBe(
      'Sign not received: the chart already has a final report from a rehearsal; '
        + 'restage and sign again (run-book)');
    const link = status.querySelector('a');
    expect(link?.getAttribute('href')).toBe(RUNBOOK_SIGN_REFUSED_URL);
    expect(link?.getAttribute('target')).toBe('_blank');
    fireEvent.click(link!);
    expect(onOpenStudy).not.toHaveBeenCalled();
  });

  it('renders loading state initially', () => {
    withFetch(async () => new Promise(() => {})); // never resolves
    renderWithRouter(<WorkList />);
    expect(screen.getByTestId('lhrad-worklist-loading')).toBeInTheDocument();
  });

  it('renders rows in priority order (STAT > URGENT > ROUTINE)', async () => {
    withFetch(async () =>
      jsonResponse({
        generatedAt: '2026-07-10T00:00Z',
        items: [
          item({ studyInstanceUID: 'routine', priorityTier: 'ROUTINE', priorityScore: 40 }),
          item({ studyInstanceUID: 'urgent', priorityTier: 'URGENT', priorityScore: 70 }),
          item({ studyInstanceUID: 'stat', priorityTier: 'STAT', priorityScore: 95 }),
        ],
      }),
    );
    renderWithRouter(<WorkList />);
    await waitFor(() => expect(screen.queryByTestId('lhrad-worklist-loading')).not.toBeInTheDocument());
    const rows = screen.getAllByRole('row').slice(1); // skip <thead>
    expect(rows.map((r) => r.getAttribute('data-testid'))).toEqual([
      'lhrad-row-stat',
      'lhrad-row-urgent',
      'lhrad-row-routine',
    ]);
  });

  it('sets data-priority-tier so styling can key off it', async () => {
    withFetch(async () =>
      jsonResponse({
        generatedAt: 't',
        items: [item({ studyInstanceUID: 's', priorityTier: 'STAT', priorityScore: 90 })],
      }),
    );
    renderWithRouter(<WorkList />);
    await waitFor(() => screen.getByTestId('lhrad-row-s'));
    expect(screen.getByTestId('lhrad-row-s')).toHaveAttribute('data-priority-tier', 'STAT');
  });

  it('renders empty state for zero-item response', async () => {
    withFetch(async () => jsonResponse({ generatedAt: 't', items: [] }));
    renderWithRouter(<WorkList />);
    await waitFor(() => screen.getByTestId('lhrad-worklist-empty'));
    expect(screen.getByTestId('lhrad-worklist-empty')).toHaveTextContent(
      /no studies pending/i,
    );
  });

  it('renders error banner (loud, not empty list) on 503', async () => {
    withFetch(async () => jsonResponse({ detail: 'orthanc unreachable' }, 503));
    renderWithRouter(<WorkList />);
    await waitFor(() => screen.getByTestId('lhrad-worklist-error'));
    expect(screen.getByTestId('lhrad-worklist-error')).toHaveTextContent(/503/);
    expect(screen.getByRole('alert')).toBeInTheDocument();
  });

  it('calls onOpenStudy with the row UID when the row is clicked', async () => {
    withFetch(async () =>
      jsonResponse({
        generatedAt: 't',
        items: [item({ studyInstanceUID: 'clickme' })],
      }),
    );
    const onOpenStudy = vi.fn();
    renderWithRouter(<WorkList onOpenStudy={onOpenStudy} />);
    await waitFor(() => screen.getByTestId('lhrad-row-clickme'));
    fireEvent.click(screen.getByTestId('lhrad-row-clickme'));
    expect(onOpenStudy).toHaveBeenCalledWith('clickme');
  });

  it('opens on keyboard Enter (accessibility)', async () => {
    withFetch(async () =>
      jsonResponse({
        generatedAt: 't',
        items: [item({ studyInstanceUID: 'kb' })],
      }),
    );
    const onOpenStudy = vi.fn();
    renderWithRouter(<WorkList onOpenStudy={onOpenStudy} />);
    await waitFor(() => screen.getByTestId('lhrad-row-kb'));
    fireEvent.keyDown(screen.getByTestId('lhrad-row-kb'), { key: 'Enter' });
    expect(onOpenStudy).toHaveBeenCalledWith('kb');
  });
});

// Ambient afterEach/beforeEach come from Vitest globals config.
declare function afterEach(fn: () => void): void;


// --- #107 additions: AI margin column ---

import type { AiFindingsSummary, WorklistFinding } from '../types';

const aiComplete = (
  overrides: Partial<WorklistFinding> = {},
): WorklistFinding => ({
  toolId: 'pneumothorax-detect',
  label: 'Pneumothorax (screening p=0.51, raw 0.0298 vs op 0.0098)',
  status: 'COMPLETE',
  confidence: 0.51,
  rawScore: 0.0298,
  opThreshold: 0.0098,
  evidenceRef: 'orthanc:instance/i-1',
  ...overrides,
});

const aiPayload = (findings: WorklistFinding[]): AiFindingsSummary => ({
  findings,
  overallStatus: findings.some((f) => f.status === 'COMPLETE') ? 'COMPLETE' : 'STUBBED',
});

describe('WorkList AI margin column', () => {
  const ptx = (o: Partial<WorklistFinding> = {}) => aiComplete({
    toolId: 'pneumothorax-detect', label: 'Pneumothorax; screening signal only, not a read',
    display: 'Pneumothorax', critical: true, rawScore: 0.021, opThreshold: 0.010, ...o }); // 2.1x
  const eff = (o: Partial<WorklistFinding> = {}) => aiComplete({
    toolId: 'effusion-detect', label: 'Pleural effusion; screening signal only, not a read',
    display: 'Pleural effusion', critical: false, rawScore: 0.060, opThreshold: 0.010, ...o }); // 6.0x
  const cons = (o: Partial<WorklistFinding> = {}) => aiComplete({
    toolId: 'consolidation-detect', label: 'Consolidation; screening signal only, not a read',
    display: 'Consolidation', critical: false, rawScore: 0.013, opThreshold: 0.010, ...o }); // 1.3x

  const showRow = async (findings: WorklistFinding[]) => {
    withFetch(async () =>
      jsonResponse({ items: [item({ aiFindings: aiPayload(findings) })],
                     generatedAt: '2026-08-09T12:00:00Z' }),
    );
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);
  };

  it('the chip names the finding and its margin, without hovering (#153)', async () => {
    await showRow([eff()]);
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    expect(chip.textContent).toBe('Pleural effusion 6.0×');
    expect(chip.getAttribute('title')).toBeNull(); // the popover replaces the title attribute
  });

  it('a critical head comes first whatever the other heads\' margins, with the word (#153)', async () => {
    await showRow([eff(), cons(), ptx()]); // producer order puts the 6.0x effusion first
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    expect(chip.textContent).toBe('Pneumothorax (critical) 2.1× +2');
    expect(chip.getAttribute('data-tool-id')).toBe('pneumothorax-detect');
    expect(chip.getAttribute('data-critical')).toBe('true');
  });

  it('non-critical heads rank by margin and stay calm', async () => {
    await showRow([cons(), eff()]);
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    expect(chip.textContent).toBe('Pleural effusion 6.0× +1');
    expect(chip.getAttribute('data-critical')).toBe('false');
  });

  it('hover and keyboard focus list every COMPLETE head with its margin, in chip order', async () => {
    await showRow([eff(), cons(), ptx()]);
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    expect(screen.queryByTestId('lhrad-ai-popover')).toBeNull();

    chip.focus();
    const popover = await screen.findByTestId('lhrad-ai-popover');
    expect(popover.getAttribute('role')).toBe('tooltip');
    expect(chip.getAttribute('aria-describedby')).toBe(popover.id);
    expect(chip.tabIndex).toBe(0);
    const rows = Array.from(popover.querySelectorAll('[data-tool-id]')).map((r) => r.textContent);
    expect(rows).toEqual([
      'Pneumothorax (critical)2.1× op', 'Pleural effusion6.0× op', 'Consolidation1.3× op']);

    fireEvent.keyDown(chip, { key: 'Escape' });
    expect(screen.queryByTestId('lhrad-ai-popover')).toBeNull();

    fireEvent.mouseEnter(chip.parentElement as HTMLElement);
    expect(await screen.findByTestId('lhrad-ai-popover')).toBeTruthy();
    fireEvent.mouseLeave(chip.parentElement as HTMLElement);
    expect(screen.queryByTestId('lhrad-ai-popover')).toBeNull();
  });

  it('a null-margin positive still renders, now with a name (today\'s AI+ fallback)', async () => {
    await showRow([aiComplete({ toolId: 'referral-rule-x', label: 'Suspected foo (referral reason)',
                                confidence: null, rawScore: null, opThreshold: null })]);
    const chip = await screen.findByTestId('lhrad-ai-plus-badge');
    expect(chip.textContent).toBe('Suspected foo AI+');
    expect(screen.queryByTestId('lhrad-ai-margin-badge')).toBeNull();
  });

  it('a critical head with no margin still outranks a non-critical one with a margin', async () => {
    await showRow([eff(), ptx({ rawScore: null, opThreshold: null })]);
    const chip = await screen.findByTestId('lhrad-ai-plus-badge');
    expect(chip.textContent).toBe('Pneumothorax (critical) AI+ +1');
  });

  it('within the same criticality, heads with a margin rank above those without', async () => {
    await showRow([aiComplete({ toolId: 'referral-rule-x', label: 'Referral', confidence: null,
                                rawScore: null, opThreshold: null }), eff()]);
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    expect(chip.textContent).toBe('Pleural effusion 6.0× +1');
  });

  it('opens the popover upwards when there is no room under the chip (the last rows)', async () => {
    await showRow([ptx(), eff()]);
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    const at = (bottom: number) =>
      vi.spyOn(chip, 'getBoundingClientRect').mockReturnValue({ bottom } as DOMRect);

    at(100); // plenty of room below
    await act(async () => { chip.focus(); });
    const below = await screen.findByTestId('lhrad-ai-popover');
    expect(below.getAttribute('data-placement')).toBe('below');
    expect(below.style.top).toBe('100%');
    await act(async () => { chip.blur(); });

    at(window.innerHeight - 20); // the bottom of the window
    await act(async () => { chip.focus(); });
    const above = await screen.findByTestId('lhrad-ai-popover');
    expect(above.getAttribute('data-placement')).toBe('above');
    expect(above.style.bottom).toBe('100%');
    expect(above.style.top).toBe('auto');
  });

  // Findings stored before interpretation 1.2.0 (#154): no display, no critical, and a label that
  // carries the numbers and the disclaimer. This is the real 1.1.0 label shape.
  const LEGACY_PTX =
    'Pneumothorax (screening p=0.51, raw 0.0298 vs op 0.0098); screening signal only, not a read';
  const LEGACY_EFFUSION =
    'Pleural effusion (screening p=0.77, raw 0.531 vs op 0.103); screening signal only, not a read';

  it('a stored 1.1.0 finding is named by the finding, never by its whole label', async () => {
    await showRow([aiComplete({ label: LEGACY_PTX })]);
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    expect(chip.textContent).toBe('Pneumothorax 3.0×');
    expect(chip.getAttribute('data-critical')).toBe('false');
  });

  it('stored 1.1.0 heads rank by margin alone: critical is absent there and is not guessed', async () => {
    await showRow([
      aiComplete({ label: LEGACY_PTX }),                                           // 3.0x
      aiComplete({ toolId: 'effusion-detect', label: LEGACY_EFFUSION,
                   rawScore: 0.531, opThreshold: 0.103 }),                          // 5.2x
    ]);
    const chip = await screen.findByTestId('lhrad-ai-margin-badge');
    expect(chip.textContent).toBe('Pleural effusion 5.2× +1');
    expect(chip.textContent).not.toContain('critical');
  });

  it('renders nothing when aiFindings is null (workflow has not published yet)', async () => {
    withFetch(async () =>
      jsonResponse({
        items: [item({ aiFindings: null })],
        generatedAt: '2026-08-09T12:00:00Z',
      }),
    );
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);
    // Wait for a row to render so the empty state is settled.
    await screen.findByTestId('lhrad-row-uid-1');
    expect(screen.queryByTestId('lhrad-ai-margin-badge')).toBeNull();
    expect(screen.queryByTestId('lhrad-ai-plus-badge')).toBeNull();
  });

  it('renders nothing when aiFindings is present but every finding is STUBBED (silence, per policy)', async () => {
    withFetch(async () =>
      jsonResponse({
        items: [item({ aiFindings: aiPayload([
          aiComplete({ status: 'STUBBED', confidence: null, rawScore: 0.005, opThreshold: 0.010 }),
        ]) })],
        generatedAt: '2026-08-09T12:00:00Z',
      }),
    );
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);
    await screen.findByTestId('lhrad-row-uid-1');
    // A STUBBED finding must NEVER produce a badge on the row -- the automation-bias guard
    // the interpretation-agent's design comment calls out (see agents/interpretation-assistant/
    // handler.py: STUBBED = "the model ran, no finding at threshold" is not a positive claim).
    expect(screen.queryByTestId('lhrad-ai-margin-badge')).toBeNull();
    expect(screen.queryByTestId('lhrad-ai-plus-badge')).toBeNull();
  });

  it('renders nothing when the omitted aiFindings key is absent (backwards-compat with older API)', async () => {
    // Older worklist-api versions don't emit aiFindings at all; the field is optional in
    // the type. This must NOT crash and must not render a badge.
    const noField = item();
    delete (noField as any).aiFindings;
    withFetch(async () =>
      jsonResponse({
        items: [noField],
        generatedAt: '2026-08-09T12:00:00Z',
      }),
    );
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);
    await screen.findByTestId('lhrad-row-uid-1');
    expect(screen.queryByTestId('lhrad-ai-margin-badge')).toBeNull();
    expect(screen.queryByTestId('lhrad-ai-plus-badge')).toBeNull();
  });

  it('column header "AI" is present between "Accession" and "Status"', async () => {
    withFetch(async () =>
      jsonResponse({
        items: [item()],
        generatedAt: '2026-08-09T12:00:00Z',
      }),
    );
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);
    await screen.findByTestId('lhrad-row-uid-1');

    const headers = screen.getAllByRole('columnheader').map((th) => th.textContent);
    const acc = headers.indexOf('Accession');
    const ai = headers.indexOf('AI');
    const status = headers.indexOf('Status');
    expect(acc).toBeGreaterThanOrEqual(0);
    expect(ai).toBe(acc + 1);
    expect(status).toBe(ai + 1);
  });
});


// --- #116: the empty-value placeholder ---

describe('WorkList empty-value placeholder', () => {
  it('renders an em-dash, not a mojibake sequence, for every empty column', async () => {
    // The #116 defect: the placeholder literal in WorkList.tsx was a double-encoded em-dash
    // (U+00E2 U+20AC U+0022), so every row with an empty modality, description, accession or
    // study date showed "a-euro-quote" instead of a dash. On the showcase cohort that was all
    // 100 rows at once. The source now spells the character as a \u2014 escape, which is why
    // this test asserts on the RENDERED text: an escape cannot be mangled by an editor, and a
    // regression to a literal character would show up here rather than only in a browser.
    // Both expected values below are escapes too, for the same reason.
    withFetch(async () =>
      jsonResponse({
        items: [
          item({
            studyInstanceUID: 'blank',
            modality: '',
            studyDescription: '',
            accessionNumber: '',
            studyDate: '',
          }),
        ],
        generatedAt: '2026-08-09T12:00:00Z',
      }),
    );
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);

    const row = await screen.findByTestId('lhrad-row-blank');
    const cells = [...row.querySelectorAll('td')].map((td) => td.textContent);
    // Modality, description, study date and accession all fall back to the same placeholder.
    const placeholders = cells.filter((c) => c === '\u2014');
    expect(placeholders).toHaveLength(4);
    // The specific broken bytes must never come back.
    expect(row.textContent).not.toContain('\u00e2\u20ac');
  });
});


// --- #163: who is reading ----------------------------------------------------------------------

describe('<WorkList /> reader (#163)', () => {
  /** Worklist, identity and event endpoints, told apart by URL; returns the event bodies sent. */
  const routeFetch = (identity: unknown) => {
    const events: Array<Record<string, unknown>> = [];
    const identityCalls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const target = String(url);
        if (target.includes('/openmrs/viewer-session/me')) {
          identityCalls.push(target);
          return identity === null
            ? jsonResponse({ error: 'not signed in to OpenMRS' }, 401)
            : jsonResponse(identity);
        }
        if (target.includes('/orchestrator-api/events/ohif-opened')) {
          events.push(JSON.parse(String(init?.body)));
          return new Response(null, { status: 202 });
        }
        return jsonResponse({ generatedAt: 't', items: [item({ studyInstanceUID: 'open-me' })] });
      }),
    );
    return { events, identityCalls };
  };

  const openTheStudy = async () => {
    await waitFor(() => screen.getByTestId('lhrad-row-open-me'));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    fireEvent.click(screen.getByTestId('lhrad-row-open-me'));
  };

  it('sends the signed-in reader with the study-opened event', async () => {
    const { events } = routeFetch({ userUuid: 'user-9', providerUuid: 'prov-9', display: 'Dr Nine' });
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);
    await openTheStudy();
    await waitFor(() => expect(events).toHaveLength(1));
    expect(events[0]).toMatchObject({ radiologistId: 'prov-9' });
  });

  it('lets an explicit radiologistId win, without asking the session', async () => {
    const { events, identityCalls } = routeFetch({ userUuid: 'user-9', providerUuid: 'prov-9' });
    renderWithRouter(<WorkList radiologistId="given-1" onOpenStudy={() => {}} />);
    await openTheStudy();
    await waitFor(() => expect(events).toHaveLength(1));
    expect(events[0]).toMatchObject({ radiologistId: 'given-1' });
    expect(identityCalls).toEqual([]);
  });

  it('opens the study as before when nobody is signed in', async () => {
    const { events } = routeFetch(null);
    renderWithRouter(<WorkList onOpenStudy={() => {}} />);
    await openTheStudy();
    await waitFor(() => expect(events).toHaveLength(1));
    expect(events[0]).not.toHaveProperty('radiologistId');
  });
});

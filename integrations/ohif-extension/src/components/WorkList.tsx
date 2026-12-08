/**
 * WorkList -- the priority-ordered reading list surfaced at /reading.
 *
 * Rendered by the customRoutes entry that the extension's preRegistration hook
 * injects into OHIF's router (see src/index.ts); there is no custom mode. It
 * replaces the built-in OHIF Study List with our own list that hits the
 * Worklist API and orders by priorityTier / priorityScore instead of just
 * StudyDate desc.
 *
 * Data flow:
 *   1. mount → fetchWorklist() from /reading-api/worklist
 *   2. sortByPriority defensively client-side
 *   3. render rows; click → emit StudyOpenedEvent + navigate to OHIF viewer
 *   4. auto-refresh every REFRESH_MS to pick up new studies + updated priorities
 *
 * Navigation: uses react-router-dom's useNavigate hook (client-side) rather
 * than window.location.assign (full page reload). The full-page path caused
 * a real UX bug -- after a Back from /viewer the browser landed on / (Study
 * List) rather than /reading, because the /viewer full-page load re-booted
 * OHIF and its startup routing pushed / to history before react-router
 * resolved /viewer. Client-side navigation stays inside the same SPA lifetime
 * and history behaves as expected. Our route is mounted inside OHIF's
 * BrowserRouter (via customRoutes), so useNavigate resolves correctly.
 *
 * Styling: intentionally plain HTML. `@ohif/ui` is React-17 + tightly coupled to
 * OHIF's Redux services, so importing its Table components requires being loaded
 * inside the OHIF app context. Rather than fight that from a standalone extension,
 * we render our own table with minimal inline styles. OHIF's app shell wraps
 * the route so we inherit its dark background.
 */
import * as React from 'react';
import { useEffect, useState, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';

import type { WorklistFinding, WorklistItem, WorklistResponse } from '../types';
import { findingName } from '../findingName';
import {
  fetchWorklist,
  sortByPriority,
  WorklistApiError,
} from '../api/worklistClient';
import { RUNBOOK_SIGN_REFUSED_URL, statusFor } from '../stepStatus';
import { emitStudyOpenedEvent, buildViewerUrl } from '../api/eventClient';
import { fetchViewerIdentity, readerId } from '../api/viewerSession';

/** How often to re-fetch the worklist (ms). Fresh data matters, because a new stat
 *  case may have landed while the radiologist was reading the previous study. */
const REFRESH_MS = 30_000;

export interface WorkListProps {
  /** Who is reading, sent with the StudyOpenedEvent so the orchestrator can track who opened
   *  what. Given here it wins; otherwise the worklist reads the signed-in OpenMRS user behind
   *  the viewer pass (#163). Off the front door (the dev stack) there is none, and the event
   *  goes without it, as before. */
  radiologistId?: string;
  /** Overridable for tests. */
  onOpenStudy?: (studyInstanceUID: string) => void;
}

type LoadState =
  | { kind: 'loading' }
  | { kind: 'ready'; data: WorklistResponse }
  | { kind: 'error'; message: string; status?: number };

export const WorkList: React.FC<WorkListProps> = ({
  radiologistId,
  onOpenStudy,
}) => {
  const [state, setState] = useState<LoadState>({ kind: 'loading' });
  const [signedInReader, setSignedInReader] = useState<string | undefined>(undefined);
  const navigate = useNavigate();
  const reader = radiologistId ?? signedInReader;

  useEffect(() => {
    if (radiologistId) return undefined;
    let live = true;
    void fetchViewerIdentity().then((identity) => {
      if (live) setSignedInReader(readerId(identity));
    });
    return () => {
      live = false;
    };
  }, [radiologistId]);

  const load = useCallback(async (signal: AbortSignal) => {
    try {
      const data = await fetchWorklist({ signal });
      // preserve `generatedAt`, replace items with locally-sorted list
      setState({
        kind: 'ready',
        data: { ...data, items: sortByPriority(data.items) },
      });
    } catch (err) {
      if ((err as Error).name === 'AbortError') return; // component unmounted / re-fetching
      const status = err instanceof WorklistApiError ? err.status : undefined;
      setState({
        kind: 'error',
        message: (err as Error).message || 'Worklist unavailable',
        status,
      });
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    load(controller.signal);
    const timer = setInterval(() => {
      // fire-and-forget; each interval uses its own AbortController so the
      // outer teardown only abandons the one in flight, not future ones.
      const c = new AbortController();
      load(c.signal);
    }, REFRESH_MS);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, [load]);

  const openStudy = useCallback(
    (uid: string, accession: string, study?: WorklistItem) => {
      // Fire-and-forget event, then navigate. Never await, because a slow event POST
      // should not delay the viewer opening.
      void emitStudyOpenedEvent(uid, { radiologistId: reader });
      if (onOpenStudy) {
        onOpenStudy(uid);
      } else {
        // Client-side navigation via react-router: single history entry,
        // Back returns to /reading (see file header comment). Accession rides in the
        // URL so ReportActionsPanel can build the RIS deep link (#73 item 2);
        // modality/description let buildViewerUrl pick the CXR two-view hanging
        // protocol for chest radiographs (#73 item 4).
        navigate(buildViewerUrl(uid, accession, study));
      }
    },
    [reader, onOpenStudy, navigate],
  );

  if (state.kind === 'loading') {
    return (
      <div data-testid="lhrad-worklist-loading" style={styles.centered}>
        Loading reading worklist…
      </div>
    );
  }

  if (state.kind === 'error') {
    return (
      <div data-testid="lhrad-worklist-error" style={styles.error} role="alert">
        <strong>Worklist unavailable.</strong>{' '}
        {state.status ? `HTTP ${state.status}: ` : ''}
        {state.message}
        <div style={{ marginTop: 8, fontSize: '0.9em', opacity: 0.8 }}>
          Retrying automatically every {REFRESH_MS / 1000}s.
        </div>
      </div>
    );
  }

  const { items, generatedAt } = state.data;

  return (
    <div data-testid="lhrad-worklist" style={styles.container}>
      <header style={styles.header}>
        <h2 style={styles.title}>Reading Worklist</h2>
        <span style={styles.meta}>
          {items.length} studies · updated {formatGeneratedAt(generatedAt)}
        </span>
      </header>
      {items.length === 0 ? (
        <div data-testid="lhrad-worklist-empty" style={styles.centered}>
          No studies pending read.
        </div>
      ) : (
        <table style={styles.table}>
          <thead>
            <tr>
              <th style={styles.th}>Priority</th>
              <th style={styles.th}>Score</th>
              <th style={styles.th}>Modality</th>
              <th style={styles.th}>Description</th>
              <th style={styles.th}>Study Date</th>
              <th style={styles.th}>Accession</th>
              <th style={styles.th} title="AI screening summary: raw-to-op margin for calls with an operating point">AI</th>
              <th style={styles.th}>Status</th>
              <th style={styles.th}>Assigned To</th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <WorklistRow
                key={item.studyInstanceUID}
                item={item}
                onOpen={openStudy}
              />
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
};

const WorklistRow: React.FC<{
  item: WorklistItem;
  onOpen: (uid: string, accession: string, study?: WorklistItem) => void;
}> = ({ item, onOpen }) => {
  return (
    <tr
      data-testid={`lhrad-row-${item.studyInstanceUID}`}
      data-priority-tier={item.priorityTier}
      data-read-state={item.readState ?? ''}
      data-step={item.step ?? ''}
      onClick={() => onOpen(item.studyInstanceUID, item.accessionNumber, item)}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onOpen(item.studyInstanceUID, item.accessionNumber, item);
        }
      }}
      tabIndex={0}
      style={item.readState ? styles.readRow : styles.row}
    >
      <td style={{ ...styles.td, ...tierBadgeStyle(item.priorityTier) }}>
        {item.priorityTier}
      </td>
      <td style={styles.td}>{item.priorityScore}</td>
      <td style={styles.td}>{item.modality || '\u2014'}</td>
      <td style={styles.td}>{item.studyDescription || '\u2014'}</td>
      <td style={styles.td}>{formatDicomDate(item.studyDate)}</td>
      <td style={styles.td}>{item.accessionNumber || '\u2014'}</td>
      <td style={styles.td} data-testid={`lhrad-ai-cell-${item.studyInstanceUID}`}>
        <AiMarginIndicator aiFindings={item.aiFindings ?? null} />
      </td>
      <td style={styles.td} data-testid={`lhrad-status-${item.studyInstanceUID}`}>
        <StatusCell item={item} />
      </td>
      <td style={styles.td}>
        {item.assignment?.radiologistId ?? <em style={styles.unassigned}>unassigned</em>}
      </td>
    </tr>
  );
};

/**
 * Status column (#158): where the study is, in words. Read before #158 was binary and changed only
 * at ARCHIVED; now a held study says why, and a critical result awaiting acknowledgement says how
 * long is left. The time is worked out at render, so each 30 s refresh moves it on.
 */
const StatusCell: React.FC<{ item: WorklistItem }> = ({ item }) => {
  const status = statusFor(item, Date.now());
  switch (status.kind) {
    case 'sign-refused':
      // The link opens the run-book in a new tab; it must not also open the study.
      return (
        <span style={styles.refusedBadge}>
          {status.label}{' '}
          <a
            href={RUNBOOK_SIGN_REFUSED_URL}
            target="_blank"
            rel="noopener noreferrer"
            style={styles.refusedLink}
            onClick={(e) => e.stopPropagation()}
          >
            (run-book)
          </a>
        </span>
      );
    case 'read':
      return <span style={styles.readBadge}>{status.label}</span>;
    case 'held':
      return <span style={styles.heldBadge}>{status.label}</span>;
    case 'awaiting-ack':
      return <span style={status.overdue ? styles.overdueBadge : styles.ackBadge}>{status.label}</span>;
    case 'signed':
      return <span style={styles.signedBadge}>{status.label}</span>;
    default:
      return <em style={styles.unassigned}>{status.label}</em>;
  }
};

/**
 * AI margin indicator on the worklist row (#107).
 *
 * The reading cohort's positives cluster at calibrated p=0.50-0.53, so any surface that
 * shows a bare calibrated score reads as a coin flip and hides real differences: on this
 * sweep the three report-text-positive studies that were flagged carried the largest
 * raw-to-op margins of the flagged set (2.5-3.1x op) but the calibrated p on all of them
 * was 0.50-0.52. The margin is the signal.
 *
 * What renders (#153):
 *   * `null` aiFindings: silence. Workflow has not published yet, or the study pre-dates
 *     the findings store. A "no signal" row must not fabricate one.
 *   * Empty findings or all-STUBBED/ERROR/PARTIAL: silence. STUBBED means "the tool ran and
 *     did not flag" or "the tool could not look"; either way, no positive claim on the row.
 *   * Otherwise one chip that NAMES the finding: "Pneumothorax (critical) 2.1× +2". The head
 *     shown is chosen critical first, then by raw-to-op margin, so a 2.1x pneumothorax is never
 *     hidden behind a 6.0x effusion (#153). Which heads are critical comes from the finding's
 *     own `critical` field (interpretation 1.2.0, #154), the one source, never a UI list.
 *     Critical chips get their own style AND the word; non-critical chips stay calm. "+N"
 *     counts the row's other positive heads.
 *   * A positive with a null margin (referral rule, stub, no-torch lane, op-less weights) still
 *     renders, named, with "AI+" where the multiplier would be: never a fabricated number.
 *   * Hover or keyboard focus opens a popover listing every COMPLETE head with its margin, in
 *     the same order. It replaces the old `title` attribute, which keyboard users never saw.
 *
 * This is display-only (locked decision, #107, CLAUDE.md): the row's priority tier remains the
 * orchestrator's authoritative sort key. Ranking heads inside the chip changes what the row SAYS,
 * never where the row sits.
 */
type Positive = { f: WorklistFinding; ratio: number | null };

let popoverSeq = 0;

const AiMarginIndicator: React.FC<{
  aiFindings: import('../types').AiFindingsSummary | null;
}> = ({ aiFindings }) => {
  const [open, setOpen] = React.useState(false);
  const [above, setAbove] = React.useState(false);
  const [popoverId] = React.useState(() => `lhrad-ai-popover-${++popoverSeq}`);
  const show = (el: HTMLElement) => {
    setAbove(!roomBelow(el));
    setOpen(true);
  };

  if (aiFindings == null) return null;

  // Only COMPLETE findings are candidates for surfacing on the row. STUBBED is silent by
  // design (see file-header rendering policy on FindingsBannerPanel for the same rule).
  const positives = rankPositives(aiFindings.findings.filter((f) => f.status === 'COMPLETE'));
  if (positives.length === 0) return null;

  const top = positives[0];
  const critical = !!top.f.critical;
  const more = positives.length > 1 ? ` +${positives.length - 1}` : '';
  const text = `${chipName(top.f)} ${top.ratio == null ? 'AI+' : formatRatio(top.ratio)}${more}`;

  return (
    <span
      style={styles.aiCell}
      onMouseEnter={(e) => show(e.currentTarget)}
      onMouseLeave={() => setOpen(false)}
    >
      <span
        data-testid={top.ratio == null ? 'lhrad-ai-plus-badge' : 'lhrad-ai-margin-badge'}
        data-tool-id={top.f.toolId}
        data-critical={critical ? 'true' : 'false'}
        tabIndex={0}
        aria-describedby={open ? popoverId : undefined}
        onFocus={(e) => show(e.currentTarget)}
        onBlur={() => setOpen(false)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') setOpen(false);
        }}
        style={critical ? styles.aiChipCritical : styles.aiChip}
      >
        {text}
      </span>
      {open && (
        <span
          id={popoverId}
          role="tooltip"
          data-testid="lhrad-ai-popover"
          data-placement={above ? 'above' : 'below'}
          style={above ? styles.aiPopoverAbove : styles.aiPopover}
        >
          <span style={styles.aiPopoverTitle}>AI screening</span>
          {positives.map(({ f, ratio }) => (
            <span key={f.toolId} data-tool-id={f.toolId} style={styles.aiPopoverRow}>
              <span>{chipName(f)}</span>
              <span>{ratio == null ? 'no margin' : `${formatRatio(ratio)} op`}</span>
            </span>
          ))}
          <span style={styles.aiPopoverNote}>
            Screening signals, not a read. Order does not change the row's priority.
          </span>
        </span>
      )}
    </span>
  );
};

/** Room the popover needs under its chip: a title, up to four heads and the two-line note. */
const POPOVER_ROOM_PX = 170;

/** Is there room for the popover under `el`? Measured against the nearest ancestor that scrolls
 *  or clips, else the window. On the last rows of the list there is none, and a popover opened
 *  downwards was cut off at the edge of the scrolling area (seen in a browser, #153), so it
 *  opens upwards there. */
function roomBelow(el: HTMLElement): boolean {
  let limit = window.innerHeight;
  for (let p = el.parentElement; p; p = p.parentElement) {
    const overflowY = window.getComputedStyle(p).overflowY;
    if (overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'hidden') {
      limit = Math.min(limit, p.getBoundingClientRect().bottom);
      break;
    }
  }
  return el.getBoundingClientRect().bottom + POPOVER_ROOM_PX <= limit;
}

/** Critical heads first, then by raw-to-op margin (largest first), then heads without a margin.
 *  Ties keep the producer's order (Array.prototype.sort is stable). */
function rankPositives(complete: WorklistFinding[]): Positive[] {
  return complete
    .map((f) => ({ f, ratio: marginRatio(f.rawScore, f.opThreshold) }))
    .sort((a, b) =>
      Number(!!b.f.critical) - Number(!!a.f.critical) ||
      (b.ratio ?? -Infinity) - (a.ratio ?? -Infinity));
}

/** The finding's name, with "(critical)" when it is one: the word, so colour is never the only
 *  signal. The name is `display` from interpretation 1.2.0; a finding stored before 1.2.0 has
 *  none and is named by the leading words of its label (see findingName), never by the whole
 *  label, which would fill the row. `critical` is absent on those findings and is not guessed,
 *  so their heads rank by margin alone until the study is processed again. */
function chipName(f: WorklistFinding): string {
  const name = findingName(f);
  return f.critical ? `${name} (critical)` : name;
}

/** Raw / op multiplier, or null if either input is null or op is not positive.
 *  Both inputs come from the pixel tool's `raw_sigmoid` outputs (see cxr_model.py); an
 *  op<=0 would be a weights-side accident and must not divide-by-zero the display. */
function marginRatio(raw: number | null, op: number | null): number | null {
  if (raw == null || op == null || !isFinite(raw) || !isFinite(op) || op <= 0) return null;
  return raw / op;
}

/** Compact "3.1x" form, one decimal. No low-bound clamp: a call just above the operating
 *  point renders "1.0x", which is what it is to one decimal, and the badge's title carries
 *  the exact raw and op figures for anyone who needs the difference. An earlier version of
 *  this comment claimed a clamp that was never implemented (#116); if a future change wants
 *  a floor so a 1.001x reads differently from a 1.049x, that is a display decision to take
 *  deliberately, with the test updated alongside. */
function formatRatio(ratio: number): string {
  return `${ratio.toFixed(1)}×`;
}

// --- format helpers ----------------------------------------------------------

/** DICOM YYYYMMDD -> YYYY-MM-DD for readability. Non-8-char input passes through. */
export function formatDicomDate(dicomDate: string): string {
  if (!dicomDate || dicomDate.length !== 8) return dicomDate || '\u2014';
  return `${dicomDate.slice(0, 4)}-${dicomDate.slice(4, 6)}-${dicomDate.slice(6, 8)}`;
}

export function formatGeneratedAt(iso: string): string {
  try {
    return new Date(iso).toLocaleTimeString();
  } catch {
    return iso;
  }
}

// --- inline styles ----------------------------------------------------------
// Inlined to avoid CSS-loader integration with OHIF's webpack, and we're a single
// route with a small surface, and OHIF's webpack config is opinionated about
// CSS-modules. Trading a lint concern for a build simplicity win.
const styles: Record<string, React.CSSProperties> = {
  container: { padding: 16, color: '#e8eef3', fontFamily: 'sans-serif' },
  header: {
    display: 'flex',
    justifyContent: 'space-between',
    alignItems: 'baseline',
    marginBottom: 12,
  },
  title: { margin: 0, fontSize: '1.5em' },
  meta: { fontSize: '0.9em', opacity: 0.7 },
  table: {
    width: '100%',
    borderCollapse: 'collapse',
    background: 'transparent',
  },
  th: {
    textAlign: 'left',
    padding: '8px 12px',
    borderBottom: '1px solid #37424c',
    fontWeight: 600,
    fontSize: '0.85em',
    textTransform: 'uppercase',
    letterSpacing: 0.5,
    opacity: 0.75,
  },
  td: { padding: '10px 12px', borderBottom: '1px solid #2a323b' },
  row: { cursor: 'pointer' },
  centered: { padding: 32, textAlign: 'center', opacity: 0.7 },
  error: {
    padding: 16,
    background: '#5c1f1f',
    border: '1px solid #a04040',
    borderRadius: 4,
    color: '#ffdada',
  },
  unassigned: { opacity: 0.5, fontSize: '0.9em' },
  // #108: a finished read stays visible (vanishing rows read as data loss during a demo) but
  // must never compete with work still to do, so the row is dimmed and the badge is calm.
  // Colour alone is not the signal: the Status column carries the word "Read" too.
  readBadge: { color: '#8fd9a8', fontWeight: 600 },
  readRow: { cursor: 'pointer', opacity: 0.55 },
  // #158: past the sign but not finished. These rows sink below unread work yet stay at full
  // opacity, because held and awaiting-ack studies still need someone; the words carry the state.
  signedBadge: { color: '#a9d0e8', fontWeight: 600 },
  heldBadge: { color: '#ffd28a', fontWeight: 600 },
  ackBadge: { color: '#ffb3b3', fontWeight: 600 },
  overdueBadge: { color: '#ff8080', fontWeight: 700 },
  // #159: a signed read that never reached the chart; as loud as an overdue ack.
  refusedBadge: { color: '#ff8080', fontWeight: 700 },
  refusedLink: { color: '#ff8080', fontWeight: 400, textDecoration: 'underline' },
  // #153: one calm style for non-critical positives (the margin is in the text, not the colour),
  // and a distinct one for critical heads, which also carry the word.
  aiCell: {
    position: 'relative',
    display: 'inline-block',
  },
  aiChip: {
    display: 'inline-block',
    padding: '2px 8px',
    borderRadius: 999,
    fontSize: '0.85em',
    fontWeight: 600,
    whiteSpace: 'nowrap',
    background: '#2a3442',
    color: '#d5dde6',
    border: '1px solid #4a5868',
  },
  aiChipCritical: {
    display: 'inline-block',
    padding: '2px 8px',
    borderRadius: 999,
    fontSize: '0.85em',
    fontWeight: 700,
    whiteSpace: 'nowrap',
    background: '#4a1626',
    color: '#ffd6e0',
    border: '1px solid #ff4f7b',
  },
  aiPopover: {
    position: 'absolute',
    top: '100%',
    left: 0,
    zIndex: 10,
    marginTop: 4,
    minWidth: 220,
    padding: '8px 10px',
    borderRadius: 4,
    background: '#0b1226',
    border: '1px solid #33404d',
    color: '#e8eef3',
    fontSize: '0.85em',
    display: 'flex',
    flexDirection: 'column',
    gap: 4,
    boxShadow: '0 4px 12px rgba(0,0,0,0.5)',
  },
  aiPopoverTitle: {
    fontWeight: 600,
  },
  aiPopoverRow: {
    display: 'flex',
    justifyContent: 'space-between',
    gap: 12,
  },
  aiPopoverNote: {
    opacity: 0.7,
    fontSize: '0.9em',
    marginTop: 2,
  },
};

// The popover on the last rows of the list: the same box, opened upwards (see roomBelow).
styles.aiPopoverAbove = {
  ...styles.aiPopover,
  top: 'auto',
  bottom: '100%',
  marginTop: 0,
  marginBottom: 4,
};

function tierBadgeStyle(tier: string): React.CSSProperties {
  switch (tier) {
    case 'STAT':
      return { color: '#ffb3b3', fontWeight: 700 };
    case 'URGENT':
      return { color: '#ffd28a', fontWeight: 600 };
    default:
      return { color: '#a9b6c2' };
  }
}

/**
 * FindingsBannerPanel — renders AI evidence for the currently-open study (#74,
 * client-side CAD evidence). Displayed inside OHIF's UIModalService modal that the
 * `lhrad.showFindings` toolbar button opens; #73's browser drill on !95 proved OHIF
 * v3.6's default mode does NOT mount extension panels, so a right-side panel
 * registration would be invisible. Toolbar-button + modal is the affordance route
 * per Saptarshi's option (a).
 *
 * Component itself is affordance-agnostic — it reads studyInstanceUID from the URL
 * (or props for tests), fetches findings, applies rendering policy locally, renders
 * as a self-contained React tree. If a future affordance route lands (thin lhrad
 * mode with a persistent panel, OHIF upgrade past the default-mode-panels
 * limitation), this component drops in unchanged.
 *
 * Rendering policy (#154):
 *
 *   * COMPLETE  -> a card per positive, led by the finding's name (`display`; for a finding
 *                  stored before 1.2.0, the leading words of its label, see findingName)
 *                  and a short result line ("Screen positive, 2.1x the operating point").
 *                  Critical heads (`critical`) come first, in their own colour AND with the
 *                  word "Critical", so colour is never the only signal.
 *   * STUBBED with a score -> the model ran and screened negative: one line listing those
 *                  findings, so "no card" is not confused with "not run". A STUBBED finding
 *                  without a score (the model could not look, a referral rule, a stub) stays
 *                  silent: it is not a claim either way.
 *   * ERROR     -> subdued neutral state: "AI scan incomplete" under the finding's name
 *   * The numbers (tool id, calibrated p, raw score, operating point) sit in one collapsed
 *     "Model details" row, composed from the fields; the label no longer carries them.
 *   * The disclaimer appears once for the panel, not once per card.
 *   * No fixed width: the cards wrap inside OHIF's side panel (about 248 px) and the modal.
 *
 * Fetch returns null (404 or error) -> subtle "AI analyzing or unavailable" hint.
 * Distinguishes "not yet published" (404) from "published empty" (200 with all
 * STUBBED findings): both look similar to the reader but they're semantically
 * distinct and could grow different UX later.
 *
 * No PHI rendered. Findings carry tool label + numeric confidence; evidenceRef
 * points at an Orthanc instance id but is not rendered as text.
 */
import * as React from 'react';

import { fetchFindings, FindingItem, FindingsResponse } from '../api/findingsClient';
import { findingName } from '../findingName';

const STUDY_URL_PARAM = 'StudyInstanceUIDs';

export interface FindingsBannerPanelProps {
  /** Overridable for tests. Reads window.location.search by default. */
  studyInstanceUID?: string | null;
  /** Overridable for tests. */
  fetchImpl?: typeof fetchFindings;
}

type LoadState =
  | { kind: 'loading' }
  | { kind: 'not-yet' }       // fetch returned null (404 or error)
  | { kind: 'ready'; data: FindingsResponse };

export const FindingsBannerPanel: React.FC<FindingsBannerPanelProps> = ({
  studyInstanceUID,
  fetchImpl = fetchFindings,
}) => {
  const uid =
    studyInstanceUID !== undefined ? studyInstanceUID : readStudyUidFromLocation();

  const [state, setState] = React.useState<LoadState>({ kind: 'loading' });

  React.useEffect(() => {
    if (!uid) {
      setState({ kind: 'not-yet' });
      return;
    }
    const controller = new AbortController();
    setState({ kind: 'loading' });
    fetchImpl(uid, controller.signal).then((data) => {
      if (controller.signal.aborted) return;
      if (data === null) {
        setState({ kind: 'not-yet' });
      } else {
        setState({ kind: 'ready', data });
      }
    });
    return () => controller.abort();
  }, [uid, fetchImpl]);

  return (
    <div data-testid="lhrad-findings-banner-panel" style={styles.panel}>
      {renderBody(state)}
    </div>
  );
};

function renderBody(state: LoadState): React.ReactNode {
  if (state.kind === 'loading') {
    return (
      <p data-testid="lhrad-findings-loading" style={styles.hint}>
        Loading…
      </p>
    );
  }
  if (state.kind === 'not-yet') {
    return (
      <p data-testid="lhrad-findings-not-yet" style={styles.hint}>
        AI analysis in progress or unavailable for this study.
      </p>
    );
  }
  const findings = state.data.findings;
  // Critical first; otherwise the producer's order (Array.prototype.sort is stable).
  const complete = findings
    .filter((f) => f.status === 'COMPLETE')
    .sort((a, b) => Number(!!b.critical) - Number(!!a.critical));
  const negative = findings.filter((f) => f.status === 'STUBBED' && ranAndScored(f));
  const errored = findings.filter((f) => f.status === 'ERROR');
  const detailed = [...complete, ...negative];

  if (complete.length === 0 && negative.length === 0 && errored.length === 0) {
    return (
      <p data-testid="lhrad-findings-empty" style={styles.hint}>
        No AI findings for this study.
      </p>
    );
  }
  return (
    <>
      <div style={styles.panelTitle}>
        AI screening <span style={styles.dim}>(not a read)</span>
      </div>
      {complete.map((f, i) => (
        <FindingBanner key={`c-${i}`} finding={f} />
      ))}
      {errored.map((f, i) => (
        <FindingError key={`e-${i}`} finding={f} />
      ))}
      {negative.length > 0 && (
        <p data-testid="lhrad-findings-negative" style={styles.negative}>
          Negative: {negative.map(nameOf).join(', ')}
        </p>
      )}
      {detailed.length > 0 && (
        <details data-testid="lhrad-findings-details" style={styles.details}>
          <summary style={styles.summary}>Model details</summary>
          {detailed.map((f, i) => (
            <div key={`d-${i}`} data-tool-id={f.toolId} style={styles.detailRow}>
              {modelDetails(f)}
            </div>
          ))}
        </details>
      )}
      <p data-testid="lhrad-findings-disclaimer" style={styles.footnote}>
        Screening signal only — not a radiologist read.
      </p>
    </>
  );
}

const FindingBanner: React.FC<{ finding: FindingItem }> = ({ finding }) => {
  const critical = !!finding.critical;
  return (
    <div
      data-testid="lhrad-finding-complete"
      data-tool-id={finding.toolId}
      data-critical={critical ? 'true' : 'false'}
      style={critical ? styles.criticalBanner : styles.completeBanner}
    >
      <div style={styles.bannerName}>
        {nameOf(finding)}
        {critical && (
          <span data-testid="lhrad-finding-critical-tag" style={styles.criticalTag}>
            Critical
          </span>
        )}
      </div>
      <div style={styles.bannerResult}>{resultLine(finding)}</div>
    </div>
  );
};

const FindingError: React.FC<{ finding: FindingItem }> = ({ finding }) => (
  <div
    data-testid="lhrad-finding-error"
    data-tool-id={finding.toolId}
    style={styles.errorBanner}
  >
    <div style={styles.bannerName}>{nameOf(finding)}</div>
    <div style={styles.bannerResult}>AI scan incomplete for this study.</div>
  </div>
);

/** The finding's name: `display` from interpretation 1.2.0. A finding stored before 1.2.0 has
 *  none, and is named by the leading words of its label (see findingName). */
function nameOf(f: FindingItem): string {
  return findingName(f);
}

/** A STUBBED finding the model actually scored, i.e. a negative screen: it carries a score.
 *  Known limit: weights with no operating point give a negative screen a null `rawScore`, so
 *  that negative is not listed. It reads the same as "could not look". */
function ranAndScored(f: FindingItem): boolean {
  return f.rawScore != null;
}

/** "Screen positive, 2.1x the operating point" when the margin is known, else "Screen positive". */
function resultLine(f: FindingItem): string {
  const raw = f.rawScore;
  const op = f.opThreshold;
  if (raw != null && op != null && isFinite(raw) && isFinite(op) && op > 0) {
    return `Screen positive, ${(raw / op).toFixed(1)}× the operating point`;
  }
  return 'Screen positive';
}

/** "pneumothorax-detect · p=0.51 · raw 0.0204 · op 0.00975", from the fields; each part only
 *  when present. */
function modelDetails(f: FindingItem): string {
  const parts = [f.toolId];
  if (f.confidence != null) parts.push(`p=${f.confidence.toFixed(2)}`);
  if (f.rawScore != null) parts.push(`raw ${f.rawScore.toPrecision(3)}`);
  if (f.opThreshold != null) parts.push(`op ${f.opThreshold.toPrecision(3)}`);
  return parts.join(' · ');
}

function readStudyUidFromLocation(): string | null {
  if (typeof window === 'undefined') return null;
  try {
    // OHIF viewer route uses StudyInstanceUIDs as CSV (compare mode supports multiple).
    // We take the first entry and treat that as "the" study for this panel.
    const raw = new URLSearchParams(window.location.search).get(STUDY_URL_PARAM);
    if (!raw) return null;
    return raw.split(',')[0] || null;
  } catch {
    return null;
  }
}

const styles: Record<string, React.CSSProperties> = {
  // No fixed width (#154): `minWidth: 340` was wider than OHIF 3.6's right panel (about 248 px
  // at a 1710 px window) and clipped every card. The panel fills whatever holds it, the side
  // panel or the modal, and long words wrap instead of overflowing.
  panel: {
    width: '100%',
    maxWidth: 480,
    boxSizing: 'border-box',
    minHeight: 120,
    padding: 4,
    color: '#e8eef3',
    fontFamily: 'sans-serif',
    fontSize: 14,
    overflowWrap: 'anywhere',
  },
  panelTitle: {
    fontWeight: 600,
    marginBottom: 8,
  },
  dim: {
    fontWeight: 400,
    opacity: 0.7,
  },
  hint: {
    margin: '4px 0',
    fontSize: '0.85em',
    opacity: 0.6,
    lineHeight: 1.4,
  },
  completeBanner: {
    background: '#1f3550',
    color: '#fff',
    padding: '8px 10px',
    marginBottom: 8,
    borderRadius: 4,
    borderLeft: '4px solid #5b8fd1',
  },
  criticalBanner: {
    background: '#4a1626',
    color: '#fff',
    padding: '8px 10px',
    marginBottom: 8,
    borderRadius: 4,
    borderLeft: '4px solid #ff4f7b',
  },
  criticalTag: {
    display: 'inline-block',
    marginLeft: 8,
    padding: '0 6px',
    borderRadius: 3,
    background: '#ff4f7b',
    color: '#2a0a14',
    fontSize: '0.7em',
    fontWeight: 700,
    letterSpacing: 0.5,
    textTransform: 'uppercase',
    verticalAlign: 'middle',
  },
  errorBanner: {
    background: '#3a3f47',
    color: '#c8ced5',
    padding: '8px 10px',
    marginBottom: 8,
    borderRadius: 4,
    borderLeft: '4px solid #8a95a0',
    opacity: 0.85,
  },
  bannerName: {
    fontSize: '1em',
    fontWeight: 600,
    lineHeight: 1.3,
  },
  bannerResult: {
    fontSize: '0.85em',
    opacity: 0.9,
    marginTop: 2,
    lineHeight: 1.3,
  },
  negative: {
    margin: '4px 0 8px',
    fontSize: '0.85em',
    opacity: 0.85,
  },
  details: {
    fontSize: '0.8em',
    opacity: 0.85,
    borderTop: '1px solid #33404d',
    paddingTop: 6,
  },
  summary: {
    cursor: 'pointer',
  },
  detailRow: {
    marginTop: 4,
    fontFamily: 'monospace',
  },
  footnote: {
    fontSize: '0.75em',
    opacity: 0.75,
    marginTop: 8,
    fontStyle: 'italic',
  },
};

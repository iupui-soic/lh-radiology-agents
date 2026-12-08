/**
 * The name to show for an AI finding, in the findings panel and on the worklist chip.
 *
 * interpretation.runTools 1.2.0 (#154) sets `display` on a pixel-tool finding, and that is the
 * name. A finding published before 1.2.0 has no `display`, and its label carries the numbers and
 * the disclaimer in one sentence:
 *
 *   "Pneumothorax (screening p=0.51, raw 0.0298 vs op 0.0098); screening signal only, not a read"
 *   "Pulmonary edema screening negative (p=0.12 < 0.5, raw 0.004 vs op 0.05); model ran, ..."
 *
 * Every study already in the findings store, and every workflow in flight when 1.2.0 deploys,
 * holds findings of that shape. Shown whole, such a label is the card's title or one unwrapped
 * line on a worklist row. So for a finding WITHOUT `display`, and only then, the name is the
 * label up to its first " (" or ";", less a trailing "screening negative".
 *
 * This is the one place a label is cut, and it serves stored 1.1.0 findings only. New code reads
 * `display`. `critical` has no such fallback: when it is absent the UI does not guess it.
 */
export interface NamedFinding {
  toolId: string;
  label?: string | null;
  display?: string | null;
}

const SCREENING_NEGATIVE = /\s+screening negative$/i;

export function findingName(f: NamedFinding): string {
  if (f.display) return f.display;
  const head = (f.label ?? '').split(/ \(|;/, 1)[0].trim().replace(SCREENING_NEGATIVE, '');
  return head || f.toolId;
}

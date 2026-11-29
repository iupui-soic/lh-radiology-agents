/**
 * Who is reading (#163).
 *
 * The front door signs the browser in through the OpenMRS session and hands it a short-lived
 * viewer pass. `/openmrs/viewer-session/me` says who that is: the OpenMRS session cookie only
 * travels to /openmrs paths, and it does reach this one. Each call also renews the pass. The
 * worklist calls it once, for StudyOpenedEvent.radiologistId, and the extension calls it every
 * few minutes while someone is reading, so the pass outlives a long read but not a viewer left
 * open by someone who walked away.
 *
 * Everything here degrades to "no identity" and never throws: off the front door (the dev stack
 * serves OHIF directly) the path does not exist, and nothing else may break because of that.
 */

export const IDENTITY_PATH = '/openmrs/viewer-session/me';

/** Renewal period, well inside the 10-minute pass. */
export const RENEW_MS = 4 * 60_000;

/** A renewal needs input from the reader within this long (see startViewerSessionRenewal). */
export const ACTIVE_MS = 5 * 60_000;

/** What counts as someone reading. */
export const ACTIVITY_EVENTS = ['pointerdown', 'keydown', 'wheel', 'touchstart'] as const;

export interface ViewerIdentity {
  userUuid: string | null;
  providerUuid: string | null;
  display: string;
}

const text = (value: unknown): string | null =>
  typeof value === 'string' && value ? value : null;

export async function fetchViewerIdentity(
  fetchImpl: typeof fetch = fetch,
): Promise<ViewerIdentity | null> {
  try {
    const response = await fetchImpl(IDENTITY_PATH, {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) return null;
    const body = (await response.json()) as Record<string, unknown> | null;
    if (!body || typeof body !== 'object') return null;
    const userUuid = text(body.userUuid);
    const providerUuid = text(body.providerUuid);
    if (!userUuid && !providerUuid) return null;
    return { userUuid, providerUuid, display: text(body.display) ?? '' };
  } catch {
    return null;
  }
}

/** The id sent as StudyOpenedEvent.radiologistId: the Provider, or nothing. A user uuid is a
 *  different identifier space, so it is never sent in the Provider's place. */
export function readerId(identity: ViewerIdentity | null): string | undefined {
  return identity?.providerUuid ?? undefined;
}

export interface RenewalDeps {
  fetchImpl?: typeof fetch;
  setIntervalImpl?: (handler: () => void, ms: number) => unknown;
  clearIntervalImpl?: (timer: unknown) => void;
  now?: () => number;
  doc?: Pick<Document, 'addEventListener' | 'removeEventListener' | 'visibilityState'>;
}

/**
 * Keeps the viewer pass alive for someone who is reading.
 *
 * Every renewal also keeps the OpenMRS session alive, the session of the account that signs
 * reports, so a viewer left open by someone who walked away must stop renewing and let OpenMRS
 * time the session out as it would anywhere else. So: one renewal at start (a deep link opened
 * with an old pass does not wait a period), then a renewal each RENEW_MS only while the tab is
 * visible and the reader used it within ACTIVE_MS. When input comes back after a stretch without
 * renewals (a laptop waking up, a reader back from a break), that first input renews at once.
 * Returns a function that stops it.
 */
export function startViewerSessionRenewal(deps: RenewalDeps = {}): () => void {
  const fetchImpl = deps.fetchImpl ?? ((input, init) => fetch(input, init));
  const setIntervalImpl = deps.setIntervalImpl ?? ((handler, ms) => setInterval(handler, ms));
  const clearIntervalImpl =
    deps.clearIntervalImpl ?? ((timer) => clearInterval(timer as ReturnType<typeof setInterval>));
  const now = deps.now ?? (() => Date.now());
  const doc = deps.doc ?? (typeof document === 'undefined' ? undefined : document);

  let lastInput = now();
  let lastRenewal = now();
  const visible = () => !doc || doc.visibilityState === 'visible';
  const renew = () => {
    lastRenewal = now();
    void fetchViewerIdentity(fetchImpl);
  };
  const onTick = () => {
    if (visible() && now() - lastInput <= ACTIVE_MS) renew();
  };
  const onInput = () => {
    lastInput = now();
    if (visible() && now() - lastRenewal >= RENEW_MS) renew();
  };

  renew();
  const timer = setIntervalImpl(onTick, RENEW_MS);
  for (const type of ACTIVITY_EVENTS) doc?.addEventListener(type, onInput, { passive: true });
  return () => {
    clearIntervalImpl(timer);
    for (const type of ACTIVITY_EVENTS) doc?.removeEventListener(type, onInput);
  };
}

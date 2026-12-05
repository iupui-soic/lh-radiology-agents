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
 * The one thing that acts on an answer is the renewal: a 401 means the OpenMRS session ended, and
 * the reader is sent through the sign-in and back to the same page (#167).
 */

export const IDENTITY_PATH = '/openmrs/viewer-session/me';

/** The front door's sign-in bridge; `?next=` brings the reader back afterwards (#167). */
export const SIGN_IN_PATH = '/openmrs/viewer-session';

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

/** The sign-in URL that comes back to `where` (path, query and hash of the current page). */
export function signInUrl(where: Pick<Location, 'pathname' | 'search' | 'hash'>): string {
  const next = `${where.pathname}${where.search}${where.hash}`;
  return `${SIGN_IN_PATH}?next=${encodeURIComponent(next)}`;
}

/** Sends the top window through the sign-in and back to this page (#167). */
export function sendToSignIn(win: Window = window): void {
  const target = signInUrl(win.location);
  try {
    (win.top ?? win).location.assign(target);
  } catch {
    win.location.assign(target); // a top window on another origin refuses us; move this one
  }
}

/** One renewal. 'signed-out' ONLY for a 401: the bridge answered and OpenMRS has no session.
 *  Anything else (404 off the front door, offline, a 5xx) says nothing about the session. */
async function renewPass(fetchImpl: typeof fetch): Promise<'signed-in' | 'signed-out' | 'unknown'> {
  try {
    const response = await fetchImpl(IDENTITY_PATH, {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (response.status === 401) return 'signed-out';
    return response.ok ? 'signed-in' : 'unknown';
  } catch {
    return 'unknown';
  }
}

export interface RenewalDeps {
  /** Called once when a renewal finds the OpenMRS session gone (#167). Defaults to sendToSignIn. */
  onSignedOut?: () => void;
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

  const onSignedOut = deps.onSignedOut ?? (() => sendToSignIn());

  let lastInput = now();
  let lastRenewal = now();
  let signedOut = false;
  const visible = () => !doc || doc.visibilityState === 'visible';
  // #167: a 401 here means the OpenMRS session ended (the bridge checks the session, not the pass),
  // and the pass would soon follow, leaving the images failing with nothing on screen. So the
  // reader is sent through the sign-in and back to this page, once. Only a 401 does it: off the
  // front door this path is not routed and answers 404, and then nothing changes.
  const renew = () => {
    if (signedOut) return;
    lastRenewal = now();
    void renewPass(fetchImpl).then((state) => {
      if (state !== 'signed-out' || signedOut) return;
      signedOut = true;
      onSignedOut();
    });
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

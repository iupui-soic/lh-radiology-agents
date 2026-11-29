/**
 * Who is reading (#163).
 *
 * The front door signs the browser in through the OpenMRS session and hands it a short-lived
 * viewer pass. `/openmrs/viewer-session/me` says who that is: the OpenMRS session cookie only
 * travels to /openmrs paths, and it does reach this one. Each call also renews the pass. The
 * worklist calls it once, for StudyOpenedEvent.radiologistId, and the extension calls it every
 * few minutes so the pass outlives a long read for as long as the OpenMRS session does.
 *
 * Everything here degrades to "no identity" and never throws: off the front door (the dev stack
 * serves OHIF directly) the path does not exist, and nothing else may break because of that.
 */

export const IDENTITY_PATH = '/openmrs/viewer-session/me';

/** Renewal period, well inside the 10-minute pass. */
export const RENEW_MS = 4 * 60_000;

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

/** The id sent as StudyOpenedEvent.radiologistId: the Provider when there is one. */
export function readerId(identity: ViewerIdentity | null): string | undefined {
  return identity?.providerUuid ?? identity?.userUuid ?? undefined;
}

export interface RenewalDeps {
  fetchImpl?: typeof fetch;
  setIntervalImpl?: (handler: () => void, ms: number) => unknown;
  clearIntervalImpl?: (timer: unknown) => void;
  doc?: Pick<Document, 'addEventListener' | 'removeEventListener' | 'visibilityState'>;
}

/**
 * Renews the viewer pass every RENEW_MS, and as soon as the tab is visible again (a laptop
 * waking up after the pass ran out). Returns a function that stops it.
 */
export function startViewerSessionRenewal(deps: RenewalDeps = {}): () => void {
  const fetchImpl = deps.fetchImpl ?? ((input, init) => fetch(input, init));
  const setIntervalImpl = deps.setIntervalImpl ?? ((handler, ms) => setInterval(handler, ms));
  const clearIntervalImpl =
    deps.clearIntervalImpl ?? ((timer) => clearInterval(timer as ReturnType<typeof setInterval>));
  const doc = deps.doc ?? (typeof document === 'undefined' ? undefined : document);

  const renew = () => {
    void fetchViewerIdentity(fetchImpl);
  };
  const onVisibility = () => {
    if (doc?.visibilityState === 'visible') renew();
  };
  const timer = setIntervalImpl(renew, RENEW_MS);
  doc?.addEventListener('visibilitychange', onVisibility);
  return () => {
    clearIntervalImpl(timer);
    doc?.removeEventListener('visibilitychange', onVisibility);
  };
}

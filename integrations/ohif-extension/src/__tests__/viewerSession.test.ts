/**
 * Who is reading, and keeping the viewer pass alive (#163). See api/viewerSession.ts.
 */
import { describe, expect, it, vi } from 'vitest';

import {
  ACTIVE_MS,
  ACTIVITY_EVENTS,
  IDENTITY_PATH,
  RENEW_MS,
  SIGN_IN_PATH,
  fetchViewerIdentity,
  readerId,
  sendToSignIn,
  signInUrl,
  startViewerSessionRenewal,
} from '../api/viewerSession';

const json = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), { status });

describe('fetchViewerIdentity', () => {
  it('reads the signed-in user from the bridge, sending the session cookie', async () => {
    const fetchImpl = vi.fn(async () =>
      json({ userUuid: 'user-1', providerUuid: 'prov-1', display: 'Dr Reader' }),
    );
    await expect(fetchViewerIdentity(fetchImpl as unknown as typeof fetch)).resolves.toEqual({
      userUuid: 'user-1',
      providerUuid: 'prov-1',
      display: 'Dr Reader',
    });
    expect(fetchImpl).toHaveBeenCalledWith(
      IDENTITY_PATH,
      expect.objectContaining({ credentials: 'same-origin' }),
    );
  });

  it.each([
    ['not signed in', async () => json({ error: 'not signed in to OpenMRS' }, 401)],
    ['off the front door', async () => new Response('not found', { status: 404 })],
    ['offline', async () => Promise.reject(new TypeError('Failed to fetch'))],
    ['not an identity', async () => json({ generatedAt: 't', items: [] })],
    ['not JSON', async () => new Response('<html>', { status: 200 })],
  ])('is null, never an error, when %s', async (_label, handler) => {
    await expect(fetchViewerIdentity(vi.fn(handler) as unknown as typeof fetch)).resolves.toBeNull();
  });
});

describe('readerId', () => {
  it('is the Provider or nothing, never the user uuid in its place', () => {
    expect(readerId({ userUuid: 'u', providerUuid: 'p', display: '' })).toBe('p');
    expect(readerId({ userUuid: 'u', providerUuid: null, display: '' })).toBeUndefined();
    expect(readerId(null)).toBeUndefined();
  });
});

describe('startViewerSessionRenewal', () => {
  const rig = (visibility: DocumentVisibilityState = 'visible') => {
    let tick: (() => void) | undefined;
    let period = 0;
    let clock = 1_000_000;
    const listeners: Record<string, () => void> = {};
    const doc = {
      visibilityState: visibility,
      addEventListener: vi.fn((type: string, fn: () => void) => {
        listeners[type] = fn;
      }),
      removeEventListener: vi.fn((type: string) => {
        delete listeners[type];
      }),
    };
    const fetchImpl = vi.fn(async () => json({ userUuid: 'user-1', providerUuid: null }));
    const clearIntervalImpl = vi.fn();
    const stop = startViewerSessionRenewal({
      fetchImpl: fetchImpl as unknown as typeof fetch,
      setIntervalImpl: (handler, ms) => {
        tick = handler;
        period = ms;
        return 'timer-1';
      },
      clearIntervalImpl,
      now: () => clock,
      doc: doc as unknown as Document,
    });
    return {
      tick: () => tick?.(),
      period,
      listeners,
      fetchImpl,
      clearIntervalImpl,
      stop,
      advance: (ms: number) => {
        clock += ms;
      },
      input: (type: string = 'pointerdown') => listeners[type]?.(),
    };
  };

  it('renews once at start, so a deep link with an old pass does not wait a period', () => {
    const r = rig();
    expect(r.fetchImpl).toHaveBeenCalledTimes(1);
    expect(r.fetchImpl).toHaveBeenCalledWith(IDENTITY_PATH, expect.anything());
  });

  it('renews each period, well inside the 10-minute pass, while the reader is active', () => {
    const r = rig();
    expect(r.period).toBe(RENEW_MS);
    expect(RENEW_MS).toBeLessThan(10 * 60_000);
    r.advance(RENEW_MS - 1_000);
    r.input();
    r.advance(1_000);
    r.tick();
    expect(r.fetchImpl).toHaveBeenCalledTimes(2);
  });

  it('stops renewing when nobody has used the viewer, so OpenMRS can time the session out', () => {
    const r = rig();
    r.advance(ACTIVE_MS + 1);
    r.tick();
    expect(r.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it('does not renew while the tab is hidden, even right after input', () => {
    const r = rig('hidden');
    r.fetchImpl.mockClear();
    r.advance(RENEW_MS);
    r.input();
    r.tick();
    expect(r.fetchImpl).not.toHaveBeenCalled();
  });

  it('renews at once on the first input after a stretch without renewals', () => {
    const r = rig();
    r.advance(ACTIVE_MS + RENEW_MS);
    r.tick();
    expect(r.fetchImpl).toHaveBeenCalledTimes(1);
    r.input('keydown');
    expect(r.fetchImpl).toHaveBeenCalledTimes(2);
    r.input('keydown');
    expect(r.fetchImpl).toHaveBeenCalledTimes(2);
  });

  it('counts pointer, key, wheel and touch input as reading', () => {
    const r = rig();
    for (const type of ACTIVITY_EVENTS) expect(r.listeners[type]).toBeDefined();
  });

  it('stops cleanly', () => {
    const r = rig();
    r.stop();
    expect(r.clearIntervalImpl).toHaveBeenCalledWith('timer-1');
    for (const type of ACTIVITY_EVENTS) expect(r.listeners[type]).toBeUndefined();
  });
});

// #167: the OpenMRS session ends mid-read. The renewal is the one place that notices.
describe('session ended mid-read', () => {
  const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

  const run = (...answers: Array<() => Promise<Response>>) => {
    let tick: (() => void) | undefined;
    let call = 0;
    // One answer per renewal, in order; the last repeats.
    const fetchImpl = vi.fn(() => answers[Math.min(call++, answers.length - 1)]());
    const onSignedOut = vi.fn();
    startViewerSessionRenewal({
      fetchImpl: fetchImpl as unknown as typeof fetch,
      onSignedOut,
      setIntervalImpl: (handler) => {
        tick = handler;
        return 't';
      },
      clearIntervalImpl: () => {},
      now: () => 0, // the reader is always "active", so every tick renews
      doc: {
        visibilityState: 'visible',
        addEventListener: () => {},
        removeEventListener: () => {},
      } as unknown as Document,
    });
    return { fetchImpl, onSignedOut, tick: () => tick?.() };
  };

  const signedIn = async () =>
    json({ userUuid: 'u', providerUuid: 'p', display: 'Dr R', mode: 'openmrs' });
  const endedUnder = (mode?: string) => async () =>
    json({ error: 'not signed in to OpenMRS', ...(mode ? { mode } : {}) }, 401);

  it('openmrs host, signed in, then a 401: sends the reader to sign in, once', async () => {
    const r = run(signedIn, endedUnder('openmrs'));
    await flush(); // the renewal at start: signed in
    expect(r.onSignedOut).not.toHaveBeenCalled();
    r.tick(); // the session has ended
    await flush();
    expect(r.onSignedOut).toHaveBeenCalledOnce();
    r.tick();
    r.tick();
    await flush();
    expect(r.onSignedOut).toHaveBeenCalledOnce();
    expect(r.fetchImpl).toHaveBeenCalledTimes(2); // no more renewals once signed out
  });

  it('openmrs host, a first answer of 401: the session ended before the first renewal', async () => {
    const r = run(endedUnder('openmrs'));
    await flush();
    expect(r.onSignedOut).toHaveBeenCalledOnce();
  });

  it.each([
    ['shared host, no OpenMRS session', endedUnder('shared')],
    ['older worklist-api that does not say the mode', endedUnder()],
  ])('%s: a 401 moves nothing, first answer or after signed in', async (_name, ended) => {
    const first = run(ended);
    await flush();
    first.tick();
    first.tick();
    await flush();
    expect(first.onSignedOut).not.toHaveBeenCalled();
    expect(first.fetchImpl).toHaveBeenCalledTimes(3); // renewals carry on as before

    const later = run(signedIn, ended);
    await flush();
    later.tick();
    await flush();
    expect(later.onSignedOut).not.toHaveBeenCalled();
  });

  it.each([
    ['off the front door (dev stack)', async () => new Response('not found', { status: 404 })],
    ['offline', async () => Promise.reject(new TypeError('Failed to fetch'))],
    ['bridge error', async () => new Response('', { status: 502 })],
    ['signed in', async () => json({ userUuid: 'u', providerUuid: 'p', display: 'Dr R' })],
  ])('%s: nothing changes', async (_name, answer) => {
    const r = run(signedIn, answer);
    await flush();
    r.tick();
    await flush();
    expect(r.onSignedOut).not.toHaveBeenCalled();
    expect(r.fetchImpl).toHaveBeenCalledTimes(2); // renewals carry on as before
  });
});

describe('signInUrl / sendToSignIn', () => {
  const study = { pathname: '/viewer', search: '?StudyInstanceUIDs=1.2.3&accession=A1', hash: '#x' };

  it('comes back to the same page: path, query and hash, encoded once', () => {
    expect(signInUrl(study)).toBe(
      `${SIGN_IN_PATH}?next=${encodeURIComponent('/viewer?StudyInstanceUIDs=1.2.3&accession=A1#x')}`,
    );
  });

  it('moves the top window', () => {
    const top = { location: { assign: vi.fn() } };
    const win = { location: { ...study, assign: vi.fn() }, top } as unknown as Window;
    sendToSignIn(win);
    expect(top.location.assign).toHaveBeenCalledWith(signInUrl(study));
    expect((win.location.assign as ReturnType<typeof vi.fn>)).not.toHaveBeenCalled();
  });

  it('moves this window when the top window refuses', () => {
    const top = { location: { assign: vi.fn(() => { throw new Error('cross-origin'); }) } };
    const win = { location: { ...study, assign: vi.fn() }, top } as unknown as Window;
    sendToSignIn(win);
    expect(win.location.assign).toHaveBeenCalledWith(signInUrl(study));
  });
});

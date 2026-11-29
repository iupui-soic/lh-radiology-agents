/**
 * Who is reading, and keeping the viewer pass alive (#163). See api/viewerSession.ts.
 */
import { describe, expect, it, vi } from 'vitest';

import {
  IDENTITY_PATH,
  RENEW_MS,
  fetchViewerIdentity,
  readerId,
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
  it('is the Provider when there is one, else the user, else nothing', () => {
    expect(readerId({ userUuid: 'u', providerUuid: 'p', display: '' })).toBe('p');
    expect(readerId({ userUuid: 'u', providerUuid: null, display: '' })).toBe('u');
    expect(readerId(null)).toBeUndefined();
  });
});

describe('startViewerSessionRenewal', () => {
  const rig = () => {
    let tick: (() => void) | undefined;
    let period = 0;
    const listeners: Record<string, () => void> = {};
    const doc = {
      visibilityState: 'hidden' as DocumentVisibilityState,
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
      doc: doc as unknown as Document,
    });
    return { tick: () => tick?.(), period, listeners, doc, fetchImpl, clearIntervalImpl, stop };
  };

  it('renews well inside the 10-minute pass', () => {
    const r = rig();
    expect(r.period).toBe(RENEW_MS);
    expect(RENEW_MS).toBeLessThan(10 * 60_000);
    r.tick();
    expect(r.fetchImpl).toHaveBeenCalledWith(IDENTITY_PATH, expect.anything());
  });

  it('renews as soon as the tab is visible again, and not while it is hidden', () => {
    const r = rig();
    r.listeners.visibilitychange();
    expect(r.fetchImpl).not.toHaveBeenCalled();
    r.doc.visibilityState = 'visible';
    r.listeners.visibilitychange();
    expect(r.fetchImpl).toHaveBeenCalledTimes(1);
  });

  it('stops cleanly', () => {
    const r = rig();
    r.stop();
    expect(r.clearIntervalImpl).toHaveBeenCalledWith('timer-1');
    expect(r.listeners.visibilitychange).toBeUndefined();
  });
});

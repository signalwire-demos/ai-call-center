import { describe, expect, it } from 'vitest';
import { sendOfflineOnSignOut } from './signOutStatus';

function fakeFetch(replies: Record<string, Array<{ status: number; body?: unknown }>>) {
  const calls: Array<{ url: string; auth?: string; body?: unknown }> = [];
  const impl = async (url: string, init?: RequestInit) => {
    const headers = (init?.headers ?? {}) as Record<string, string>;
    calls.push({ url, auth: headers.Authorization, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    const next = replies[url]?.shift() ?? { status: 500 };
    return new Response(next.body === undefined ? null : JSON.stringify(next.body), { status: next.status });
  };
  return { impl, calls };
}

const STATUS = '/api/queues/agent/status';
const REFRESH = '/api/auth/refresh';

describe('sendOfflineOnSignOut', () => {
  it('sends Offline once when the access token works', async () => {
    const { impl, calls } = fakeFetch({ [STATUS]: [{ status: 200 }] });
    await sendOfflineOnSignOut('live', 'refresh', impl);
    expect(calls).toEqual([{ url: STATUS, auth: 'Bearer live', body: { status: 'offline' } }]);
  });

  it('refreshes an expired access token and sends Offline again', async () => {
    const { impl, calls } = fakeFetch({
      [STATUS]: [{ status: 401 }, { status: 200 }],
      [REFRESH]: [{ status: 200, body: { access_token: 'fresh' } }],
    });
    await sendOfflineOnSignOut('expired', 'refresh', impl);
    expect(calls.map((c) => [c.url, c.auth])).toEqual([
      [STATUS, 'Bearer expired'],
      [REFRESH, undefined],
      [STATUS, 'Bearer fresh'],
    ]);
    expect(calls[1].body).toEqual({ refresh_token: 'refresh' });
  });

  it('stops when the refresh is refused', async () => {
    const { impl, calls } = fakeFetch({ [STATUS]: [{ status: 401 }], [REFRESH]: [{ status: 401 }] });
    await sendOfflineOnSignOut('expired', 'dead', impl);
    expect(calls.map((c) => c.url)).toEqual([STATUS, REFRESH]);
  });

  it('does not refresh after any other failure', async () => {
    const { impl, calls } = fakeFetch({ [STATUS]: [{ status: 500 }] });
    await sendOfflineOnSignOut('live', 'refresh', impl);
    expect(calls.map((c) => c.url)).toEqual([STATUS]);
  });

  it('uses the refresh token when there is no access token', async () => {
    const { impl, calls } = fakeFetch({
      [STATUS]: [{ status: 200 }],
      [REFRESH]: [{ status: 200, body: { access_token: 'fresh' } }],
    });
    await sendOfflineOnSignOut(null, 'refresh', impl);
    expect(calls.map((c) => [c.url, c.auth])).toEqual([[REFRESH, undefined], [STATUS, 'Bearer fresh']]);
  });

  it('sends nothing without tokens, and never throws', async () => {
    const { impl, calls } = fakeFetch({});
    await sendOfflineOnSignOut(null, null, impl);
    expect(calls).toEqual([]);
    await expect(
      sendOfflineOnSignOut('live', 'refresh', async () => {
        throw new Error('offline');
      }),
    ).resolves.toBeUndefined();
  });
});

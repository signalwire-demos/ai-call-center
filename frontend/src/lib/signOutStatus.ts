// Offline, sent as an agent signs out.
//
// Leaving is a choice: Offline now, not after the disconnect grace (which
// would bring the agent back as Available when they next sign in). The
// access token may have expired in a tab left open, so a 401 gets one
// refresh and a retry. The tokens are passed in rather than read from
// storage, which sign-out clears straight after, and the refreshed one is
// never stored: the shared refresh in services/api writes it back, which
// would sign the tab in again.

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

export async function sendOfflineOnSignOut(
  accessToken: string | null,
  refreshToken: string | null,
  fetchImpl: FetchLike = fetch,
): Promise<void> {
  const putOffline = (bearer: string) =>
    fetchImpl('/api/queues/agent/status', {
      method: 'PUT',
      keepalive: true,
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${bearer}` },
      body: JSON.stringify({ status: 'offline' }),
    });

  try {
    if (accessToken) {
      const sent = await putOffline(accessToken);
      if (sent.status !== 401) return;
    }
    if (!refreshToken) return;
    const refreshed = await fetchImpl('/api/auth/refresh', {
      method: 'POST',
      keepalive: true,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: refreshToken }),
    });
    if (!refreshed.ok) return;
    const { access_token: fresh } = await refreshed.json();
    if (fresh) await putOffline(fresh);
  } catch {
    // Signing out goes ahead regardless; the disconnect grace is the backstop.
  }
}

/**
 * Whether an access token has expired, or will within `marginSeconds`: its
 * JWT `exp` claim against `nowSeconds`. No token, or one it can't read, counts
 * as expired (the caller refreshes, which settles it either way).
 *
 * The page refreshes its token only when an HTTP call is refused, so a socket
 * reconnecting in the minute after an expiry would handshake with a dead
 * token: the server would join it to no rooms and, finding no browser, take
 * the agent Offline while the page still showed Available.
 */
export function tokenExpired(token: string | null | undefined, nowSeconds: number, marginSeconds = 30): boolean {
  if (!token) return true;
  try {
    const part = token.split('.')[1];
    if (!part) return true;
    const json = atob(part.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(part.length / 4) * 4, '='));
    const exp = Number(JSON.parse(json).exp);
    return !Number.isFinite(exp) || exp - marginSeconds <= nowSeconds;
  } catch {
    return true;
  }
}

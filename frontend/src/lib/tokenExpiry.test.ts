import { describe, expect, it } from 'vitest';
import { tokenExpired } from './tokenExpiry';

function jwt(exp: number): string {
  const b64 = (o: object) => btoa(JSON.stringify(o)).replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_');
  return `${b64({ alg: 'HS256' })}.${b64({ sub: '1', exp })}.sig`;
}

describe('tokenExpired', () => {
  const now = 1_793_800_000;

  it('says a token past its exp, or about to be, has expired', () => {
    expect(tokenExpired(jwt(now - 10), now)).toBe(true);
    expect(tokenExpired(jwt(now + 10), now)).toBe(true);   // within the margin
  });

  it('keeps a token with time left', () => {
    expect(tokenExpired(jwt(now + 600), now)).toBe(false);
  });

  it('treats no token, or one it cannot read, as expired', () => {
    expect(tokenExpired(null, now)).toBe(true);
    expect(tokenExpired('not-a-jwt', now)).toBe(true);
  });
});

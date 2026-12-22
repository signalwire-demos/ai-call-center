import { describe, expect, it } from 'vitest';
import { isAuthRefusal } from './authErrors';

const reply = (status: number) => ({ response: { status } });

describe('isAuthRefusal', () => {
  it('treats a 401 or another 4xx from the server as a refusal', () => {
    expect(isAuthRefusal(reply(401))).toBe(true);
    expect(isAuthRefusal(reply(403))).toBe(true);
    expect(isAuthRefusal(reply(422))).toBe(true);
  });

  it('does not treat a server or proxy failure as a refusal', () => {
    expect(isAuthRefusal(reply(500))).toBe(false);
    expect(isAuthRefusal(reply(502))).toBe(false);
    expect(isAuthRefusal(reply(503))).toBe(false);
  });

  it('does not treat a request that got no answer as a refusal', () => {
    expect(isAuthRefusal(new Error('Network Error'))).toBe(false);
    expect(isAuthRefusal({ code: 'ECONNABORTED' })).toBe(false);
    expect(isAuthRefusal(null)).toBe(false);
    expect(isAuthRefusal(undefined)).toBe(false);
  });

  it('treats timeouts and rate limits as try-again', () => {
    expect(isAuthRefusal(reply(408))).toBe(false);
    expect(isAuthRefusal(reply(429))).toBe(false);
  });
});

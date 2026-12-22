import { describe, expect, it } from 'vitest';
import { declineCanBeRetried } from './declineOutcome';

describe('declineCanBeRetried', () => {
  it('keeps the banner when the decline got no answer', () => {
    expect(declineCanBeRetried(new Error('Network Error'))).toBe(true);
  });

  it('keeps the banner when the server failed', () => {
    expect(declineCanBeRetried({ response: { status: 500 } })).toBe(true);
  });

  it('drops the banner when the offer is no longer theirs', () => {
    expect(declineCanBeRetried({ response: { status: 409 } })).toBe(false);
    expect(declineCanBeRetried({ response: { status: 404 } })).toBe(false);
  });
});

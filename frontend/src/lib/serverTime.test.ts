import { describe, expect, it } from 'vitest';
import { queueWaitSeconds, secondsSince } from './serverTime';

const NOW = Date.parse('2026-10-26T19:45:00Z');

describe('secondsSince', () => {
  it('reads a designator-less server timestamp as UTC', () => {
    expect(secondsSince('2026-10-26T19:44:00', NOW)).toBe(60);
  });
});

describe('queueWaitSeconds', () => {
  it('counts earlier queue stays plus the open one, not the AI conversation', () => {
    // Arrived 19:40 (four minutes with the AI and an agent), waited 17 s
    // before an agent answered, back in the queue since 19:44:45.
    const call = {
      created_at: '2026-10-26T19:40:00',
      queue_wait_earlier_seconds: 17,
      queue_wait_since: '2026-10-26T19:44:45',
    };
    expect(queueWaitSeconds(call, NOW)).toBe(32);
  });

  it('stops the clock while nobody is queued (offered or answered)', () => {
    expect(queueWaitSeconds({ created_at: '2026-10-26T19:40:00', queue_wait_earlier_seconds: 17,
      queue_wait_since: null }, NOW)).toBe(17);
  });

  it("falls back to the call's age without a queue timeline", () => {
    expect(queueWaitSeconds({ created_at: '2026-10-26T19:44:00' }, NOW)).toBe(60);
  });
});

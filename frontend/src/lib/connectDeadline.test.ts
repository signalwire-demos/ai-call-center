import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ConnectTimeout, CONNECT_FAILED_MESSAGE, connectDeadline } from './connectDeadline';

describe('connectDeadline', () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it('passes through a step that settles in time', async () => {
    const within = connectDeadline(1000);
    await expect(within(Promise.resolve('leg'))).resolves.toBe('leg');
    await expect(within(Promise.reject(new Error('mic refused')))).rejects.toThrow('mic refused');
  });

  it('fails a step that never settles, with words for the agent', async () => {
    const within = connectDeadline(1000);
    const hung = within(new Promise(() => {}));
    const seen = expect(hung).rejects.toBeInstanceOf(ConnectTimeout);
    await vi.advanceTimersByTimeAsync(1000);
    await seen;
    await expect(hung).rejects.toThrow(CONNECT_FAILED_MESSAGE);
  });

  it('gives a later step only what is left of the one deadline', async () => {
    const within = connectDeadline(1000);
    let dialed!: (leg: string) => void;
    const dial = within(new Promise<string>((resolve) => { dialed = resolve; }));
    await vi.advanceTimersByTimeAsync(800);
    dialed('leg');
    await expect(dial).resolves.toBe('leg');

    const start = within(new Promise(() => {}));
    const seen = expect(start).rejects.toBeInstanceOf(ConnectTimeout);
    await vi.advanceTimersByTimeAsync(200);
    await seen;
  });

  it('fails at once when the deadline has already passed', async () => {
    const within = connectDeadline(1000);
    await vi.advanceTimersByTimeAsync(1500);
    const late = within(new Promise(() => {}));
    const seen = expect(late).rejects.toBeInstanceOf(ConnectTimeout);
    await vi.advanceTimersByTimeAsync(0);
    await seen;
    // A step already settled does not slip through a spent deadline.
    await expect(within(Promise.resolve('leg'))).rejects.toBeInstanceOf(ConnectTimeout);
  });

  it('fails a step that settles after the deadline when the timer ran late', async () => {
    let clock = 0;
    const within = connectDeadline(1000, () => clock);
    let dialed!: (leg: string) => void;
    const dial = within(new Promise<string>((resolve) => { dialed = resolve; }));
    clock = 1500;  // past the deadline, and the timer has not fired
    dialed('leg');
    await expect(dial).rejects.toBeInstanceOf(ConnectTimeout);
  });
});

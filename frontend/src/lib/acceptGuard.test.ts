import { describe, expect, it } from 'vitest';
import { acceptGuard } from './acceptGuard';

describe('acceptGuard', () => {
  it('runs one accept at a time: a second click while the first runs does nothing', async () => {
    const accepting = { current: false };
    let dials = 0;
    let finish!: () => void;
    const accept = acceptGuard(accepting, () => false)(async () => {
      dials++;
      await new Promise<void>((resolve) => { finish = resolve; });
    });

    const first = accept();
    await accept();
    finish();
    await first;

    expect(dials).toBe(1);
    expect(accepting.current).toBe(false);
  });

  it('refuses while already on a call', async () => {
    let dials = 0;
    const accept = acceptGuard({ current: false }, () => true)(async () => { dials++; });

    await expect(accept()).rejects.toThrow("You're on a call");
    expect(dials).toBe(0);
  });

  it('lets the next accept run after one fails', async () => {
    const accepting = { current: false };
    const accept = acceptGuard(accepting, () => false)(async () => { throw new Error('dial failed'); });

    await expect(accept()).rejects.toThrow('dial failed');
    expect(accepting.current).toBe(false);
  });
});

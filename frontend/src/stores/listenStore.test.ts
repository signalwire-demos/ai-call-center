import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { stopMonitor } = vi.hoisted(() => ({ stopMonitor: vi.fn(() => Promise.resolve()) }));
vi.mock('../services/api', () => ({ callControlApi: { stopMonitor } }));

import {
  HANDOVER_MS, beginStart, claimPlayer, dropListen, endStart, holdCall, releasePlayer,
  setListening, setMuted, useListenStore,
} from './listenStore';

const listens = () => useListenStore.getState().listens;

describe('a Listen belongs to the call', () => {
  beforeEach(() => {
    vi.stubGlobal('window', globalThis);
    vi.useFakeTimers();
    useListenStore.setState({ listens: {} });
    stopMonitor.mockClear();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  // Clicking a call in the calls list opens its contact: the list's row goes
  // and the contact page's control arrives. The Listen started on the row
  // must carry over.
  it('carries over from the row to the contact page that replaces it', () => {
    const leaveRow = holdCall('7');
    setListening('7', 'abc', 'row');

    leaveRow();
    releasePlayer('7', 'row');
    vi.advanceTimersByTime(HANDOVER_MS / 2);
    const leavePage = holdCall('7');
    claimPlayer('7', 'page');
    vi.advanceTimersByTime(HANDOVER_MS * 2);

    expect(listens()['7']).toEqual({ session: 'abc', player: 'page', muted: false });
    expect(stopMonitor).not.toHaveBeenCalled();
    leavePage();
  });

  it('stops once no control for the call is left on the page', () => {
    const leave = holdCall('7');
    setListening('7', 'abc', 'row');

    leave();
    vi.advanceTimersByTime(HANDOVER_MS + 1);

    expect(listens()['7']).toBeUndefined();
    expect(stopMonitor).toHaveBeenCalledWith('7', 'abc');
  });

  it('plays on one control at a time', () => {
    setListening('7', 'abc', 'row');
    claimPlayer('7', 'page');
    expect(listens()['7'].player).toBe('row');

    releasePlayer('7', 'row');
    claimPlayer('7', 'page');
    expect(listens()['7'].player).toBe('page');
  });

  it('stays muted when another control takes the playing over', () => {
    setListening('7', 'abc', 'row');
    setMuted('7', true);
    releasePlayer('7', 'row');
    claimPlayer('7', 'page');
    expect(listens()['7']).toEqual({ session: 'abc', player: 'page', muted: true });
  });

  it('counts the wait from the last leaving, not the first', () => {
    setListening('7', 'abc', null);
    holdCall('7')();
    vi.advanceTimersByTime(HANDOVER_MS - 500);
    holdCall('7')();                       // back, and gone again
    vi.advanceTimersByTime(HANDOVER_MS - 500);
    expect(listens()['7']).toBeDefined();  // the first wait is over, the second is not
    vi.advanceTimersByTime(600);
    expect(listens()['7']).toBeUndefined();
    expect(stopMonitor).toHaveBeenCalledTimes(1);
  });

  it('lets one control start a call at a time', () => {
    expect(beginStart('7')).toBe(true);
    expect(beginStart('7')).toBe(false);
    endStart('7');
    expect(beginStart('7')).toBe(true);
    endStart('7');
  });

  it('a stale stop leaves a newer Listen of the same call alone', () => {
    setListening('7', 'new', 'row');
    dropListen('7', 'old');
    expect(listens()['7'].session).toBe('new');
  });
});

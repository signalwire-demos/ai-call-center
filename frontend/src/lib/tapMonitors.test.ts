import { describe, expect, it } from 'vitest';
import { addMonitor, playsFor, removeMonitor, setMonitorMuted } from './tapMonitors';

describe('tapMonitors', () => {
  it('lets one panel per call play, and the room go with the last', () => {
    addMonitor(41, 'rail');
    addMonitor('41', 'detail');
    expect(playsFor(41, 'rail')).toBe(true);
    expect(playsFor(41, 'detail')).toBe(false);

    expect(removeMonitor(41, 'rail')).toBe(false);   // the detail view still listens
    expect(playsFor(41, 'detail')).toBe(true);       // and now it plays
    expect(removeMonitor(41, 'detail')).toBe(true);  // last one: leave the room
  });

  it('plays through a panel that is not muted', () => {
    addMonitor(9, 'rail');
    addMonitor(9, 'detail');
    setMonitorMuted(9, 'rail', true);                // muting the one playing...
    expect(playsFor(9, 'rail')).toBe(false);
    expect(playsFor(9, 'detail')).toBe(true);        // ...hands it to the other
    setMonitorMuted(9, 'detail', true);              // both muted: silence
    expect(playsFor(9, 'rail') || playsFor(9, 'detail')).toBe(false);
    removeMonitor(9, 'rail');
    removeMonitor(9, 'detail');
  });

  it('keeps calls apart', () => {
    addMonitor(1, 'a');
    addMonitor(2, 'b');
    expect(playsFor(1, 'a') && playsFor(2, 'b')).toBe(true);
    expect(removeMonitor(1, 'a')).toBe(true);
    expect(removeMonitor(2, 'b')).toBe(true);
  });

  it('counts a panel once however often it registers', () => {
    addMonitor(5, 'a');
    addMonitor(5, 'a');
    expect(removeMonitor(5, 'a')).toBe(true);
  });
});

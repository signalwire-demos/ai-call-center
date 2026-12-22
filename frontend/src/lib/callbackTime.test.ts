import { describe, expect, it } from 'vitest';
import { formatDue, toLocalInput } from './callbackTime';

// The server sends UTC with no zone marker.
const server = (d: Date) => d.toISOString().replace('Z', '');
const now = new Date(2026, 11, 22, 10, 0);
const at = (day: number, hour: number, minute = 0) => new Date(2026, 11, day, hour, minute);

describe('formatDue', () => {
  it('names the day as the viewer would', () => {
    expect(formatDue(server(at(22, 15)), now.getTime(), 'en-US')).toMatch(/^Today 3:00/);
    expect(formatDue(server(at(23, 9, 30)), now.getTime(), 'en-US')).toMatch(/^Tomorrow 9:30/);
    expect(formatDue(server(at(25, 15)), now.getTime(), 'en-US')).toMatch(/^Fri 3:00/);
    expect(formatDue(server(at(30, 15)), now.getTime(), 'en-US')).toMatch(/^Dec 30 3:00/);
  });

  it('dates one that is already past', () => {
    expect(formatDue(server(at(21, 15)), now.getTime(), 'en-US')).toMatch(/^Dec 21 3:00/);
  });

  it('is empty for a callback with no time', () => {
    expect(formatDue(null)).toBe('');
  });
});

describe('toLocalInput', () => {
  it('reads back as the same moment', () => {
    const ms = at(23, 9, 5).getTime();
    expect(toLocalInput(ms)).toBe('2026-12-23T09:05');
    expect(new Date(toLocalInput(ms)).getTime()).toBe(ms);
  });
});

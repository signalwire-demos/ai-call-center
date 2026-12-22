import { describe, expect, it } from 'vitest';
import { holdFailure } from './holdFailure';

describe('holdFailure', () => {
  it('gives the agent their voice back when the server refused the hold', () => {
    expect(holdFailure({ response: { status: 503, data: { error: 'Redis', on_hold: false } } })).toBe('release');
    expect(holdFailure({ response: { status: 502, data: { error: 'No music', on_hold: false } } })).toBe('release');
    expect(holdFailure({ response: { status: 403, data: { error: 'Not your call' } } })).toBe('release');
  });

  it('keeps them silent on a 5xx that is not the server answering: a proxy, a crash', () => {
    expect(holdFailure({ response: { status: 502, data: '<html>Bad Gateway</html>' } })).toBe('unconfirmed');
    expect(holdFailure({ response: { status: 504 } })).toBe('unconfirmed');
    expect(holdFailure({ response: { status: 500, data: { error: 'Internal' } } })).toBe('unconfirmed');
  });

  it('keeps them on hold when the server says the music may be playing', () => {
    expect(holdFailure({ response: { status: 502, data: { on_hold: true } } })).toBe('stay');
  });

  it('keeps them silent when the answer never came: the music may have started', () => {
    expect(holdFailure({ message: 'timeout of 10000ms exceeded' })).toBe('unconfirmed');
    expect(holdFailure(new Error('Network Error'))).toBe('unconfirmed');
  });
});

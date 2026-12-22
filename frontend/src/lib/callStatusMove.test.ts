import { describe, expect, it } from 'vitest';
import { callStatusMove, outboundCallPlan } from './callStatusMove';

describe('callStatusMove', () => {
  it('makes an available agent busy when their call connects', () => {
    expect(callStatusMove('ringing', 'active', 'available', false)).toBe('busy');
  });

  it('starts wrap-up when a call they were talking on ends', () => {
    expect(callStatusMove('active', 'idle', 'busy', false)).toBe('after-call');
    expect(callStatusMove('ending', 'idle', 'busy', false)).toBe('after-call');
  });

  it('starts the countdown when the server put them in wrap-up first', () => {
    expect(callStatusMove('active', 'idle', 'after-call', false)).toBe('countdown');
  });

  it('ends an outbound attempt nobody answered: they were busy dialing', () => {
    expect(callStatusMove('ringing', 'idle', 'busy', true)).toBe('after-call');
  });

  it('leaves an incoming ring that stopped alone', () => {
    expect(callStatusMove('ringing', 'idle', 'available', false)).toBeNull();
    expect(callStatusMove('ringing', 'idle', 'busy', false)).toBeNull();
  });

  it('leaves a status the agent chose alone', () => {
    expect(callStatusMove('active', 'idle', 'break', false)).toBeNull();
    expect(callStatusMove('idle', 'active', 'busy', false)).toBeNull();
  });
});

describe('outboundCallPlan', () => {
  it('places a call from any status, busy for it, never through Available', () => {
    expect(outboundCallPlan('available', false)).toEqual({ allowed: true, returnTo: 'available' });
    expect(outboundCallPlan('after-call', false)).toEqual({ allowed: true, returnTo: 'available' });
  });

  it('brings an agent who was Offline or on Break back to it after the call', () => {
    expect(outboundCallPlan('offline', false)).toEqual({ allowed: true, returnTo: 'offline' });
    expect(outboundCallPlan('break', false)).toEqual({ allowed: true, returnTo: 'break' });
  });

  it('refuses while a call is being offered to them', () => {
    expect(outboundCallPlan('available', true).allowed).toBe(false);
  });
});

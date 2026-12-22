import { describe, expect, it } from 'vitest';
import { inActiveCalls } from './activeCallsScope';

describe('inActiveCalls', () => {
  it('leaves out queued and offered callers', () => {
    expect(inActiveCalls({ status: 'waiting', userId: 7 }, 7, true)).toBe(false);
    expect(inActiveCalls({ status: 'assigned', assigned_agent_id: 7 }, 7, true)).toBe(false);
  });

  it('shows a supervisor every live call', () => {
    expect(inActiveCalls({ status: 'active', userId: 1, assigned_agent_id: 2 }, 7, true)).toBe(true);
    expect(inActiveCalls({ status: 'ai_active', userId: 1 }, 7, true)).toBe(true);
  });

  it('shows an agent only the calls they placed or are handling', () => {
    expect(inActiveCalls({ status: 'active', userId: 1, assigned_agent_id: 7 }, 7, false)).toBe(true);
    expect(inActiveCalls({ status: 'ringing', userId: 7 }, 7, false)).toBe(true);
    expect(inActiveCalls({ status: 'active', userId: 1, assigned_agent_id: 2 }, 7, false)).toBe(false);
  });

  it('shows an agent nothing before they are known', () => {
    expect(inActiveCalls({ status: 'active', userId: 7 }, undefined, false)).toBe(false);
  });
});

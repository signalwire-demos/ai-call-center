/**
 * Precedence rules for the contact-detail panel (`deriveMode`).
 *
 * Rule 4 matters most. It matches on `handler_type === 'ai'`, which is a
 * permanent property of the call (it stays 'ai' after the call is over), so
 * without its terminal guard an ended AI call would resolve to `ai_monitor`
 * and put listen/whisper controls on a dead call. Every other rule keys off
 * live SDK state or off a status that a finished call cannot hold, so this
 * is the only branch that could outlive its call.
 */
import { describe, expect, it } from 'vitest';

import { deriveMode } from './useContactPanelMode';
import type { Call } from '../types/callcenter';

type Sdk = Parameters<typeof deriveMode>[0];

const IDLE_SDK: Sdk = {
  callState: 'idle',
  hasActiveCall: false,
  hasPendingAssignment: false,
};

function call(overrides: Partial<Call> = {}): Call {
  return { id: 1, status: 'ai_active', handler_type: 'ai', ...overrides } as Call;
}

describe('Rule 1:a live agent leg wins over anything the row says', () => {
  it('is human_active while the SDK is active, even on an ai_active row', () => {
    const mode = deriveMode({ ...IDLE_SDK, callState: 'active' }, call());
    expect(mode.kind).toBe('human_active');
  });

  it('is human_active when the SDK merely holds a call object', () => {
    const mode = deriveMode({ ...IDLE_SDK, hasActiveCall: true }, call());
    expect(mode.kind).toBe('human_active');
  });
});

describe('Rule 2:mid-transition SDK states show ringing', () => {
  it.each(['ringing', 'ending'] as const)('%s -> outbound_ringing', (callState) => {
    expect(deriveMode({ ...IDLE_SDK, callState }, undefined).kind)
      .toBe('outbound_ringing');
  });

  it('a pending assignment also counts', () => {
    expect(deriveMode({ ...IDLE_SDK, hasPendingAssignment: true }, undefined).kind)
      .toBe('outbound_ringing');
  });
});

describe('Rule 3:with no agent session the inbound row decides', () => {
  it('no row at all is idle', () => {
    expect(deriveMode(IDLE_SDK, undefined).kind).toBe('idle');
  });

  it.each(['waiting', 'assigned'] as const)(
    '%s shows the take-call banner',
    (status) => {
      expect(deriveMode(IDLE_SDK, call({ status })).kind).toBe('queued_pretake');
    },
  );

  // 'urgent' is a queue_status value (Call['status'] cannot hold it), so
  // matching the pre-take set against status alone would miss a call that
  // timed out in queue.
  it('an urgent queue_status still shows the take-call banner', () => {
    const mode = deriveMode(
      IDLE_SDK,
      call({ status: 'waiting', queue_status: 'urgent' }),
    );
    expect(mode.kind).toBe('queued_pretake');
  });

  it('queue_status takes precedence over a stale status field', () => {
    const mode = deriveMode(
      IDLE_SDK,
      call({ status: 'ai_active', handler_type: 'ai', queue_status: 'waiting' }),
    );
    expect(mode.kind).toBe('queued_pretake');
  });
});

describe('Rule 4:AI monitor surface, but only while the call is alive', () => {
  it('an in-flight AI call the agent is not on shows the monitor', () => {
    expect(deriveMode(IDLE_SDK, call({ status: 'ai_active' })).kind)
      .toBe('ai_monitor');
  });

  it('a live human-handled row the agent is not on is idle, not monitored', () => {
    expect(deriveMode(IDLE_SDK, call({ status: 'active', handler_type: 'human' })).kind)
      .toBe('idle');
  });

  // handler_type stays 'ai' forever, so without a terminal
  // guard these rows keep offering listen/whisper after the caller has gone.
  it.each(['ended', 'completed', 'failed'] as const)(
    'a %s AI call is idle, not ai_monitor',
    (status) => {
      expect(deriveMode(IDLE_SDK, call({ status, handler_type: 'ai' })).kind)
        .toBe('idle');
    },
  );

  // Teardown stamps endedAt before the status settles on some paths, so a
  // row can be over while still reading 'ai_active'.
  it('a row carrying endedAt is finished even if its status lags behind', () => {
    const mode = deriveMode(
      IDLE_SDK,
      call({ status: 'ai_active', handler_type: 'ai', endedAt: '2026-08-24T05:00:00Z' }),
    );
    expect(mode.kind).toBe('idle');
  });

});

describe('when the agent is on a call with another contact', () => {
  it("doesn't put that call's controls on this contact's page", () => {
    const sdk = { ...IDLE_SDK, callState: 'active' as const, hasActiveCall: true, legElsewhere: true };
    expect(deriveMode(sdk, undefined).kind).toBe('idle');
  });

  it("shows this contact's own call for what it is", () => {
    const sdk = { ...IDLE_SDK, callState: 'active' as const, hasActiveCall: true, legElsewhere: true };
    expect(deriveMode(sdk, call()).kind).toBe('ai_monitor');
    expect(deriveMode(sdk, call({ status: 'waiting', handler_type: 'human' })).kind).toBe('queued_pretake');
  });

  it("still shows the agent's call on that call's own page", () => {
    const sdk = { ...IDLE_SDK, callState: 'active' as const, hasActiveCall: true, legElsewhere: false };
    expect(deriveMode(sdk, call()).kind).toBe('human_active');
  });
});


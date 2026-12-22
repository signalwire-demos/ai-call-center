import { describe, expect, it } from 'vitest';
import { joinOfferAssignment } from './joinOffer';

// A backup ring as call_control sends it: the call is Call.to_dict.
const ring = (call: Record<string, unknown>, extra: Record<string, unknown> = {}) => ({
  type: 'backup',
  call: {
    id: 309,
    signalwireCallSid: 'sid-309',
    fromNumber: '+15550001',
    destination: '+15559999',
    direction: 'inbound',
    contactId: 41,
    queue_id: 'support',
    aiContext: { customer_name: 'Nina', reason: 'warranty' },
    contact: { id: 41, displayName: 'Nina Ortiz', phone: '+15550001' },
    ...call,
  },
  requesting_agent: { id: 293, name: 'Test Agent' },
  conference_name: 'interaction-309',
  leg_id: 322,
  call_db_id: 309,
  ...extra,
});

describe('joinOfferAssignment', () => {
  it('reads the caller, contact and AI context from the call', () => {
    const a = joinOfferAssignment(ring({}));
    expect(a.callerNumber).toBe('+15550001');
    expect(a.customerInfo).toEqual({ phone: '+15550001', name: 'Nina Ortiz', contactId: 41 });
    expect(a.context).toEqual({ customer_name: 'Nina', reason: 'warranty' });
    expect(a.callId).toBe('sid-309');
    expect(a.callDbId).toBe(309);
    expect(a.queueId).toBe('support');
    expect(a.conferenceName).toBe('interaction-309');
    expect(a.assignmentType).toBe('backup');
    expect(a.legId).toBe(322);
  });

  it("takes an outbound call's customer from the number we dialled", () => {
    const a = joinOfferAssignment(ring({ direction: 'outbound', fromNumber: '+15558888' }));
    expect(a.callerNumber).toBe('+15559999');
    expect(a.customerInfo.phone).toBe('+15559999');
  });

  it('carries an escalation whisper', () => {
    const a = joinOfferAssignment(ring({}, { type: 'escalation', whisper_mode: true, agent_call_sid: 'leg-321' }));
    expect(a.assignmentType).toBe('escalation');
    expect(a.whisperMode).toBe(true);
    expect(a.targetAgentCallSid).toBe('leg-321');
  });

  it('leaves out what an unlinked call lacks', () => {
    const a = joinOfferAssignment(ring({ contactId: null, contact: undefined, aiContext: null }));
    expect(a.customerInfo.contactId).toBeUndefined();
    expect(a.customerInfo.name).toBeUndefined();
    expect(a.context).toEqual({});
    expect(a.callerNumber).toBe('+15550001');
  });
});

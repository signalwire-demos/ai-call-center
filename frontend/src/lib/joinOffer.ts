import type { CallAssignment } from '../contexts/CallFabricContext';
import { mapCall } from './mapCall';

/** A backup or escalation ring (call_assignment of type 'backup' or
 *  'escalation', from call_control) as the banner and the join read it.
 *
 *  The ring carries the call as the backend's Call.to_dict, which spells
 *  most keys in camelCase. Read in snake_case, the ring would have no
 *  number, contact or AI context: the banner would say "Unknown caller", the
 *  join would send no context, and the joiner's page would have nothing to
 *  open the caller's page by. */
export function joinOfferAssignment(data: any): CallAssignment {
  const raw = data?.call || {};
  const call = mapCall(raw);
  // The customer's number: who called in, or who we dialled.
  const number = (call.direction === 'outbound' ? (call as any).destination : call.from_number) || '';
  return {
    callId: call.signalwire_call_sid || (call.id != null ? String(call.id) : ''),
    callDbId: data.call_db_id || Number(call.id),
    callerNumber: number,
    queueId: call.queue_id || '',
    context: (call as any).aiContext || {},
    agentId: 0,  // Will be set by the accepting agent
    agentName: '',
    conferenceName: data.conference_name,
    customerInfo: {
      phone: number,
      name: raw.contact?.displayName,
      contactId: call.contact_id ?? undefined,
    },
    assignmentType: data.type,
    requestingAgent: data.requesting_agent,
    whisperMode: data.whisper_mode || false,
    targetAgentCallSid: data.agent_call_sid,
    legId: data.leg_id,
  };
}

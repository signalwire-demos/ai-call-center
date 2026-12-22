import type { Call } from '../types/callcenter';

/**
 * Which call controls the server will let this user use on a call
 * (backend call_control), so someone on the call who isn't handling it (a
 * backup or an escalated supervisor) isn't shown controls that would 403:
 *
 * - `isHandler`: hold, transfer and return to queue are the handling agent's
 *   alone (Call.resolve_handler_id, sent as `handler_agent_id`).
 * - `ownsCall`: say, record, translate and backup need the call to be theirs
 *   (assigned to them, or owned) or a supervisory role
 *   (_require_call_ownership).
 *
 * Unknown (no call yet, a payload without the field) answers yes: the server
 * still decides.
 */
export function callControlAccess(
  call: Pick<Call, 'handler_agent_id' | 'assigned_agent_id' | 'userId'> | null | undefined,
  userId: number | string | null | undefined,
  isSupervisor: boolean,
): { isHandler: boolean; ownsCall: boolean } {
  const me = userId == null ? null : String(userId);
  const is = (id: number | null | undefined) => id != null && me != null && String(id) === me;
  const handlerId = call?.handler_agent_id;
  return {
    isHandler: handlerId == null || is(handlerId),
    ownsCall: !call || isSupervisor || is(call.assigned_agent_id) || is(call.userId),
  };
}

/**
 * The hang-up buttons for someone on a call. The handling agent ends it.
 * Anyone else on it, a backup or an escalated supervisor, leaves: only their
 * own line hangs up. For a supervisor (whom the server lets end any call),
 * End call hangs the customer up for everyone, so a supervisory role gets it
 * as an explicit End for everyone, beside Leave.
 */
export function hangUpControls(
  isHandler: boolean,
  isSupervisor: boolean,
): { leave: boolean; endForEveryone: boolean } {
  return { leave: !isHandler, endForEveryone: isHandler || isSupervisor };
}

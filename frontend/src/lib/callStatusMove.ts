type CallState = 'idle' | 'ringing' | 'active' | 'ending';

/**
 * The status move a change in this tab's call state makes (CallFabricContext):
 * available to busy when its call connects, busy to after-call when it ends.
 * 'countdown': the server's wrap-up arrived before the tab saw its call end,
 * so only the countdown starts.
 *
 * An outbound call sits at 'ringing' while the number rings, and the agent is
 * already busy (their own line joined the conference). An attempt nobody
 * answered ends from 'ringing': `outboundAttempt` counts it as a call end,
 * or the agent would stay Busy with no call. An incoming ring that stops is
 * not a call end.
 */
export function callStatusMove(
  prev: CallState,
  next: CallState,
  agentStatus: string,
  outboundAttempt: boolean,
): 'busy' | 'after-call' | 'countdown' | null {
  if (prev === next) return null;
  if (next === 'active') return agentStatus === 'available' ? 'busy' : null;
  const ended = next === 'idle'
    && (prev === 'active' || prev === 'ending' || (prev === 'ringing' && outboundAttempt));
  if (!ended) return null;
  if (agentStatus === 'busy') return 'after-call';
  if (agentStatus === 'after-call') return 'countdown';
  return null;
}

/**
 * How an agent who isn't on a call places an outbound one (CallFabricContext
 * makeCall): busy for it, whatever their status. Going through Available
 * would put them in the queue's pool, and a waiting caller could be offered
 * to them mid-dial, unseen, ending with them on Break. `returnTo` is where
 * the call's wrap-up ends:
 * an agent who was Offline or on Break goes back to it, anyone else to
 * Available. Refused while a call is being offered to them.
 */
export function outboundCallPlan(
  agentStatus: string,
  offerPending: boolean,
): { allowed: true; returnTo: 'available' | 'offline' | 'break' } | { allowed: false; reason: string } {
  if (offerPending) {
    return { allowed: false, reason: 'Answer or decline the call being offered to you first.' };
  }
  return {
    allowed: true,
    returnTo: agentStatus === 'offline' || agentStatus === 'break' ? agentStatus : 'available',
  };
}

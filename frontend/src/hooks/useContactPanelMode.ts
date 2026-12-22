/**
 * useContactPanelMode: derive what the contact-detail panel should render
 * from the agent's actual session state, not from the inbound Call row's
 * mutable status field.
 *
 * Why: `activeCallForContact.status` and `handler_type` belong to the
 * customer's call row, which is written by webhook chains (conference-join,
 * status-callback, AI post-prompt) and lags the agent's actual leg state.
 * Gating AI-vs-human controls on it would need every join path to flip the
 * row at exactly the right moment, or the UI shows AI controls while the
 * agent has a live human leg.
 *
 * The agent's SDK already knows the truth: `callState`, `activeCall`,
 * `pendingCallAssignment`. This hook treats the SDK as the authoritative
 * source for "what is the agent doing right now" and uses the inbound Call
 * row only as metadata (queue, AI context, contact linkage).
 *
 * Rule of thumb when wiring new UI: if it's something the agent is doing
 * (mute, hold, end-call, take-over), gate it on this hook. If it's
 * metadata about the call (queue label, AI context card, wait time, AI
 * summary), read from `activeCallForContact` directly.
 */

import { useCallFabricContext } from '../contexts/CallFabricContext';
import type { Call } from '../types/callcenter';

export type ContactPanelMode =
  /** No agent leg, no inbound call for this contact. Show "Call" / "Send AI" buttons. */
  | { kind: 'idle' }
  /** Contact has a call sitting in queue; agent hasn't accepted yet. Show "Take call" banner. */
  | { kind: 'queued_pretake'; call: Call }
  /**
   * Contact has an AI-handled call and the agent is not on it. This is the
   * supervisor / browse view: show listen/whisper/send-system-message
   * monitor surface, but no end/hold/mute (those are the agent's controls
   * and the viewing agent isn't on the leg).
   */
  | { kind: 'ai_monitor'; call: Call }
  /**
   * The agent has a live SDK leg (callState='active' or `activeCall` set).
   * This is the human-controls mode regardless of what the customer's Call
   * row says: once the SDK is in 'active', the agent is on a human leg
   * even if the customer-side row hasn't been webhook-updated yet.
   */
  | { kind: 'human_active'; call?: Call }
  /**
   * Agent's SDK is dialing out, ringing, or has a pending assignment. UI
   * shows "Calling…" / "Ringing…" / accept banner, no end/hold yet.
   */
  | { kind: 'outbound_ringing'; call?: Call };

/**
 * Convenience: most JSX gates only care about a few buckets. Destructure
 * these instead of pattern-matching `mode.kind` everywhere.
 */
export interface PanelModeFlags {
  mode: ContactPanelMode;
  /** Agent has (or is establishing) a live leg. Drives the "call active" header. */
  isAgentOnCall: boolean;
  /** Show full human controls (mute / hold / record / end). */
  showHumanControls: boolean;
  /**
   * Show AI-mode monitor surface (listen, send-system-message). Mutually
   * exclusive with showHumanControls: if the agent has joined an
   * AI-routed call, they're now human-handling it.
   */
  showAIMonitor: boolean;
  /** Show the "Take call" pre-pickup banner. */
  showTakeBanner: boolean;
  /** Show the "Calling…/Ringing…" pill. */
  showRinging: boolean;
  /** The agent's own call is with another contact: nothing of it shows here. */
  legElsewhere: boolean;
}

/**
 * Compute the panel mode from the agent's SDK session and (optionally) the
 * inbound Call row for the currently-viewed contact.
 *
 * Order of precedence is deliberate: the SDK wins. If `callState='active'`
 * the panel is human-active regardless of the inbound row's status. The
 * inbound row only gets consulted when there's no agent session to lean on.
 */
export function useContactPanelMode(
  contactInboundCall: Call | undefined | null,
  contactId?: number | string | null,
): PanelModeFlags {
  const { callState, activeCall, pendingCallAssignment, connectedCustomer } = useCallFabricContext();
  // The agent's own call is with another contact (known once they've
  // answered or the customer is in). Unknown counts as this page's.
  const callContact = connectedCustomer?.customerInfo?.contact_id;
  const legElsewhere = contactId != null && callContact != null && String(callContact) !== String(contactId);

  const mode = deriveMode(
    { callState, hasActiveCall: !!activeCall, hasPendingAssignment: !!pendingCallAssignment, legElsewhere },
    contactInboundCall ?? undefined,
  );

  return {
    mode,
    isAgentOnCall: mode.kind === 'human_active' || mode.kind === 'outbound_ringing',
    showHumanControls: mode.kind === 'human_active',
    showAIMonitor: mode.kind === 'ai_monitor',
    showTakeBanner: mode.kind === 'queued_pretake',
    showRinging: mode.kind === 'outbound_ringing',
    legElsewhere,
  };
}

/**
 * Pure helper: extracted so the precedence logic is testable in isolation
 * without needing to mount a CallFabricProvider.
 */
export function deriveMode(
  sdk: {
    callState: 'idle' | 'ringing' | 'active' | 'ending';
    hasActiveCall: boolean;
    hasPendingAssignment: boolean;
    /** The agent's call is with another contact than this page's. */
    legElsewhere?: boolean;
  },
  contactCall: Call | undefined,
): ContactPanelMode {
  // The agent's session is about another contact's call: this page shows its
  // own contact's call (Rule 3 on). Otherwise Rules 1 and 2 would put the
  // agent's live controls on every contact's page, bound to that contact's
  // call row: End there would end the agent's line (their caller back to the
  // queue as a dropped call) and, for a supervisor, hang up this contact's
  // caller.
  if (!sdk.legElsewhere) {
    // Rule 1: SDK wins. If the agent has a live leg, the panel is human-mode.
    // It short-circuits before any DB-row status is read, so a stale
    // 'ai_active' row can't keep AI controls up after a handoff.
    if (sdk.callState === 'active' || sdk.hasActiveCall) {
      return { kind: 'human_active', call: contactCall };
    }

    // Rule 2: SDK is mid-transition. Show ringing/calling UI.
    if (sdk.callState === 'ringing' || sdk.callState === 'ending' || sdk.hasPendingAssignment) {
      return { kind: 'outbound_ringing', call: contactCall };
    }
  }

  // Rule 3: No agent session. The inbound Call row (if any) decides.
  if (!contactCall) return { kind: 'idle' };

  // queue_status is the effective status the backend computes, and it is the
  // only place 'urgent' appears (Call.status cannot hold it), so matching
  // this set against status alone would miss a call that timed out in queue.
  // 'queued' is an older backend alias, kept for rows that still carry it.
  const PRE_TAKE = new Set(['waiting', 'assigned', 'queued', 'urgent']);
  const preTakeStatus = contactCall.queue_status ?? contactCall.status;
  if (PRE_TAKE.has(preTakeStatus || '')) {
    return { kind: 'queued_pretake', call: contactCall };
  }

  // Rule 4: Contact has an AI call in flight and the viewing agent is not on
  // it. This is the only place where the inbound row's AI markers drive
  // panel mode, and it's a supervisor/observer surface, not the call-owner
  // surface. Once the agent accepts and the SDK fires call.joined, Rule 1
  // takes over and this branch becomes unreachable.
  //
  // "In flight" has to be checked explicitly here, unlike every other rule.
  // The others key off live SDK state or off a status a finished call cannot
  // hold, but `handler_type` is a permanent property of the call (it stays
  // 'ai' forever), so without this guard an ended AI call would keep
  // resolving to ai_monitor and leave listen/whisper controls on screen for a
  // caller who had already hung up.
  //
  // endedAt is checked alongside the status because teardown stamps the
  // timestamp before the status settles on some paths, so a row can be over
  // while still reading 'ai_active'.
  const TERMINAL = new Set(['ended', 'completed', 'failed']);
  const isOver = TERMINAL.has(contactCall.status || '') || !!contactCall.endedAt;
  if (!isOver && (contactCall.status === 'ai_active' || contactCall.handler_type === 'ai')) {
    return { kind: 'ai_monitor', call: contactCall };
  }

  return { kind: 'idle' };
}

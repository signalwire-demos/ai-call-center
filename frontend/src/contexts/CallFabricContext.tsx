import { createContext, useContext, useState, useEffect, useCallback, useMemo, useRef, ReactNode } from 'react';
import toast from 'react-hot-toast';
import { useAuthStore } from '../stores/authStore';
import { useVerifyStore } from '@private';
import { useSocketContext } from './SocketContext';
import api, { conferencesApi, callsApi, callControlApi, queueApi } from '../services/api';
import { declineCanBeRetried } from '../lib/declineOutcome';
import type { Conference, ConferenceParticipant } from '../types/callcenter';
import { logger } from '../lib/logger';
import { AUDIO_DEVICES_CHANGED, applyMicToCall, applySpeakerToCall, micConstraint } from '../lib/audioDevices';
import { joinOfferAssignment } from '../lib/joinOffer';
import { withJoined, withLeft, withOnCall } from '../lib/conferenceRoster';
import { holdFailure } from '../lib/holdFailure';
import { callStatusMove, outboundCallPlan } from '../lib/callStatusMove';
import { peerConnectionOf, setOutgoingAudioEnabled } from '../lib/callAudio';
import { acceptGuard } from '../lib/acceptGuard';
import { ConnectTimeout, connectDeadline } from '../lib/connectDeadline';

// AI-collected context from the AI agent conversation
export interface AICollectedContext {
  customer_name?: string;
  reason?: string;  // General reason for call
  issue?: string;   // Support issue description
  urgency?: string;
  priority?: number;
  department?: string;
  interest?: string;  // Sales interest
  company?: string;
  budget?: string;
  error_message?: string;
  ai_summary?: string;
  source_agent?: string;
  preferred_handling?: 'ai' | 'human';
  queue?: string;
  global_data?: Record<string, any>;  // Raw global_data from AI
}

// Customer connected to agent's conference
export interface ConnectedCustomer {
  callId: string;
  callDbId?: number;
  callerNumber: string;
  queueId: string;
  conferenceName: string;
  customerInfo: {
    phone: string;
    name?: string;
    contact_id?: number;  // snake_case to match backend socket data
  };
  aiContext: AICollectedContext;
  connectedAt: Date;
}

declare global {
  interface Window {
    SignalWire: any;
  }
}

// The WebRTC adapter, pinned like the SDK: `adapter-latest.js` changes under
// every agent's browser whenever it is republished.
const WEBRTC_ADAPTER_URL = 'https://cdn.jsdelivr.net/npm/webrtc-adapter@9.0.3/out/adapter.js';
// Both scripts come from public CDNs into a page that holds the agent's
// session, so the browser checks each against a hash of the build we
// tested and refuses anything else. Changing a version means changing its
// hash: curl -sL <url> | openssl dgst -sha384 -binary | openssl base64 -A
const WEBRTC_ADAPTER_INTEGRITY =
  'sha384-lZCpGdrSWxasnEAV/4nx46uoe6yZoRUs3IHB3y3v2mnj+KeEHLkZRAjdpHFB7icp';

// Exact browser-SDK build the app is verified against. See loadSignalWireSDK
// for why this is a prerelease and why it is pinned rather than `@dev`.
const SIGNALWIRE_SDK_VERSION = '1.0.0-dev.202511241454.b83ae88.0';
const SIGNALWIRE_SDK_URL =
  `https://unpkg.com/@signalwire/client@${SIGNALWIRE_SDK_VERSION}/dist/index.umd.js`;
const SIGNALWIRE_SDK_INTEGRITY =
  'sha384-tDAmWpb6eMkAB1NXcPygTz6DV//txsBjkVF5I2axthxJKfESBPgmSwPtnAJgSMa4';

interface CallFabricClient {
  dial: (options: any) => Promise<any>;
  online: (options: any) => Promise<void>;
  offline: () => Promise<void>;
  registerDevice?: (options: any) => Promise<any>;
}

interface ActiveCall {
  id: string;
  callerId: string;
  direction: 'inbound' | 'outbound';
  status: string;
  startTime: Date;
  aiContext?: any;
  queueContext?: any;
  answer: () => Promise<void>;
  hangup: () => Promise<void>;
  hold: () => Promise<void>;
  unhold: () => Promise<void>;
  mute: () => Promise<void>;
  unmute: () => Promise<void>;
  sendDigits: (digits: string) => Promise<void>;
  // The SDK call behind this wrapper, once there is one.
  leg?: any;
}

type AgentStatusType = 'available' | 'busy' | 'after-call' | 'break' | 'offline';

interface CallFabricContextType {
  // Client state
  client: CallFabricClient | null;
  activeCall: ActiveCall | null;
  isOnline: boolean;
  isInitializing: boolean;
  isClientReady: boolean; // True when client is initialized and usable
  error: string | null;
  // Set when client.online() fails with code -32603 ("WebRTC endpoint
  // registration failed"). Distinct from generic `error` because it has a
  // specific recovery path (clear cached SDK state + reload). Header
  // surfaces this with a dedicated "Reset" button. See `resetCallFabricState`.
  registrationError: string | null;
  callState: 'idle' | 'ringing' | 'active' | 'ending';
  isMuted: boolean;
  /** The agent put their call on hold: their leg is silent both ways and
   *  the caller hears hold music (backend call_hold.py). */
  isOnHold: boolean;
  /** When the agent's own current call leg started (dial or answer), in
   *  epoch ms; null before the first. Transcripts use it to tell this
   *  agent's lines from an earlier agent's. */
  ownLegStartedAt: number | null;
  micPermission: 'granted' | 'denied' | 'prompt' | 'unknown';

  // Agent status (unified with Call Fabric)
  agentStatus: AgentStatusType;
  isChangingStatus: boolean;
  conferenceJoinError: string | null;  // Error message if conference join failed

  // Conference state (for conference-based routing)
  agentConference: Conference | null;
  conferenceParticipants: ConferenceParticipant[];
  isInConference: boolean;

  // Connected customer (when customer joins agent's conference)
  connectedCustomer: ConnectedCustomer | null;
  onCustomerConnected?: (customer: ConnectedCustomer) => void;
  setOnCustomerConnected: (callback: ((customer: ConnectedCustomer) => void) | undefined) => void;
  clearConnectedCustomer: () => void;

  // ACW countdown: seconds left in the after-call window when the agent
  // was auto-dropped into 'after-call' by a call ending; null otherwise.
  // Expires back to 'available' automatically. Manual After-Call is
  // deliberate and never auto-expires.
  acwSecondsLeft: number | null;

  // Actions
  /** Resolves to the status the server applied, or null when it didn't change. */
  setAgentStatus: (status: AgentStatusType, forLeg?: boolean) => Promise<AgentStatusType | null>;
  initializeClient: () => Promise<void>;
  makeCall: (phoneNumber: string, context?: any) => Promise<any>;
  /** Whether the line hung up (true with no line to hang up). */
  hangup: () => Promise<boolean>;
  answerCall: () => Promise<void>;
  requestMicPermission: (silent?: boolean) => Promise<boolean>;
  mute: () => Promise<void>;
  unmute: () => Promise<void>;
  /** Hold the agent's call (`callId`, the call record): silence their leg,
   *  then start the caller's hold music. Throws, with nothing on hold, when
   *  either step fails. */
  hold: (callId: number | string) => Promise<void>;
  /** Stop the music, then give the agent their audio back. Throws, still on
   *  hold, when the music could not be stopped. */
  unhold: (callId: number | string) => Promise<void>;
  sendDigits: (digits: string) => Promise<void>;

  // Conference actions (per-interaction model)
  joinInteractionConference: (dialAddress: string, conferenceName: string) => Promise<void>;
  leaveConference: () => Promise<void>;

  // Recovery: clear cached Call Fabric state in the browser and reload.
  // Targets the "WebRTC endpoint registration failed" SDK error, which
  // surfaces when a previous session left a stale subscriber binding in the
  // SDK's localStorage (`sw:*` keys) or when push registration conflicts
  // with the new online() call.
  resetCallFabricState: () => Promise<void>;

  // Takeover calls (connect to existing call via SWML)
  makeCallToSwml: (swmlUrl: string, context?: any) => Promise<any>;

  // Observer dial (supervisor whisper/barge on a call you're not on).
  // Deliberately separate from the participant state machine: an observer
  // join must not flip isInConference/activeCall or the participant UI.
  observerCallState: 'idle' | 'connecting' | 'active';
  startObserverCall: (dialAddress: string) => Promise<void>;
  stopObserverCall: () => Promise<void>;

  // Pending call assignment (when customer routed but agent hasn't joined yet)
  pendingCallAssignment: CallAssignment | null;
  acceptCallAssignment: () => Promise<void>;
  acceptCallAssignmentWithData: (assignment: Partial<CallAssignment>) => Promise<void>;
  rejectCallAssignment: () => void;
}

// Call assignment from queue routing
// With server-initiated calls, the backend calls the agent directly.
// This event provides context about the incoming call.
export interface CallAssignment {
  callId: string;
  callDbId: number;
  callerNumber: string;
  queueId: string;
  context: any;
  agentId: number;
  agentName: string;
  conferenceName: string;
  agentCallSid?: string;  // The server-initiated call to the agent
  customerInfo: {
    phone: string;
    name?: string;
    contactId?: number;
    // The backend's spelling (call_assignment's customer_info, and the
    // assignments the desktop builds from a call row).
    contact_id?: number | null;
  };
  // Multi-agent conference fields
  assignmentType?: 'normal' | 'backup' | 'escalation' | 'transfer';
  requestingAgent?: { id: number; name: string; email?: string };
  /** A transfer's note from the agent handing the call over. */
  transferNote?: string;
  whisperMode?: boolean;
  targetAgentCallSid?: string;  // For coach/whisper mode: the agent's call SID to coach
  legId?: number;
  /** A join already minted (a takeover: POST /calls/<sid>/takeover), used
   * instead of prepare-join. */
  preparedJoin?: { dialAddress: string; token: string };
  /** Where this call's wrap-up ends instead of Available: a takeover by
   * someone who was on Break or Offline. */
  statusAfterCall?: 'break' | 'offline';
}

const CallFabricContext = createContext<CallFabricContextType | null>(null);

export function useCallFabricContext() {
  const context = useContext(CallFabricContext);
  if (!context) {
    throw new Error('useCallFabricContext must be used within a CallFabricProvider');
  }
  return context;
}

type AudioTrackStates = Array<[MediaStreamTrack, boolean]>;

/** Hold, on the agent's side: switch off the call's audio both ways (their
 *  mic to the caller, the caller to their speaker). Returns each track's
 *  state before, to put back on resume; null, with nothing changed, when
 *  there is no outgoing audio to switch off (the caller could still hear
 *  them). */
function silenceCallAudio(activeCall: any): AudioTrackStates | null {
  const peer = peerConnectionOf(activeCall);
  if (!peer || typeof peer.getSenders !== 'function') return null;
  const before: AudioTrackStates = [];
  for (const sender of peer.getSenders()) {
    if (sender.track?.kind === 'audio') before.push([sender.track, sender.track.enabled]);
  }
  if (!before.length) return null;
  for (const receiver of (typeof peer.getReceivers === 'function' ? peer.getReceivers() : [])) {
    if (receiver.track?.kind === 'audio') before.push([receiver.track, receiver.track.enabled]);
  }
  for (const [track] of before) track.enabled = false;
  return before;
}

function restoreCallAudio(states: AudioTrackStates) {
  for (const [track, enabled] of states) track.enabled = enabled;
}

/**
 * Mute / unmute the local audio track for a SignalWire Call Fabric call.
 *
 * Why this exists: ``call.audioMute()`` throws
 * ``CapabilityError: Missing audio mute capability`` on calls that landed
 * via ``client.dial()`` into a conference SWML resource: the per-call
 * capability set the SDK enforces internally doesn't include audio_mute for
 * that path on @signalwire/client@dev. The conference verb's permissions
 * don't grant it either, and we have no client-side knob to flip.
 *
 * Strategy: try every SDK shape we know about (audioMute/audioUnmute,
 * setAudioMuted, mute/unmute), and if all of those refuse, walk the
 * RTCPeerConnection ourselves and zero the outgoing audio track's
 * ``enabled`` flag. That's a standard WebRTC mute: the browser stops
 * sending audio frames upstream, so SignalWire's conference mixer hears
 * silence regardless of what the SDK's capability matrix thinks.
 *
 * The peer object hangs off the SDK call under a handful of names
 * depending on SDK version, so we probe a few candidates.
 */
async function setLocalAudioMuted(
  activeCall: any,
  muted: boolean,
  setIsMuted: (v: boolean) => void,
): Promise<boolean> {
  if (!activeCall) {
    logger.warn('[Mute] No active call');
    return false;
  }

  // Try every documented SDK method, in order from most-specific to most-
  // generic. Wrap each in try/catch: a CapabilityError on one method
  // doesn't mean another won't work.
  const sdkAttempts: Array<[string, (() => Promise<void>) | undefined]> = muted
    ? [
        ['setAudioMuted(true)',  activeCall.setAudioMuted ? () => activeCall.setAudioMuted(true)  : undefined],
        ['audioMute()',          activeCall.audioMute    ? () => activeCall.audioMute()           : undefined],
        ['mute()',               activeCall.mute         ? () => activeCall.mute()                : undefined],
      ]
    : [
        ['setAudioMuted(false)', activeCall.setAudioMuted ? () => activeCall.setAudioMuted(false) : undefined],
        ['audioUnmute()',        activeCall.audioUnmute  ? () => activeCall.audioUnmute()         : undefined],
        ['unmute()',             activeCall.unmute       ? () => activeCall.unmute()              : undefined],
      ];

  for (const [name, fn] of sdkAttempts) {
    if (!fn) continue;
    try {
      await fn();
      logger.debug(`[Mute] SDK ${name} succeeded`);
      setIsMuted(muted);
      return true;
    } catch (err: any) {
      // CapabilityError or any other rejection: keep trying.
      logger.warn(`[Mute] SDK ${name} threw, trying next: ${err?.message || err}`);
    }
  }

  // Direct-track fallback.
  const toggled = setOutgoingAudioEnabled(activeCall, !muted); // enabled=false mutes
  if (toggled === null) {
    logger.error('[Mute] No SDK method worked and no RTCPeerConnection found: cannot mute');
    return false;
  }
  if (toggled === 0) {
    logger.error('[Mute] RTCPeerConnection had no audio senders to toggle');
    return false;
  }
  logger.debug(`[Mute] Fallback: toggled track.enabled on ${toggled} audio sender(s) → muted=${muted}`);
  setIsMuted(muted);
  return true;
}

interface CallFabricProviderProps {
  children: ReactNode;
}

export function CallFabricProvider({ children }: CallFabricProviderProps) {
  const [client, setClient] = useState<CallFabricClient | null>(null);
  const [activeCall, setActiveCall] = useState<ActiveCall | null>(null);
  const [isOnline, setIsOnline] = useState(false);
  const [isInitializing, setIsInitializing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [registrationError, setRegistrationError] = useState<string | null>(null);
  const [callState, setCallState] = useState<'idle' | 'ringing' | 'active' | 'ending'>('idle');
  const [isMuted, setIsMuted] = useState(false);
  // Mute on the agent's own leg. `wantMutedRef` is what they last asked for
  // (it counts the moment they ask); `mutedRef` is what was last applied.
  // Every mute, unmute and own-leg mic switch runs through one queue, so
  // they never overlap and a late result can't undo a newer request.
  const wantMutedRef = useRef(false);
  const mutedRef = useRef(false);
  const setMuted = useCallback((muted: boolean) => {
    mutedRef.current = muted;
    setIsMuted(muted);
  }, []);
  // Hold silences the agent's leg both ways and keeps each track's earlier
  // state to put back. Mute and mic switches wait while it lasts.
  const [isOnHold, setIsOnHold] = useState(false);
  const heldRef = useRef(false);
  const heldAudioRef = useRef<AudioTrackStates>([]);
  const setHeld = useCallback((held: boolean) => {
    heldRef.current = held;
    if (!held) heldAudioRef.current = [];
    setIsOnHold(held);
  }, []);
  const muteQueueRef = useRef<Promise<unknown>>(Promise.resolve());
  const enqueueMuteOp = useCallback((op: () => Promise<void>): Promise<void> => {
    const run = muteQueueRef.current.then(op);
    muteQueueRef.current = run.catch((err) => logger.warn('[Mute] queued step failed:', err));
    return run;
  }, []);
  const [micPermission, setMicPermission] = useState<'granted' | 'denied' | 'prompt' | 'unknown'>('unknown');

  // Agent status state: check sessionStorage for persisted status
  // sessionStorage persists across page refreshes but clears when tab/browser closes
  // This means: new session = offline, page refresh = restore previous status
  const getInitialStatus = (): AgentStatusType => {
    const persisted = sessionStorage.getItem('agent_status');
    if (persisted === 'available') {
      logger.debug('[CallFabric] Found persisted status in sessionStorage: available');
      return 'available'; // Will trigger auto-rejoin once client is ready
    }
    return 'offline';
  };
  const [agentStatus, setAgentStatusState] = useState<AgentStatusType>(getInitialStatus);
  const [isChangingStatus, setIsChangingStatus] = useState(false);
  // Whether the server has told this page the account's status yet (the
  // remembered one shows until it has).
  const [serverStatusKnown, setServerStatusKnown] = useState(false);
  // Bumped by every status change the page asks for or hears of: a status
  // read that started before one is stale by the time it answers.
  const statusChangesRef = useRef(0);
  // A status broadcast arrived while the page was changing its status.
  const statusBroadcastMissedRef = useRef(false);
  const [conferenceJoinError, setConferenceJoinError] = useState<string | null>(null);

  // Conference state (for conference-based routing, always enabled)
  const [agentConference, setAgentConference] = useState<Conference | null>(null);
  const [conferenceParticipants, setConferenceParticipants] = useState<ConferenceParticipant[]>([]);
  const [isInConference, setIsInConference] = useState(false);
  const conferenceCallRef = useRef<any>(null);
  // Each conference lists its own people. Most ways a call ends or moves on
  // don't go through leaving the conference, so the list can't wait for a
  // leave to clear it. participantsOfRef names the conference the list is
  // for; an event for another one starts a fresh list (listFor), and so does
  // a change of conference.
  const participantsOfRef = useRef<string | null>(null);
  const listFor = (conferenceName: string) => {
    const fresh = participantsOfRef.current !== conferenceName;
    participantsOfRef.current = conferenceName;
    return (prev: ConferenceParticipant[]) => (fresh ? [] : prev);
  };
  useEffect(() => {
    const name = agentConference?.conferenceName ?? null;
    if (participantsOfRef.current !== name) {
      participantsOfRef.current = name;
      setConferenceParticipants([]);
    }
  }, [agentConference?.conferenceName]);

  // Connected customer state (when customer joins agent's conference)
  const [connectedCustomer, setConnectedCustomer] = useState<ConnectedCustomer | null>(null);
  // For socket handlers registered once (see handleCustomerRouted).
  const connectedCustomerRef = useRef<ConnectedCustomer | null>(null);
  connectedCustomerRef.current = connectedCustomer;
  const onCustomerConnectedRef = useRef<((customer: ConnectedCustomer) => void) | undefined>(undefined);

  // Pending call assignment (customer waiting for agent to join interaction conference)
  const [pendingCallAssignment, setPendingCallAssignment] = useState<CallAssignment | null>(null);
  const pendingCallAssignmentRef = useRef<CallAssignment | null>(null);

  // Ref for client to avoid stale closures in makeCall
  const clientRef = useRef<CallFabricClient | null>(null);

  // Ref for activeCall to avoid stale closures in answerCall
  const activeCallRef = useRef<ActiveCall | null>(null);

  // Ref to track the outbound dialed call's DB ID (for cleanup when SDK fires destroy)
  const outboundDialCallIdRef = useRef<number | null>(null);
  // One accept at a time, and none while this tab is on a call (lib/acceptGuard).
  const acceptingRef = useRef(false);
  const withAcceptGuard = useMemo(
    () => acceptGuard(acceptingRef, () => isInConferenceRef.current || !!activeCallRef.current), []);
  // An outbound call is ringing out and hasn't connected (callStatusMove).
  const outboundAttemptRef = useRef(false);
  // Where the wrap-up of the agent's own outbound call ends (outboundCallPlan),
  // or of a call they took over from the AI while on Break or Offline.
  const statusAfterCallRef = useRef<'available' | 'offline' | 'break' | null>(null);

  // Ref for leaveConference to avoid circular dependency in setAgentStatus
  const leaveAgentConferenceRef = useRef<() => Promise<void>>(() => Promise.resolve());

  // Refs for state values that need to be accessed in makeCall without stale closures
  const isInConferenceRef = useRef<boolean>(false);
  const setAgentStatusRef = useRef<(status: AgentStatusType, forLeg?: boolean) => Promise<AgentStatusType | null>>(() => Promise.resolve(null));
  const agentStatusRef = useRef<AgentStatusType>(getInitialStatus()); // Match initial state
  const agentConferenceRef = useRef<Conference | null>(null);

  // Client readiness: true once client is initialized
  const [isClientReady, setIsClientReady] = useState(false);
  const hasAttemptedAutoRejoinRef = useRef<boolean>(false);  // Auto-rejoin runs once per session

  // A leg's end (its 'ended' state or its destroy) clears the page's call and
  // conference only while they're still that leg's, so a late event from an
  // earlier call can't clear the call that replaced it or hang up whatever
  // call the agent is on by then.
  // `call` is what activeCall holds for the leg: the leg itself, or the
  // wrapper an outbound call puts around it (null: never the active call).
  const releaseLeg = useCallback((leg: any, call: any = leg) => {
    if (call && activeCallRef.current === call) {
      setCallState('idle');
      setActiveCall(null);
      activeCallRef.current = null;
    }
    if (leg && conferenceCallRef.current === leg) {
      conferenceCallRef.current = null;
      isInConferenceRef.current = false;
      setIsInConference(false);
      agentConferenceRef.current = null;
      setAgentConference(null);
      setConnectedCustomer(null);
    }
  }, []);

  const { user } = useAuthStore();
  const { socket, connectionStatus } = useSocketContext();
  const rootElementRef = useRef<HTMLDivElement | null>(null);

  // The SDK calls open in this browser (the agent's own leg, an observer
  // leg). They play through the agent's chosen speaker and follow a device
  // change mid-call (lib/audioDevices, Devices dialog). `own` marks the
  // agent's leg, which carries the mute state.
  const deviceCallsRef = useRef<Map<any, { own: boolean; untrack?: () => void }>>(new Map());
  const [ownLegStartedAt, setOwnLegStartedAt] = useState<number | null>(null);
  const ownLegStartRef = useRef<number | null>(null);
  // A mic chosen while the agent was muted, for when they unmute.
  const micChangePendingRef = useRef(false);
  const trackDevices = useCallback((call: any, { own = true } = {}) => {
    if (!call || deviceCallsRef.current.has(call)) return;
    const legStartedAt = Date.now();
    // The leg is gone: its destroy, or a dial given up on (untrackDevices).
    const untrack = () => {
      deviceCallsRef.current.delete(call);
      if (own) {
        micChangePendingRef.current = false;
        // Only this leg's start: a newer leg may already have replaced it.
        // The call ended on hold: the next one starts live.
        if (ownLegStartRef.current === legStartedAt) {
          ownLegStartRef.current = null;
          setHeld(false);
        }
        setOwnLegStartedAt((current) => (current === legStartedAt ? null : current));
      }
    };
    deviceCallsRef.current.set(call, { own, untrack });
    if (own) {
      // A new leg starts with a live mic: mute state from an earlier call
      // (ended while muted) must not carry over.
      wantMutedRef.current = false;
      micChangePendingRef.current = false;
      setMuted(false);
      setHeld(false);
      ownLegStartRef.current = legStartedAt;
      setOwnLegStartedAt(legStartedAt);
    }
    const applySpeaker = () => void applySpeakerToCall(call);
    try {
      call.on?.('destroy', untrack);
      // The SDK honours a speaker change only once the remote audio has
      // arrived (its watcher starts with the track): a dialed call has none
      // yet, so apply it again when media connects.
      call.on?.('media.connected', applySpeaker);
    } catch (err) {
      logger.warn('[Devices] could not watch the call for media:', err);
    }
    applySpeaker();
  }, [setMuted, setHeld]);
  // A leg given up on before it connected (lib/connectDeadline) may never
  // fire destroy. Left tracked, it would count as one of the agent's own
  // legs and Hold on the next call would be refused for it.
  const untrackDevices = useCallback((call: any) => {
    deviceCallsRef.current.get(call)?.untrack?.();
  }, []);
  // Hang a leg up without waiting on it: on a dead softphone socket the
  // hangup hangs as the dial did.
  const hangUpQuietly = useCallback((leg: any) => {
    try {
      void Promise.resolve(leg?.hangup?.()).catch(() => {});
    } catch {
      // Nothing to hang up.
    }
  }, []);
  // Own legs: call it from the mute queue only.
  const switchMic = useCallback(async (call: any, own: boolean) => {
    if (own && (wantMutedRef.current || heldRef.current)) {
      // Muted or on hold by the time this ran (it waited in the queue): the
      // new track would go out live. It takes over when they're back.
      micChangePendingRef.current = true;
      return;
    }
    await applyMicToCall(call);
    // The agent asked to mute while the switch ran (their mute waits in the
    // queue behind it): the SDK attached the new track live. Silence it on
    // the spot, then mute it properly. (Hold waits in the same queue, so it
    // starts after the switch and silences the new track itself.)
    if (own && wantMutedRef.current) {
      setOutgoingAudioEnabled(call, false);
      await setLocalAudioMuted(call, true, setMuted);
    }
  }, [setMuted]);
  useEffect(() => {
    const onDevicesChanged = (event: Event) => {
      const kind = (event as CustomEvent<{ kind?: string }>).detail?.kind;
      deviceCallsRef.current.forEach(({ own }, call) => {
        if (kind !== 'mic') {
          void applySpeakerToCall(call, { toDefault: true });
        } else if (own && (wantMutedRef.current || heldRef.current)) {
          // The SDK attaches the new mic's track live, before anything here
          // could disable it: a muted or held agent would be heard. It takes
          // over when they unmute or resume.
          micChangePendingRef.current = true;
        } else if (own) {
          void enqueueMuteOp(() => switchMic(call, true));
        } else {
          void switchMic(call, false);
        }
      });
    };
    window.addEventListener(AUDIO_DEVICES_CHANGED, onDevicesChanged);
    return () => window.removeEventListener(AUDIO_DEVICES_CHANGED, onDevicesChanged);
  }, [switchMic, enqueueMuteOp]);

  // Hold. SignalWire has no hold command for a call leg, so the agent's side
  // is silenced here and the caller gets music on theirs (backend
  // call_hold.py). Both steps run in the mute queue, so no mute or mic switch
  // lands between them.
  const ownLegs = useCallback(() => {
    const legs: any[] = [];
    deviceCallsRef.current.forEach(({ own }, call) => { if (own) legs.push(call); });
    return legs;
  }, []);
  const hold = useCallback(async (callId: number | string) => {
    let silenced = false;
    // Silence first: once the caller is told they're on hold they must not
    // hear the agent, whatever happens to the music.
    await enqueueMuteOp(async () => {
      if (heldRef.current) return;
      const legs = ownLegs();
      if (!legs.length) throw new Error('There is no call of yours to hold.');
      const states: AudioTrackStates = [];
      for (const call of legs) {
        const before = silenceCallAudio(call);
        if (!before) {
          restoreCallAudio(states);
          throw new Error("Couldn't switch off your microphone, so the call wasn't put on hold.");
        }
        states.push(...before);
      }
      heldAudioRef.current = states;
      setHeld(true);
      silenced = true;
    });
    if (!silenced) return;
    try {
      await callControlApi.hold(callId);
    } catch (err: any) {
      // The music may be playing anyway: then stay on hold until Resume works.
      const outcome = holdFailure(err);
      if (outcome === 'unconfirmed') {
        throw new Error("Couldn't confirm the hold. The caller can't hear you; press Resume to talk again.");
      }
      if (outcome === 'release') {
        await enqueueMuteOp(async () => {
          restoreCallAudio(heldAudioRef.current);
          setHeld(false);
        });
      }
      throw err;
    }
  }, [enqueueMuteOp, ownLegs, setHeld]);
  const unhold = useCallback(async (callId: number | string) => {
    // The music stops first: when it can't be, the agent stays on hold
    // rather than talking over it.
    await callControlApi.unhold(callId);
    await enqueueMuteOp(async () => {
      if (!heldRef.current) return;
      restoreCallAudio(heldAudioRef.current);
      setHeld(false);
      // A mic chosen while on hold takes over now, unless they're muted.
      if (micChangePendingRef.current && !wantMutedRef.current) {
        micChangePendingRef.current = false;
        for (const call of ownLegs()) await switchMic(call, true);
      }
    });
  }, [enqueueMuteOp, ownLegs, setHeld, switchMic]);
  const takeoverCallSidRef = useRef<string | null>(null);

  // Observer dial (supervisor whisper/barge): kept off the participant
  // state machine so observing never reads as "on a call" to the rest of
  // the UI. One observer call at a time.
  const observerCallRef = useRef<any>(null);
  const [observerCallState, setObserverCallState] = useState<'idle' | 'connecting' | 'active'>('idle');

  // ACW (after-call work) countdown. Only runs when the busy-to-after-call
  // auto-transition set acwAutoEnteredRef: a manually chosen After-Call
  // never expires. setAgentStatusRef (above) breaks the countdown effect's
  // dependency on the setAgentStatus callback identity (which changes with
  // client state and would otherwise reset the countdown mid-window).
  const ACW_SECONDS = 60;
  const [acwSecondsLeft, setAcwSecondsLeft] = useState<number | null>(null);
  const acwAutoEnteredRef = useRef(false);
  // Starts the countdown when the status was already after-call.
  const [acwKick, setAcwKick] = useState(0);
  const initializingRef = useRef(false);

  // Get subscriber token from backend
  const getSubscriberToken = async () => {
    try {
      const response = await fetch('/api/fabric/token', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${localStorage.getItem('access_token')}`
        },
        body: JSON.stringify({
          reference: user?.email || 'agent'
        })
      });

      if (!response.ok) {
        // The backend answers 502 with operator guidance when SignalWire
        // rejects the project credentials (the usual fresh-install mistake).
        // Keep that text; a generic message here would hide the one thing
        // the operator needs to read.
        let detail = '';
        try {
          const body = await response.json();
          detail = typeof body?.error === 'string' ? body.error : '';
        } catch {
          detail = '';
        }
        throw new Error(detail || `Failed to get subscriber token (HTTP ${response.status})`);
      }

      const data = await response.json();
      return data.token;
    } catch (error) {
      logger.error('Error getting subscriber token:', error);
      throw error;
    }
  };

  // A fresh subscriber token for the SDK, which asks two minutes before the
  // current one expires (its onRefreshToken). Through the API client, so an
  // expired session token is refreshed first rather than failing the ask.
  const refreshSubscriberToken = async (): Promise<string> => {
    const { data } = await api.post<{ token: string }>('/api/fabric/token', {
      reference: user?.email || 'agent',
    });
    return data.token;
  };

  // Load WebRTC adapter for cross-browser compatibility (like SDK example does)
  const loadWebRTCAdapter = () => {
    return new Promise<void>((resolve) => {
      // Check if adapter is already loaded
      if ((window as any).adapter) {
        logger.debug('WebRTC adapter already loaded');
        resolve();
        return;
      }
      const script = document.createElement('script');
      script.src = WEBRTC_ADAPTER_URL;
      script.integrity = WEBRTC_ADAPTER_INTEGRITY;
      script.crossOrigin = 'anonymous';
      script.async = true;
      script.onload = () => {
        logger.debug('WebRTC adapter loaded');
        resolve();
      };
      script.onerror = (err) => {
        logger.warn('Failed to load WebRTC adapter, continuing anyway:', err);
        resolve(); // Don't reject: the adapter helps but is not required
      };
      document.head.appendChild(script);
    });
  };

  // Load the SignalWire browser SDK.
  //
  // Pinned to one exact 1.0.0-dev.* build. The npm `latest` tag points at
  // 0.0.1 (a placeholder predating the Call Fabric subscriber surface), and
  // the conference verbs and the `verto.answer` accept fix only exist on the
  // @dev track, so a prerelease is the only option. Following the moving
  // `@dev` tag would let any bad publish break WebRTC for every deployment
  // at once, with nothing in the repo to diff. Bump the pin deliberately, in
  // a commit, after testing it on a live call.
  const loadSignalWireSDK = async () => {
    // Load WebRTC adapter first (like SDK example does)
    await loadWebRTCAdapter();

    return new Promise((resolve, reject) => {
      if (window.SignalWire) {
        logger.debug('SignalWire SDK already loaded');
        resolve(true);
        return;
      }
      const script = document.createElement('script');
      script.src = SIGNALWIRE_SDK_URL;
      script.integrity = SIGNALWIRE_SDK_INTEGRITY;
      script.crossOrigin = 'anonymous';
      script.async = true;
      script.onload = () => {
        logger.debug(`SignalWire SDK loaded (${SIGNALWIRE_SDK_VERSION})`);
        resolve(true);
      };
      script.onerror = reject;
      document.head.appendChild(script);
    });
  };

  // Why the phone failed to start, while it has not started since. The
  // session count keeps a start that outlived its sign-in from reporting
  // its failure to whoever signed in next.
  const initFailureRef = useRef<string | null>(null);
  const initSessionRef = useRef(0);

  // Initialize Call Fabric client
  const initializeClient = async () => {
    // The ref, not this render's `client`: see the session effect below.
    if (initializingRef.current || clientRef.current) return;
    initializingRef.current = true;
    initFailureRef.current = null;
    const startedInSession = initSessionRef.current;
    setIsInitializing(true);
    setError(null);

    try {
      logger.debug('[CallFabric] Initializing client...');

      if (!window.SignalWire) {
        await loadSignalWireSDK();
      }

      const { SignalWire: SWire } = window.SignalWire;
      const token = await getSubscriberToken();

      if (!rootElementRef.current) {
        // Create rootElement exactly like the SDK example: a simple empty div
        // The SDK example has: <div id="rootElement"></div> in the HTML
        rootElementRef.current = document.createElement('div');
        rootElementRef.current.id = 'rootElement';
        // Keep it simple like the SDK example: no special positioning
        // Just make it visible for debugging
        rootElementRef.current.style.cssText = 'width:320px;height:240px;background:#222;';
        document.body.appendChild(rootElementRef.current);
        logger.debug('[CallFabric] Created rootElement for media (matching SDK example)');
      }

      // Match reference implementation pattern for host parameter:
      // explicitly pass undefined when not set, rather than empty string
      const swHost = import.meta.env.VITE_SIGNALWIRE_HOST;
      const hostParam = swHost && swHost.trim().length ? swHost : undefined;
      logger.debug('[CallFabric] Using host:', hostParam || '(default from token)');

      // Gate verbose SDK logging behind an env var so dev can opt in without
      // shipping WebSocket frame traces to every production browser session.
      const swDebug = import.meta.env.VITE_SW_DEBUG === 'true';
      const swClient = await SWire({
        token: token,
        host: hostParam,
        // Without a refresh, the first token's expiry drops a long shift's
        // softphone session.
        onRefreshToken: refreshSubscriberToken,
        ...(swDebug ? { debug: { logWsTraffic: true }, logLevel: 'debug' as const } : {}),
      });

      setClient(swClient);
      setIsClientReady(true);
      logger.debug('[CallFabric] Client initialized and ready');

    } catch (error) {
      logger.error('[CallFabric] Failed to initialize:', error);
      const detail = error instanceof Error && error.message ? error.message : '';
      const message = detail
        ? `Phone system unavailable: ${detail}`
        : 'Failed to initialize phone system';
      // A start that outlived its sign-in says nothing to the next one,
      // and leaves that session's own start alone.
      if (initSessionRef.current !== startedInSession) return;
      setError(message);
      initFailureRef.current = message;
      // Nothing else renders this error, and on a fresh install it carries
      // the credential fix. One toast, keyed so retries do not stack.
      toast.error(message, { id: 'callfabric-init', duration: 15000 });
      initializingRef.current = false;
    } finally {
      if (initSessionRef.current === startedInSession) setIsInitializing(false);
    }
  };

  // Go online in Call Fabric
  const goOnline = useCallback(async () => {
    if (!client || isOnline) return;

    try {
      logger.debug('[CallFabric] Going online...');

      await client.online({
        incomingCallHandlers: {
          all: async (notification: any) => {
            logger.debug('[CallFabric] Incoming call notification:', notification);
            logger.debug('[CallFabric] Incoming invite object:', notification.invite);
            logger.debug('[CallFabric] Incoming invite details:', JSON.stringify(notification.invite?.details, null, 2));
            logger.debug('[CallFabric] Incoming callID:', notification.invite?.details?.callID);

            const aiContext = notification.invite.details?.userVariables?.ai_context;
            const queueContext = notification.invite.details?.userVariables?.queue_context;

            setCallState('ringing');

            const incomingCall: ActiveCall = {
              id: notification.invite.details?.callID || '',
              callerId: notification.invite.details?.from || 'Unknown',
              direction: 'inbound',
              status: 'ringing',
              startTime: new Date(),
              aiContext,
              queueContext,
              answer: async () => {
                // Match the SDK example exactly: use notification.invite from the closure
                logger.debug('[CallFabric] answer() called');
                logger.debug('[CallFabric] notification.invite:', notification.invite);
                logger.debug('[CallFabric] notification.invite.details:', notification.invite?.details);
                logger.debug('[CallFabric] callID:', notification.invite?.details?.callID);
                logger.debug('[CallFabric] from:', notification.invite?.details?.from);
                logger.debug('[CallFabric] rootElement:', rootElementRef.current);

                try {
                  // Call accept() with audio-only (no video) since this is a voice call center
                  logger.debug('[CallFabric] Calling notification.invite.accept() with audio-only...');
                  const call = await notification.invite.accept({
                    rootElement: rootElementRef.current,
                    audio: micConstraint(),
                    video: false,  // Voice-only call - don't request camera
                  });
                  trackDevices(call);
                  incomingCall.leg = call;

                  logger.debug('[CallFabric] accept() returned:', call);
                  logger.debug('[CallFabric] call.id:', call?.id);
                  logger.debug('[CallFabric] call.state:', call?.state);
                  logger.debug('[CallFabric] MISMATCH CHECK - invite callID:', notification.invite?.details?.callID, 'vs call.id:', call?.id);

                  // Event handlers for debugging
                  if (call) {
                    // Store globally for debugging
                    (window as any).__swCall = call;
                    (window as any).__swInvite = notification.invite;

                    call.on('destroy', () => {
                      logger.warn('[CallFabric] Inbound call destroyed');
                      releaseLeg(call, incomingCall);
                    });

                    // Add more event listeners to debug
                    call.on('call.state', (state: any) => {
                      logger.debug('[CallFabric] call.state event:', state);
                    });

                    call.on('room.joined', (params: any) => {
                      logger.debug('[CallFabric] room.joined event:', params);
                    });

                    call.on('media.connected', () => {
                      logger.debug('[CallFabric] media.connected event');
                    });

                    call.on('media.disconnected', () => {
                      logger.debug('[CallFabric] media.disconnected event');
                    });
                  }

                  setCallState('active');
                  return call;
                } catch (acceptError) {
                  logger.error('[CallFabric] accept() threw error:', acceptError);
                  logger.error('[CallFabric] Error details:', JSON.stringify(acceptError, null, 2));
                  throw acceptError;
                }
              },
              hangup: async () => {
                await notification.invite.reject();
                setCallState('idle');
              },
              hold: async () => {},
              unhold: async () => {},
              mute: async () => {},
              unmute: async () => {},
              sendDigits: async () => {}
            };

            setActiveCall(incomingCall);
            activeCallRef.current = incomingCall;  // Update ref for answerCall
            logger.debug('[CallFabric] ActiveCall set:', incomingCall.id);

            const autoAnswer = localStorage.getItem('auto_answer') === 'true';
            if (autoAnswer) {
              logger.debug('[CallFabric] Auto-answer enabled, answering in 1s...');
              setTimeout(() => incomingCall.answer(), 1000);
            }
          }
        }
      });

      setIsOnline(true);
      setRegistrationError(null);  // success path: any prior reg error is stale
      logger.debug('[CallFabric] Now online and ready to receive calls');

    } catch (err: any) {
      logger.error('[CallFabric] Failed to go online:', err);
      // SignalWire code -32603 (WebRTC endpoint registration failed) means
      // the SDK couldn't register the device: usually because a previous
      // session left a stale subscriber binding. Surface a dedicated error
      // state so the header can show a "Reset" button targeting this exact
      // class of failure. Other errors fall through to the generic banner.
      const code = err?.code ?? err?.original_error?.code;
      const msg = err?.message ?? err?.original_error?.message ?? '';
      if (code === -32603 || /registration failed/i.test(msg)) {
        setRegistrationError(
          'Call Fabric registration failed. Click Reset to clear cached SDK state and reload.'
        );
      } else {
        setError('Failed to go online');
      }
      throw err;
    }
  }, [client, isOnline, trackDevices, releaseLeg]);

  // Go offline in Call Fabric
  const goOffline = useCallback(async () => {
    if (!client || !isOnline) return;

    try {
      logger.debug('[CallFabric] Going offline...');
      await client.offline();
      setIsOnline(false);
      logger.debug('[CallFabric] Now offline');
    } catch (error) {
      logger.error('[CallFabric] Failed to go offline:', error);
      throw error;
    }
  }, [client, isOnline]);

  // Ask the server for a status; returns the one the agent has now, which
  // is what the page shows. Over HTTP, so an expired token is refreshed and
  // the request retried. (A socket message carries the stored token: once
  // that expires the server refuses it and the page never hears, so it
  // shows a status the account doesn't have.) Throws when the server can't
  // be asked.
  const requestServerStatus = useCallback(async (status: AgentStatusType, forLeg = false): Promise<AgentStatusType> => {
    statusChangesRef.current += 1;
    logger.debug('[CallFabric] Asking the server for status:', status);
    const { data } = await queueApi.setMyStatus(status, forLeg);
    if (data.reason === 'on_call') {
      toast("You're on a call, so you stay Busy until it ends.");
    }
    return data.status as AgentStatusType;
  }, []);

  // Show the account's status as the server has it.
  const syncStatusFromServer = useCallback(async () => {
    const asked = statusChangesRef.current;
    try {
      const { data } = await queueApi.getMyStatus();
      if (statusChangesRef.current !== asked) return;
      logger.debug('[CallFabric] Account status (server):', data.status);
      sessionStorage.setItem('agent_status', data.status);
      setAgentStatusState(data.status as AgentStatusType);
      setServerStatusKnown(true);
    } catch (error) {
      logger.warn('[CallFabric] Could not read status from the server:', error);
    }
  }, []);

  // Request microphone permission
  // `silent` is for the background prime on go-Available. That call is not
  // awaited, so writing the shared error from it lands at an arbitrary
  // moment: after the agent is already Available, or on top of a newer
  // goOnline failure it would then hide. micPermission still records the
  // denial, which is the state a mic indicator should read.
  const requestMicPermission = useCallback(async (silent = false): Promise<boolean> => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      stream.getTracks().forEach(track => track.stop());
      setMicPermission('granted');
      return true;
    } catch (err: any) {
      setMicPermission('denied');
      if (!silent) {
        setError(`Microphone error: ${err.message}`);
      }
      return false;
    }
  }, []);

  // Set agent status (controls both Call Fabric and Redis)
  const setAgentStatus = useCallback(async (newStatus: AgentStatusType, forLeg = false) => {
    // On a call, presence waits for the call to end. Break and Offline would
    // leave the conference, which hangs up on the caller (the agent's member
    // ends it on exit), and Available would tell routing a busy agent is
    // free. The lifecycle's own moves (busy, after-call) and the end of
    // wrap-up happen with no live leg, so this only stops a person's click.
    if ((newStatus === 'available' || newStatus === 'break' || newStatus === 'offline')
        && (isInConferenceRef.current || activeCallRef.current)) {
      toast("You're on a call. End it, or transfer or return it to the queue, before changing your status.");
      return null;
    }
    logger.debug('[CallFabric] setAgentStatus called:', newStatus);
    logger.debug('  - client:', !!client, 'isOnline:', isOnline);
    logger.debug('  - socket:', !!socket, 'connected:', connectionStatus);

    // If client isn't initialized yet, handle gracefully. Any other status
    // needs no softphone: below, it goes offline only if it's online.
    if (!client && newStatus === 'available') {
      // The phone failed to start, so waiting won't help: say why again.
      if (initFailureRef.current) {
        toast.error(initFailureRef.current, { id: 'callfabric-init', duration: 15000 });
        return null;
      }
      logger.debug('[CallFabric] Client not initialized, cannot go available yet');
      setError('The phone system is still starting. Please wait a moment.');
      // Said where they'll see it: otherwise the click on Available does
      // nothing visible.
      toast("Your phone isn't connected yet, so you can't go Available. Try again in a few seconds.");
      return null;
    }

    setIsChangingStatus(true);
    setError(null);

    try {
      // Handle Call Fabric online/offline based on status
      // Per-interaction conference model:
      // - Agent goes online/offline via Call Fabric (for receiving inbound calls)
      // - Agent does not join a conference when going available
      // - When a call is assigned, agent receives 'call_assignment' socket event
      // - Agent then dials into the interaction conference
      if (newStatus === 'available') {
        // Ask for the mic now rather than when a call is already ringing.
        // Not awaited: an ignored prompt must not hang the status change,
        // and the agent is usefully Available while they decide. Skipped
        // when already granted so toggling status does not re-prompt.
        if (micPermission !== 'granted') {
          void requestMicPermission(true);
        }
        if (!isOnline) {
          try {
            await goOnline();
          } catch (onlineError) {
            // The softphone couldn't register for direct inbound calls
            // (another of the agent's tabs may hold that registration).
            // Offers still reach this tab and its Answer dials out, so the
            // agent stays Available: reverting would take the whole account,
            // every tab, Offline.
            logger.warn('[CallFabric] Softphone registration failed; staying available:', onlineError);
          }
        }
        // No conference join: the agent becomes available to receive call assignments
        logger.debug('[CallFabric] Agent available - ready to receive call assignments');
      } else if (newStatus === 'offline' || newStatus === 'break') {
        if (isOnline) {
          await goOffline();
        }
        // Leave any active conference
        if (isInConference) {
          try {
            await leaveAgentConferenceRef.current();
          } catch (confError) {
            logger.error('[CallFabric] Failed to leave conference:', confError);
          }
        }
        // Clear any pending call assignment
        setPendingCallAssignment(null);
      }
      // 'busy' and 'after-call' keep Call Fabric online but remove from queue

      // The page shows the status the server answers with, never just the
      // one it asked for. Remembered for the tab (sessionStorage) until the
      // server answers after a refresh.
      const applied = await requestServerStatus(newStatus, forLeg);
      sessionStorage.setItem('agent_status', applied);
      setAgentStatusState(applied);
      setServerStatusKnown(true);
      setConferenceJoinError(null);
      logger.debug('[CallFabric] Status now:', applied);
      return applied;

    } catch (error: any) {
      logger.error('[CallFabric] Failed to change status:', error);
      // Don't leak raw SDK errors into the UI. The technical detail is in
      // the log above; show the agent something friendly + actionable.
      // "client.online is not a function" / "undefined" class errors mean
      // the SDK script didn't load (or a stale/incompatible build is
      // cached): tell them to refresh. Everything else gets a generic
      // retry message.
      const raw = error?.message || '';
      const friendlyMsg = /not a function|undefined|is not defined|cannot read/i.test(raw)
        ? 'Phone system is still loading. Please refresh the page and try again.'
        : 'Could not change your status. Please try again.';
      setError(friendlyMsg);
      setConferenceJoinError(friendlyMsg);

      // The request may or may not have landed: show what the server has.
      void syncStatusFromServer();
      return null;
    } finally {
      setIsChangingStatus(false);
    }
  }, [client, isOnline, isInConference, socket, connectionStatus, goOnline, goOffline, requestServerStatus, syncStatusFromServer, micPermission, requestMicPermission]);


  // Make outbound call
  // Already in a conference: the server dials out into it.
  // Otherwise the agent goes Busy, joins a new outbound conference, and the
  // server dials out into that.
  const makeCall = useCallback(async (phoneNumber: string, context?: any) => {
    // Hosted-demo outbound is verify-first: a workspace's telephony surface
    // is the visitor's own verified phone. Agent free-form WebRTC dial to an
    // arbitrary number isn't part of that model, so it is refused here,
    // before backend or WebRTC setup, with a message that says what does
    // work. Backend endpoints
    // (/api/conferences/<n>/dial-out, /api/calls/initiate,
    // /api/ai/outbound-call) enforce the real own-number-only rule; this
    // gate covers the browser-direct SDK dial that bypasses the backend.
    const isDemo = useAuthStore.getState().runtimeConfig?.demo_mode;
    if (isDemo) {
      const { default: toast } = await import('react-hot-toast');
      const authUser = useAuthStore.getState().user;
      const isVisitor = authUser != null && authUser.workspace_id != null;
      if (!isVisitor) {
        // Platform operator: no workspace / verified number of their own.
        toast.error("Outbound calling isn't available on the operator account.");
        const err: any = new Error('operator outbound unavailable');
        err.code = 'demo_blocked';
        throw err;
      }
      if (!useVerifyStore.getState().verified) {
        toast.error('Link your phone first. Then the demo can place calls to your number.');
        const err: any = new Error('verify required before outbound');
        err.code = 'demo_verify_required';
        throw err;
      }
      // Verified: the demo places calls to your verified number only. The
      // showcase outbound is "Have the AI call me" (AI dials your phone);
      // free-form dial to some other number is intentionally out of scope.
      toast.error('In the demo, outbound goes to your verified number. Use "Have the AI call me."');
      const err: any = new Error('demo dials the verified number only');
      err.code = 'demo_blocked';
      throw err;
    }

    const token = localStorage.getItem('access_token');

    // Dial out via the backend API (joins the call to the agent's conference).
    // The server places the call, so this only sets 'ringing'; later states
    // arrive as Socket.IO 'call_update' events, which update the
    // activeCallForContact prop in the UI components.
    const dialOutToConference = async (conferenceName: string, contactId?: number) => {
      logger.debug('[CallFabric] Dial-out via conference:', conferenceName);

      const response = await fetch(`/api/conferences/${conferenceName}/dial-out`, {
        method: 'POST',
        headers: {
          'Authorization': `Bearer ${token}`,
          'Content-Type': 'application/json'
        },
        body: JSON.stringify({
          phone_number: phoneNumber,
          contact_id: contactId,
          context: context
        })
      });

      if (!response.ok) {
        const errorData = await response.json();
        throw new Error(errorData.error || 'Failed to dial out');
      }

      const data = await response.json();
      logger.debug('[CallFabric] Dial-out initiated:', data);

      // Track the outbound call DB ID for cleanup (in case SDK destroy fires
      // before the backend's call_state_webhook delivers the 'ended' event)
      if (data.call_id) {
        outboundDialCallIdRef.current = data.call_id;
      }

      // The agent is already in the conference and hears the call when it
      // is answered. 'ringing' gives immediate feedback until call_update.
      outboundAttemptRef.current = true;
      setCallState('ringing');

      return data;
    };

    // The status the agent goes back to if setup fails after they were made
    // Busy for the call and before there was a call to end.
    let wentBusyFor: 'available' | 'offline' | 'break' | null = null;
    try {
      // Use refs for current state values (avoids stale closures)
      const currentIsInConference = isInConferenceRef.current;
      const currentAgentConference = agentConferenceRef.current;
      const currentAgentStatus = agentStatusRef.current;

      logger.debug('[CallFabric] makeCall called:', {
        phoneNumber,
        currentIsInConference,
        currentAgentStatus,
        currentAgentConference: currentAgentConference?.conferenceName
      });

      // Case 1: Agent already in a conference: dial out directly
      if (currentAgentConference && currentIsInConference) {
        logger.debug('[CallFabric] Case 1: Already in conference, using dial-out API');
        const result = await dialOutToConference(
          currentAgentConference.conferenceName,
          context?.contact_id
        );
        return result;
      }

      // Case 2: Not in a conference. Create an outbound conference on-the-fly,
      // join it, then dial out. Busy for the call, from any status
      // (outboundCallPlan); refused while a call is being offered to them.
      const plan = outboundCallPlan(currentAgentStatus, !!pendingCallAssignmentRef.current);
      if (plan.allowed) {
        logger.debug(`[CallFabric] Case 2: Agent ${currentAgentStatus}, creating outbound conference...`);
        setIsChangingStatus(true);

        try {
          statusAfterCallRef.current = plan.returnTo;
          if (currentAgentStatus !== 'busy') {
            logger.debug('[CallFabric] Busy for the outbound call...');
            // Set before asking: a request whose answer was lost may still
            // have made them Busy, and a failure must undo that too.
            wentBusyFor = plan.returnTo;
            // Only once the server has them Busy: still Available there, a
            // waiting caller could be offered to them mid-dial.
            if (await setAgentStatusRef.current('busy') !== 'busy') {
              throw new Error("Couldn't take you off the queue for this call. Please try again.");
            }
          }
          // Now, not when the effect mirrors it: the moves below read it.
          agentStatusRef.current = 'busy';

          // Create an outbound conference name
          const confName = `outbound-${user?.id}-${Date.now()}`;
          logger.debug('[CallFabric] Creating outbound conference:', confName);

          // Prepare the conference join (stores params in Redis, returns dial address)
          const prepareResponse = await conferencesApi.prepareJoin({
            agent_id: Number(user?.id),
            conference_name: confName
          });
          const dialAddress = prepareResponse.data.dial_address;
          logger.debug('[CallFabric] Got dial address:', dialAddress);

          // Dial the conference resource (agent joins conference)
          const currentClient = clientRef.current;
          if (!currentClient) {
            throw new Error('Phone system not initialized');
          }
          const call = await currentClient.dial({
            to: dialAddress,
            rootElement: rootElementRef.current,
            audio: micConstraint(),
            video: false,
            logLevel: 'debug',
            debug: { logWsTraffic: true },
            userVariables: {
              agent_id: user?.id,
              call_type: 'outbound_conference',
              conference_name: confName,
              token: prepareResponse.data.token
            }
          });
          trackDevices(call);

          // Set up call event handlers
          let outboundCallDbId: number | null = null; // Populated after dial-out, used in destroy handler
          let hasMarkedActive = false;
          const markActive = () => {
            if (hasMarkedActive) return;
            hasMarkedActive = true;
            logger.debug('[CallFabric] Outbound conference ACTIVE');
            setCallState('active');
            setIsInConference(true);
            isInConferenceRef.current = true;
          };

          const connectedStates = ['active', 'answered', 'answering', 'early', 'trying'];

          // This leg's end. The outbound call to mark ended is the one its
          // dial-out placed: that call's id, or the page's record of the
          // dial-out while this leg is still the conference's (the leg can end
          // before the dial-out answers with an id). Marking it ended lets the
          // socket event clean up activeCalls in the UI; the call state
          // webhook may be late or not arrive.
          const endOutboundLeg = () => {
            const callId = outboundCallDbId
              || (conferenceCallRef.current === call ? outboundDialCallIdRef.current : null);
            releaseLeg(call, outboundCall);
            if (callId) {
              logger.debug('[CallFabric] Marking outbound call as ended in backend:', callId);
              callsApi.updateStatus(callId, 'ended').catch(() => {});
            }
          };

          call.on('call.state', (state: any) => {
            logger.debug('[CallFabric] Outbound conf call state:', state);
            if (connectedStates.includes(state)) markActive();
            else if (state === 'ended' || state === 'hangup' || state === 'destroy') endOutboundLeg();
          });

          call.on('call.joined', () => markActive());
          call.on('call.updated', (params: any) => {
            if (params?.state === 'active' || params?.node_id) markActive();
          });

          call.on('destroy', () => {
            logger.debug('[CallFabric] Outbound conference call destroyed');
            endOutboundLeg();
          });

          // Track the call
          const outboundCall: ActiveCall = {
            id: call.id,
            callerId: phoneNumber,
            direction: 'outbound',
            status: 'connecting',
            startTime: new Date(),
            answer: async () => {},
            hangup: async () => await call.hangup(),
            hold: async () => {},
            unhold: async () => {},
            mute: async () => await call.audioMute(),
            unmute: async () => await call.audioUnmute(),
            sendDigits: async (digits: string) => await call.sendDigits(digits),
            leg: call,
          };

          setActiveCall(outboundCall);
          activeCallRef.current = outboundCall;
          conferenceCallRef.current = call;

          // Set conference info
          const conferenceInfo: Conference = {
            id: 0,
            conferenceName: confName,
            conferenceType: 'interaction',
            ownerUserId: Number(user?.id) || 0,
            status: 'active',
            createdAt: new Date().toISOString()
          };
          setAgentConference(conferenceInfo);
          agentConferenceRef.current = conferenceInfo;
          setCallState('ringing');

          // Start the call
          await call.start();

          // Fallback: mark active after start
          setTimeout(() => {
            if (!hasMarkedActive) {
              logger.debug('[CallFabric] Fallback: marking outbound conf active');
              markActive();
            }
          }, 1000);

          // Wait for conference join to complete
          let attempts = 0;
          const maxAttempts = 20; // 10 seconds
          while (!isInConferenceRef.current && attempts < maxAttempts) {
            await new Promise(r => setTimeout(r, 500));
            attempts++;
          }

          if (!isInConferenceRef.current) {
            throw new Error('Could not join the call. Please try again.');
          }

          logger.debug('[CallFabric] In conference, dialing out...');
          const result = await dialOutToConference(confName, context?.contact_id);
          outboundCallDbId = result.call_id; // Store for cleanup in destroy handler
          return result;

        } finally {
          setIsChangingStatus(false);
        }
      }

      // Case 3: A call is being offered to them.
      logger.error('[CallFabric] Case 3: Outbound call refused:', {
        status: currentAgentStatus,
        isInConference: currentIsInConference,
        hasConference: !!currentAgentConference,
        conferenceName: currentAgentConference?.conferenceName
      });

      throw new Error(plan.reason);

    } catch (error: any) {
      logger.error('[CallFabric] Failed to make call:', error);
      // The server's reason when it refused (an API error's own message is
      // only the status code): "You're on a call" from another tab's call.
      if (error?.response?.data?.error) error.message = error.response.data.error;
      statusAfterCallRef.current = null;
      // Setup failed before there was a call (no leg, so no call-state move
      // will end it): back where they were headed, not left Busy.
      if (wentBusyFor && !activeCallRef.current) {
        agentStatusRef.current = wentBusyFor;
        setAgentStatusRef.current(wentBusyFor).catch(() => {});
      }
      setError(error?.message || 'Failed to make call');
      setCallState('idle');
      throw error; // Re-throw so caller knows it failed
    }
  }, [user, trackDevices, releaseLeg]); // Minimal dependencies: refs for everything else

  // Hang up current call
  // Says whether it worked, so a Transfer or Return whose hangup fails
  // doesn't close as if it had, with the caller still on the agent's line.
  const hangup = useCallback(async () => {
    if (!activeCall) return true;
    try {
      await activeCall.hangup();
      setActiveCall(null);
      setCallState('idle');
      return true;
    } catch (error) {
      logger.error('Failed to hang up:', error);
      return false;
    }
  }, [activeCall]);

  // Answer incoming call
  // When agent answers a server-initiated call, SignalWire fetches the SWML URL
  // which joins the agent to the conference automatically
  const answerCall = useCallback(async () => {
    const currentCall = activeCallRef.current;

    logger.debug('[CallFabric] answerCall called');
    logger.debug('[CallFabric] activeCall (from ref):', currentCall?.id);

    if (!currentCall || currentCall.direction !== 'inbound') {
      logger.debug('[CallFabric] No inbound call to answer');
      return;
    }

    try {
      // Get microphone permission before accepting: this triggers the browser
      // prompt if permission hasn't been granted yet
      logger.debug('[CallFabric] Requesting microphone permission...');
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        stream.getTracks().forEach(track => track.stop()); // Release immediately
        logger.debug('[CallFabric] Microphone permission granted');
      } catch (micError) {
        logger.error('[CallFabric] Microphone permission denied:', micError);
        setError('Microphone access required to answer calls');
        return;
      }

      logger.debug('[CallFabric] Accepting incoming call...');
      const call: any = await currentCall.answer();
      logger.debug('[CallFabric] Call answered, call object:', call);

      setCallState('active');

      // If we have a pending assignment, set up conference tracking
      const assignment = pendingCallAssignmentRef.current;
      if (assignment) {
        logger.debug('[CallFabric] Setting conference state from assignment:', assignment.conferenceName);
        const conferenceInfo: Conference = {
          id: 0,
          conferenceName: assignment.conferenceName,
          conferenceType: 'interaction',
          ownerUserId: Number(user?.id) || 0,
          status: 'active',
          createdAt: new Date().toISOString()
        };
        setAgentConference(conferenceInfo);
        agentConferenceRef.current = conferenceInfo;
        setIsInConference(true);
        isInConferenceRef.current = true;
        // The leg in it, so the server's word that the call ended hangs up
        // this leg (cleanupSdkState) and its own end clears the conference.
        conferenceCallRef.current = call;

        // Clear the pending assignment
        setPendingCallAssignment(null);
        pendingCallAssignmentRef.current = null;
      }
    } catch (error) {
      logger.error('[CallFabric] Failed to answer call:', error);
    }
  }, [user]);

  // Join an interaction conference (per-interaction model)
  // Called when the agent accepts a call assignment: dials into the interaction conference
  // where the customer is already waiting
  const joinInteractionConference = useCallback(async (dialAddress: string, conferenceName: string) => {
    if (!client || !user) {
      logger.debug('[CallFabric] Cannot join conference - client or user not ready');
      throw new Error('Client or user not ready');
    }

    if (isInConference) {
      logger.debug('[CallFabric] Already in a conference');
      throw new Error('Already in a conference');
    }

    try {
      logger.debug('[CallFabric] Joining interaction conference:', conferenceName);
      logger.debug('[CallFabric] Dialing:', dialAddress);

      // Dial the resource address (e.g., /public/join-conference?conf=interaction-abc123&agent_id=4)
      const call = await client.dial({
        to: dialAddress,
        rootElement: rootElementRef.current,
        audio: micConstraint(),
        video: false,  // Voice-only - don't request camera
        logLevel: 'debug',
        debug: { logWsTraffic: true },
        userVariables: {
          agent_id: Number(user.id),
          call_type: 'interaction',
          conference_name: conferenceName
        }
      });
      trackDevices(call);

      // Set conference info before starting the call
      const conferenceInfo: Conference = {
        id: 0, // Will be updated by status callback
        conferenceName: conferenceName,
        conferenceType: 'interaction',
        ownerUserId: Number(user.id),
        status: 'active',
        createdAt: new Date().toISOString()
      };
      setAgentConferenceSync(conferenceInfo);

      call.on('call.state', (state: any) => {
        logger.debug('[CallFabric] Interaction conference call state:', state);
        if (state === 'active' || state === 'answered') {
          setIsInConferenceSync(true);
          setConferenceJoinError(null);
          // Clear pending assignment since we're now connected
          setPendingCallAssignment(null);
        } else if (state === 'ending' || state === 'ended') {
          releaseLeg(call, null);
        }
      });

      call.on('destroy', () => {
        logger.debug('[CallFabric] Interaction conference call destroyed');
        releaseLeg(call, null);
      });

      conferenceCallRef.current = call;
      await call.start();

      // Join socket room for conference updates
      if (socket) {
        const token = localStorage.getItem('access_token');
        socket.emit('join_conference', { conference_name: conferenceName, token });
      }

      logger.debug('[CallFabric] Joined interaction conference:', conferenceName);

    } catch (error) {
      logger.error('[CallFabric] Failed to join interaction conference:', error);
      setError('Failed to join conference');
      throw error;
    }
  }, [client, user, isInConference, socket, trackDevices, releaseLeg]);

  // Make a call to a SWML resource (for takeover: connects agent to existing call)
  const makeCallToSwml = useCallback(async (swmlUrl: string, context?: any) => {
    if (!client) {
      setError('Phone system not initialized');
      return;
    }

    try {
      logger.debug('[CallFabric] Making SWML call to:', swmlUrl);
      setCallState('ringing');

      // Track the original call SID for socket-based cleanup
      if (context?.original_call_sid) {
        takeoverCallSidRef.current = context.original_call_sid;
        logger.debug('[CallFabric] Tracking takeover for call SID:', context.original_call_sid);
      }

      const call = await client.dial({
        to: swmlUrl,
        rootElement: rootElementRef.current,
        audio: micConstraint(),
        video: false,
        logLevel: 'debug',
        debug: { logWsTraffic: true },
        userVariables: {
          agent_id: user?.id,
          agent_name: user?.name,
          call_type: 'takeover',
          ...context
        }
      });
      trackDevices(call);

      let hasMarkedActive = false;
      const markCallActive = () => {
        if (hasMarkedActive) return;
        hasMarkedActive = true;
        logger.debug('[CallFabric] Takeover call ACTIVE');
        setCallState('active');
      };

      const cleanupCall = () => {
        // Only while it's still the page's call (see releaseLeg).
        if (activeCallRef.current !== call) return;
        logger.debug('[CallFabric] SWML call cleanup');
        setActiveCall(null);
        activeCallRef.current = null;
        setCallState('idle');
        takeoverCallSidRef.current = null;
      };

      const connectedStates = ['active', 'answered', 'answering', 'early', 'trying'];

      call.on('call.state', (state: any) => {
        logger.debug('[CallFabric] SWML call state:', state);
        if (connectedStates.includes(state)) {
          markCallActive();
        } else if (state === 'ended' || state === 'hangup' || state === 'destroy') {
          cleanupCall();
        }
      });

      call.on('call.joined', () => {
        logger.debug('[CallFabric] SWML call joined');
        markCallActive();
      });

      call.on('destroy', () => {
        logger.debug('[CallFabric] SWML call destroyed');
        cleanupCall();
      });

      setActiveCall(call);
      activeCallRef.current = call;
      await call.start();

      logger.debug('[CallFabric] SWML call started');
      return call;
    } catch (error) {
      logger.error('[CallFabric] Failed to make SWML call:', error);
      setError('Failed to connect to call');
      setCallState('idle');
      throw error;
    }
  }, [client, user, trackDevices]);

  // Observer dial: join a conference-join dial address (from the backend's
  // observe/whisper or observe/barge endpoints) without touching the
  // participant state machine. Hanging up (stopObserverCall) is the only
  // teardown; the conference status callback handles the member-leave event.
  const startObserverCall = useCallback(async (dialAddress: string) => {
    if (!client || !user) {
      throw new Error('Client or user not ready');
    }
    if (observerCallRef.current) {
      throw new Error('Already observing a call');
    }
    try {
      logger.debug('[CallFabric] Observer dialing:', dialAddress);
      setObserverCallState('connecting');
      const call = await client.dial({
        to: dialAddress,
        rootElement: rootElementRef.current,
        audio: micConstraint(),
        video: false,
        userVariables: {
          agent_id: Number(user.id),
          call_type: 'observer',
        },
      });
      trackDevices(call, { own: false });

      call.on('call.state', (state: any) => {
        logger.debug('[CallFabric] Observer call state:', state);
        if (state === 'active' || state === 'answered') {
          setObserverCallState('active');
        } else if (state === 'ending' || state === 'ended') {
          setObserverCallState('idle');
          observerCallRef.current = null;
        }
      });
      call.on('destroy', () => {
        logger.debug('[CallFabric] Observer call destroyed');
        setObserverCallState('idle');
        observerCallRef.current = null;
      });

      observerCallRef.current = call;
      await call.start();
      logger.debug('[CallFabric] Observer call started');
    } catch (error) {
      logger.error('[CallFabric] Observer dial failed:', error);
      setObserverCallState('idle');
      observerCallRef.current = null;
      throw error;
    }
  }, [client, user, trackDevices]);

  const stopObserverCall = useCallback(async () => {
    const call = observerCallRef.current;
    if (!call) return;
    try {
      await call.hangup();
    } catch (error) {
      logger.error('[CallFabric] Observer hangup failed:', error);
    } finally {
      observerCallRef.current = null;
      setObserverCallState('idle');
    }
  }, []);

  // Leave current conference (works for both agent and interaction conferences)
  const leaveConference = useCallback(async () => {
    if (!isInConference || !conferenceCallRef.current) {
      return;
    }

    try {
      logger.debug('[CallFabric] Leaving conference...');

      // Leave socket room first
      if (socket && agentConference?.conferenceName) {
        socket.emit('leave_conference', { conference_name: agentConference.conferenceName });
      }

      await conferenceCallRef.current.hangup();
      // Update refs synchronously to prevent race conditions
      isInConferenceRef.current = false;
      agentConferenceRef.current = null;
      setIsInConference(false);
      setAgentConference(null);
      setConferenceParticipants([]);
      conferenceCallRef.current = null;
      logger.debug('[CallFabric] Left conference');
    } catch (error) {
      logger.error('[CallFabric] Failed to leave conference:', error);
      // Still clear state even if hangup fails
      isInConferenceRef.current = false;
      agentConferenceRef.current = null;
      setIsInConference(false);
      setAgentConference(null);
      setConferenceParticipants([]);
      conferenceCallRef.current = null;
    }
  }, [isInConference, socket, agentConference]);

  // Accept a call assignment: dial out to join the conference.
  // The backend sends a socket notification (not a call) when a customer is
  // routed; the agent clicks Accept and the browser dials out to the conference.
  // This avoids the SignalWire SDK bug where inbound call answering fails due to connection pooling.
  const acceptCallAssignment = useMemo(() => withAcceptGuard(async () => {
    if (!pendingCallAssignment) {
      logger.debug('[CallFabric] No pending call assignment to accept');
      throw new Error('No pending call assignment to accept');
    }

    if (!client || !user) {
      logger.debug('[CallFabric] Cannot accept assignment - client or user not ready');
      throw new Error(`Cannot accept: ${!client ? 'Call Fabric client not connected' : 'user not loaded'}`);
    }

    const { conferenceName, callDbId, assignmentType, context } = pendingCallAssignment;

    logger.debug(`[CallFabric] Accepting ${assignmentType || 'normal'} call assignment via DIAL-OUT:`, conferenceName);

    let dialed: any = null;
    // The line never connected (lib/connectDeadline) and was given up on.
    let gaveUp = false;
    try {
      // Step 1: Prepare the join by storing params in Redis (more reliable than query params)
      logger.debug('[CallFabric] Preparing conference join via API...');
      const prepareParams: Parameters<typeof conferencesApi.prepareJoin>[0] = {
        agent_id: Number(user.id),
        conference_name: conferenceName,
        call_id: callDbId,
      };

      // For backup/escalation, pass the join type and context. Whether an
      // escalation joins as a whisper is the server's (escalate decided it).
      if (assignmentType === 'backup' || assignmentType === 'escalation') {
        prepareParams.type = assignmentType;
        if (context && Object.keys(context).length > 0) {
          prepareParams.context = context;
        }
      } else if (context && Object.keys(context).length > 0) {
        // Normal assignment with AI context: still enable whisper
        prepareParams.context = context;
      }

      const prepareResponse = await conferencesApi.prepareJoin(prepareParams);

      const dialAddress = prepareResponse.data.dial_address;
      logger.debug('[CallFabric] Got dial address from API:', dialAddress);

      // Capture callDbId for status updates in event handlers
      const dbCallIdForHandlers = callDbId;

      // Step 2: Dial out to the conference resource with the token. The
      // dial and its start share one deadline (lib/connectDeadline).
      const within = connectDeadline();
      const call = await within(client.dial({
        to: dialAddress,
        rootElement: rootElementRef.current,
        audio: micConstraint(),
        video: false,  // Voice-only - don't request camera
        logLevel: 'debug',
        debug: { logWsTraffic: true },
        userVariables: {
          agent_id: Number(user.id),
          call_type: 'interaction',
          conference_name: conferenceName,
          token: prepareResponse.data.token
        }
      }));
      dialed = call;
      trackDevices(call);

      // Helper to mark call as connected
      let hasMarkedActive = false;
      const markCallActive = async () => {
        if (gaveUp) {
          // Given up on, and connected after all (the socket came back):
          // the page says they are not on this call, so they must not be.
          hangUpQuietly(call);
          return;
        }
        if (hasMarkedActive) return;
        hasMarkedActive = true;
        logger.debug('[CallFabric] Marking call as ACTIVE');
        setCallState('active');
        // Update backend call status to 'active'
        if (dbCallIdForHandlers) {
          try {
            await callsApi.updateStatus(dbCallIdForHandlers, 'active');
            logger.debug('[CallFabric] Updated call status to active in backend');
          } catch (err) {
            logger.error('[CallFabric] Failed to update call status:', err);
          }
        }
      };

      // Set up call event handlers
      call.on('call.state', async (state: any) => {
        logger.debug('[CallFabric] Conference call state:', state);
        // Connected means answered. 'trying'/'early'/'answering' are a dial
        // still in progress. Marked active then, a dial that goes on to fail
        // (mic, media) leaves the caller alone in the conference with a call
        // nothing re-queues (the offer only re-queues 'assigned').
        // The backend also marks it active when this leg joins the conference.
        const connectedStates = ['active', 'answered'];
        if (connectedStates.includes(state)) {
          await markCallActive();
        } else if (state === 'ended' || state === 'hangup' || state === 'destroy') {
          releaseLeg(call);
          // Update backend call status to 'ended'
          if (dbCallIdForHandlers) {
            try {
              await callsApi.updateStatus(dbCallIdForHandlers, 'ended');
            } catch (err) {
              // Ignore - might already be ended
            }
          }
        }
      });

      // Also listen for media/connect events that indicate connection
      call.on('call.joined', async () => {
        logger.debug('[CallFabric] Call joined event');
        await markCallActive();
      });

      call.on('call.updated', async (params: any) => {
        logger.debug('[CallFabric] Call updated:', params);
        // Only an update that says so: node_id is on updates mid-dial too.
        if (params?.state === 'active') {
          await markCallActive();
        }
      });

      call.on('destroy', async () => {
        logger.debug('[CallFabric] Conference call destroyed');
        releaseLeg(call);
        // Update backend if call had a DB ID
        if (dbCallIdForHandlers) {
          try {
            await callsApi.updateStatus(dbCallIdForHandlers, 'ended');
          } catch (err) {
            // Ignore
          }
        }
      });

      // Track the call
      setActiveCall(call);
      activeCallRef.current = call;
      conferenceCallRef.current = call;
      setCallState('ringing');

      // Set conference info for tracking
      const conferenceInfo: Conference = {
        id: 0,
        conferenceName: conferenceName,
        conferenceType: 'interaction',
        ownerUserId: Number(user.id),
        status: 'active',
        createdAt: new Date().toISOString()
      };
      setAgentConference(conferenceInfo);
      agentConferenceRef.current = conferenceInfo;
      setIsInConference(true);
      isInConferenceRef.current = true;

      // Join the socket room for conference events
      if (socket) {
        const token = localStorage.getItem('access_token');
        socket.emit('join_conference', { conference_name: conferenceName, token });
      }

      // Start the call: this is what initiates the dial
      const starting = call.start();
      void Promise.resolve(starting).then(() => { if (gaveUp) hangUpQuietly(call); }, () => {});
      await within(starting);

      // After call.start() completes, the call should be connected
      // Give it a moment then mark as active if not already
      setTimeout(async () => {
        if (!hasMarkedActive) {
          logger.debug('[CallFabric] Fallback: marking call active after start() completed');
          await markCallActive();
        }
      }, 1000);

      // Set up connectedCustomer with AI context for UI display
      if (pendingCallAssignment.customerInfo) {
        const customer: ConnectedCustomer = {
          callId: pendingCallAssignment.callId || '',
          callDbId: pendingCallAssignment.callDbId,
          callerNumber: pendingCallAssignment.callerNumber || pendingCallAssignment.customerInfo.phone || '',
          queueId: pendingCallAssignment.queueId || '',
          conferenceName: conferenceName,
          customerInfo: {
            phone: pendingCallAssignment.customerInfo.phone,
            name: pendingCallAssignment.customerInfo.name,
            contact_id: pendingCallAssignment.customerInfo.contactId
              ?? pendingCallAssignment.customerInfo.contact_id ?? undefined,
          },
          aiContext: pendingCallAssignment.context || {},
          connectedAt: new Date()
        };
        setConnectedCustomer(customer);
        logger.debug('[CallFabric] Set connectedCustomer with AI context:', pendingCallAssignment.context);

        // Also call the callback if set (for navigation/additional handling)
        if (onCustomerConnectedRef.current) {
          onCustomerConnectedRef.current(customer);
        }
      }

      logger.debug('[CallFabric] Dialing out to conference...');

      // Clear the pending assignment
      setPendingCallAssignment(null);
    } catch (error) {
      logger.error('[CallFabric] Failed to accept call assignment:', error);
      // The line never connected: drop the leg, so a dial that lands late
      // doesn't join them to a call this page says they are not on. Not
      // awaited (hangUpQuietly). It may never fire destroy, so it is untracked here.
      if (error instanceof ConnectTimeout) {
        gaveUp = true;
        hangUpQuietly(dialed);
        untrackDevices(dialed);
      }
      // The attempt's own call too: left set, every later Answer or Take
      // would be refused as "on a call" (acceptGuard) until a reload.
      releaseLeg(dialed);
      // Both were set optimistically before call.start(). If start()
      // rejects there may be no SDK terminal event to clear them, which
      // would leave the agent looking like they are in a conference they
      // never joined: and the reconnect handler would re-join that dead
      // room on the next blip.
      //
      // Scoped to this attempt. Accepts can overlap, and an unscoped
      // rollback would let an older failure tear down the conference a
      // newer, successful accept had just established. React state is
      // cleared under the same guard: the mirroring effect would
      // otherwise restore agentConferenceRef from it.
      if (agentConferenceRef.current?.conferenceName === conferenceName) {
        isInConferenceRef.current = false;
        setIsInConference(false);
        agentConferenceRef.current = null;
        setAgentConference(null);
      }
      // The call ended or went to someone else before the click
      // (prepare-join answers 409 offer_gone): nothing to retry.
      if ((error as any)?.response?.data?.code === 'offer_gone') {
        setPendingCallAssignment(null);
        pendingCallAssignmentRef.current = null;
      }
      throw error;
    }
  }), [withAcceptGuard, pendingCallAssignment, user, client, socket, trackDevices, untrackDevices, hangUpQuietly, releaseLeg]);

  // Accept a call assignment with explicit data (for taking calls from queue)
  const acceptCallAssignmentWithData = useMemo(() => withAcceptGuard(async (assignment: Partial<CallAssignment>) => {
    if (!assignment.conferenceName) {
      logger.debug('[CallFabric] No conference name in assignment data');
      return;
    }

    if (!client || !user) {
      logger.debug('[CallFabric] Cannot accept assignment - client or user not ready');
      return;
    }

    const conferenceName = assignment.conferenceName;
    logger.debug('[CallFabric] Accepting call assignment with data via DIAL-OUT:', conferenceName);

    let dialed: any = null;
    // The line never connected (lib/connectDeadline) and was given up on.
    let gaveUp = false;
    try {
      // A takeover sets them Busy whatever they were. Its wrap-up ends where
      // they were, so routing doesn't offer calls to someone on Break or
      // Offline.
      if (assignment.statusAfterCall) statusAfterCallRef.current = assignment.statusAfterCall;
      // Step 1: Prepare the join by storing params in Redis (more reliable than query params)
      logger.debug('[CallFabric] Preparing conference join via API...');
      const prepared = assignment.preparedJoin
        ? { dial_address: assignment.preparedJoin.dialAddress, token: assignment.preparedJoin.token }
        : (await conferencesApi.prepareJoin({
            agent_id: Number(user.id),
            conference_name: conferenceName,
            call_id: assignment.callDbId
          })).data;
      const prepareResponse = { data: prepared };

      const dialAddress = prepareResponse.data.dial_address;
      logger.debug('[CallFabric] Got dial address from API:', dialAddress);

      // Capture callDbId for status updates in event handlers
      const dbCallIdForStatusUpdate = assignment.callDbId;

      // Step 2: Dial out to the conference resource with the token. The
      // dial and its start share one deadline (lib/connectDeadline).
      const within = connectDeadline();
      const call = await within(client.dial({
        to: dialAddress,
        rootElement: rootElementRef.current,
        audio: micConstraint(),
        video: false,
        logLevel: 'debug',
        debug: { logWsTraffic: true },
        userVariables: {
          agent_id: Number(user.id),
          call_type: 'interaction',
          conference_name: conferenceName,
          token: prepareResponse.data.token
        }
      }));
      dialed = call;
      trackDevices(call);

      // Helper to mark call as connected
      let hasMarkedActive = false;
      const markCallActive = async () => {
        if (gaveUp) {
          // Given up on, and connected after all (the socket came back):
          // the page says they are not on this call, so they must not be.
          hangUpQuietly(call);
          return;
        }
        if (hasMarkedActive) return;
        hasMarkedActive = true;
        logger.debug('[CallFabric] Marking call as ACTIVE (with data)');
        setCallState('active');
        // Update backend call status to 'active'
        if (dbCallIdForStatusUpdate) {
          try {
            await callsApi.updateStatus(dbCallIdForStatusUpdate, 'active');
            logger.debug('[CallFabric] Updated call status to active in backend');
          } catch (err) {
            logger.error('[CallFabric] Failed to update call status:', err);
          }
        }
      };

      // Set up call event handlers
      call.on('call.state', async (state: any) => {
        logger.debug('[CallFabric] Conference call state:', state);
        // Connected means answered. 'trying'/'early'/'answering' are a dial
        // still in progress. Marked active then, a dial that goes on to fail
        // (mic, media) leaves the caller alone in the conference with a call
        // nothing re-queues (the offer only re-queues 'assigned').
        // The backend also marks it active when this leg joins the conference.
        const connectedStates = ['active', 'answered'];
        if (connectedStates.includes(state)) {
          await markCallActive();
        } else if (state === 'ended' || state === 'hangup' || state === 'destroy') {
          releaseLeg(call);
          // Update backend call status to 'ended'
          if (dbCallIdForStatusUpdate) {
            try {
              await callsApi.updateStatus(dbCallIdForStatusUpdate, 'ended');
            } catch (err) {
              // Ignore - might already be ended
            }
          }
        }
      });

      // Also listen for media/connect events that indicate connection
      call.on('call.joined', async () => {
        logger.debug('[CallFabric] Call joined event');
        await markCallActive();
      });

      call.on('call.updated', async (params: any) => {
        logger.debug('[CallFabric] Call updated:', params);
        // Only an update that says so: node_id is on updates mid-dial too.
        if (params?.state === 'active') {
          await markCallActive();
        }
      });

      call.on('destroy', async () => {
        logger.debug('[CallFabric] Conference call destroyed');
        releaseLeg(call);
        // Update backend if call had a DB ID
        if (dbCallIdForStatusUpdate) {
          try {
            await callsApi.updateStatus(dbCallIdForStatusUpdate, 'ended');
          } catch (err) {
            // Ignore
          }
        }
      });

      // Track the call
      setActiveCall(call);
      activeCallRef.current = call;
      conferenceCallRef.current = call;
      setCallState('ringing');

      // Set conference info for tracking
      const conferenceInfo: Conference = {
        id: 0,
        conferenceName: conferenceName,
        conferenceType: 'interaction',
        ownerUserId: Number(user.id),
        status: 'active',
        createdAt: new Date().toISOString()
      };
      setAgentConference(conferenceInfo);
      agentConferenceRef.current = conferenceInfo;
      setIsInConference(true);
      isInConferenceRef.current = true;

      // Join the socket room for conference events
      if (socket) {
        const token = localStorage.getItem('access_token');
        socket.emit('join_conference', { conference_name: conferenceName, token });
      }

      // Start the call: this is what initiates the dial
      const starting = call.start();
      void Promise.resolve(starting).then(() => { if (gaveUp) hangUpQuietly(call); }, () => {});
      await within(starting);

      // After call.start() completes, the call should be connected
      // Give it a moment then mark as active if not already
      setTimeout(async () => {
        if (!hasMarkedActive) {
          logger.debug('[CallFabric] Fallback: marking call active after start() completed');
          await markCallActive();
        }
      }, 1000);

      // Set up connectedCustomer with AI context for UI display
      if (assignment.customerInfo) {
        const customer: ConnectedCustomer = {
          callId: assignment.callId || '',
          callDbId: assignment.callDbId,
          callerNumber: assignment.callerNumber || assignment.customerInfo.phone || '',
          queueId: assignment.queueId || '',
          conferenceName: conferenceName,
          customerInfo: {
            phone: assignment.customerInfo.phone,
            name: assignment.customerInfo.name,
            contact_id: assignment.customerInfo.contactId
              ?? assignment.customerInfo.contact_id ?? undefined,
          },
          aiContext: assignment.context || {},
          connectedAt: new Date()
        };
        setConnectedCustomer(customer);
        logger.debug('[CallFabric] Set connectedCustomer with AI context:', assignment.context);

        // Also call the callback if set (for navigation/additional handling)
        if (onCustomerConnectedRef.current) {
          onCustomerConnectedRef.current(customer);
        }
      }

      logger.debug('[CallFabric] Dialing out to conference...');

      // Clear any pending assignment
      setPendingCallAssignment(null);
    } catch (error) {
      logger.error('[CallFabric] Failed to accept call assignment:', error);
      if (assignment.statusAfterCall) statusAfterCallRef.current = null;
      // The line never connected: drop the leg, so a dial that lands late
      // doesn't join them to a call this page says they are not on. Not
      // awaited (hangUpQuietly). It may never fire destroy, so it is untracked here.
      if (error instanceof ConnectTimeout) {
        gaveUp = true;
        hangUpQuietly(dialed);
        untrackDevices(dialed);
      }
      // The attempt's own call too: left set, every later Answer or Take
      // would be refused as "on a call" (acceptGuard) until a reload.
      releaseLeg(dialed);
      // Both were set optimistically before call.start(). If start()
      // rejects there may be no SDK terminal event to clear them, which
      // would leave the agent looking like they are in a conference they
      // never joined: and the reconnect handler would re-join that dead
      // room on the next blip.
      //
      // Scoped to this attempt. Accepts can overlap, and an unscoped
      // rollback would let an older failure tear down the conference a
      // newer, successful accept had just established. React state is
      // cleared under the same guard: the mirroring effect would
      // otherwise restore agentConferenceRef from it.
      if (agentConferenceRef.current?.conferenceName === conferenceName) {
        isInConferenceRef.current = false;
        setIsInConference(false);
        agentConferenceRef.current = null;
        setAgentConference(null);
      }
      throw error;
    }
  }), [withAcceptGuard, user, client, socket, trackDevices, untrackDevices, hangUpQuietly, releaseLeg]);

  // Reject a call assignment: the customer stays in the queue
  const rejectCallAssignment = useCallback(async () => {
    const declined = pendingCallAssignment;
    if (!declined) {
      return;
    }

    logger.debug('[CallFabric] Rejecting call assignment:', declined.conferenceName);

    // Over HTTP, so an expired access token is refreshed and retried. A
    // socket message carries the stored token, and an expired one drops the
    // decline: the caller waits out the offer and the agent is put on Break
    // for missing it. The banner stays up until it's done.
    try {
      await callsApi.decline(declined.callDbId ?? declined.callId);
    } catch (error) {
      if (declineCanBeRetried(error)) {
        toast.error("Couldn't decline the call. Try again.");
        return;
      }
    }

    // Only this banner: another call may have been offered meanwhile.
    setPendingCallAssignment(current =>
      current && current.callDbId === declined.callDbId ? null : current);
  }, [pendingCallAssignment]);

  // Keep refs updated for use in setAgentStatus (avoids circular dependency)
  useEffect(() => {
    leaveAgentConferenceRef.current = leaveConference;
  }, [leaveConference]);

  // Keep refs updated for use in makeCall (avoids stale closures)
  useEffect(() => {
    isInConferenceRef.current = isInConference;
  }, [isInConference]);

  useEffect(() => {
    setAgentStatusRef.current = setAgentStatus;
  }, [setAgentStatus]);

  useEffect(() => {
    agentStatusRef.current = agentStatus;
  }, [agentStatus]);

  useEffect(() => {
    pendingCallAssignmentRef.current = pendingCallAssignment;
  }, [pendingCallAssignment]);

  useEffect(() => {
    clientRef.current = client;
  }, [client]);

  useEffect(() => {
    activeCallRef.current = activeCall;
  }, [activeCall]);

  useEffect(() => {
    agentConferenceRef.current = agentConference;
  }, [agentConference]);

  // Helper functions that update both state and ref synchronously
  // This prevents race conditions where ref is stale when makeCall is called
  const setIsInConferenceSync = (value: boolean) => {
    isInConferenceRef.current = value;
    setIsInConference(value);
  };

  const setAgentConferenceSync = (value: Conference | null) => {
    agentConferenceRef.current = value;
    setAgentConference(value);
  };

  // Auto-transition agent status based on this tab's call lifecycle:
  // available to busy when its call connects, busy to after-call when it ends.
  // On the moment the call state changes only: the status is the account's
  // (the server sends it to every tab), so another tab, or this one after a
  // reload, is idle while the status says busy, and must not end a call it
  // isn't on. A manually chosen Busy isn't a call either.
  const prevCallStateRef = useRef(callState);
  useEffect(() => {
    const prev = prevCallStateRef.current;
    prevCallStateRef.current = callState;
    if (prev === callState) return;
    const outboundAttempt = outboundAttemptRef.current;
    if (callState === 'idle' || callState === 'active') outboundAttemptRef.current = false;
    const move = callStatusMove(prev, callState, agentStatus, outboundAttempt);
    if (move === 'busy') {
      logger.debug('[CallFabric] Auto-transition: available → busy (call active)');
      setAgentStatus('busy', true);
    } else if (move === 'after-call') {
      logger.debug('[CallFabric] Auto-transition: busy → after-call (call ended)');
      acwAutoEnteredRef.current = true;
      setAgentStatus('after-call');
    } else if (move === 'countdown' && !acwAutoEnteredRef.current) {
      // The server's wrap-up arrived before this tab saw its call end.
      acwAutoEnteredRef.current = true;
      setAcwKick((k) => k + 1);
    }
    // Status transitions are driven only by callState. The setter is mirrored
    // through a ref for timer callbacks and is not an effect trigger.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [callState]);

  // Listening in, whispering or barging (the observer call) occupies the
  // supervisor too: Busy while it lasts, so routing doesn't offer them a
  // call meanwhile, and back to Available after if that's what they were.
  const prevObserverStateRef = useRef(observerCallState);
  const observerTookAvailableRef = useRef(false);
  useEffect(() => {
    const prev = prevObserverStateRef.current;
    prevObserverStateRef.current = observerCallState;
    if (prev === observerCallState) return;
    if (observerCallState === 'active' && agentStatusRef.current === 'available') {
      observerTookAvailableRef.current = true;
      setAgentStatusRef.current('busy', true).catch(() => {});
    } else if (observerCallState === 'idle' && observerTookAvailableRef.current) {
      observerTookAvailableRef.current = false;
      if (agentStatusRef.current === 'busy') {
        setAgentStatusRef.current('available').catch(() => {});
      }
    }
  }, [observerCallState]);

  // ACW timer: only for the auto-entered after-call state above. Counts
  // down ACW_SECONDS then returns the agent to 'available'. Any manual
  // status change cancels it (the status leaves 'after-call', which both
  // clears the interval via cleanup and resets the auto-entered flag).
  useEffect(() => {
    if (agentStatus !== 'after-call' || !acwAutoEnteredRef.current) {
      if (agentStatus !== 'after-call') acwAutoEnteredRef.current = false;
      setAcwSecondsLeft(null);
      return;
    }
    setAcwSecondsLeft(ACW_SECONDS);
    // The agent's own outbound call: back to Offline or Break if that's
    // where they called from (outboundCallPlan). Taken now, so a wrap-up the
    // agent cancels doesn't leave it for a later call's.
    const returnTo = statusAfterCallRef.current ?? 'available';
    statusAfterCallRef.current = null;
    const startedAt = Date.now();
    const id = setInterval(() => {
      const left = ACW_SECONDS - Math.floor((Date.now() - startedAt) / 1000);
      if (left <= 0) {
        clearInterval(id);
        acwAutoEnteredRef.current = false;
        setAcwSecondsLeft(null);
        logger.debug(`[CallFabric] ACW window expired: auto-returning to ${returnTo}`);
        setAgentStatusRef.current(returnTo).catch(() => {});
      } else {
        setAcwSecondsLeft(left);
      }
    }, 1000);
    return () => clearInterval(id);
  }, [agentStatus, acwKick]);

  // Page refresh: an agent who was Available is still Available on the
  // server (a reload is inside the disconnect grace), so once the client is
  // ready and the server has said so, the softphone goes back online. No
  // conference join until a call is assigned. It waits for the server
  // rather than trusting the tab's remembered status, which is stale when a
  // status was chosen elsewhere since.
  useEffect(() => {
    if (!client || !isClientReady || !serverStatusKnown || hasAttemptedAutoRejoinRef.current) {
      return;
    }
    hasAttemptedAutoRejoinRef.current = true;

    if (agentStatus !== 'available' || isOnline) {
      logger.debug('[CallFabric] Client ready, no auto-restore needed (status:', agentStatus, ')');
      return;
    }

    logger.debug('[CallFabric] Client ready, bringing the softphone back online...');
    // As choosing Available does: ask for the mic now, not when a call is
    // already ringing.
    if (micPermission !== 'granted') {
      void requestMicPermission(true);
    }
    const doRestore = async () => {
      setIsChangingStatus(true);
      setConferenceJoinError(null);
      try {
        await goOnline();
      } catch (onlineError) {
        // As in setAgentStatus: offers still reach this tab.
        logger.warn('[CallFabric] Softphone registration failed on restore; staying available:', onlineError);
      } finally {
        setIsChangingStatus(false);
      }
    };

    doRestore();
    // Restoration runs once, when the SDK client is ready and the server's
    // status is in. Including live status/function identities can redial
    // mid-session.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, isClientReady, serverStatusKnown]);

  // On every (re)connect, show the account's status as the server has it: a
  // change broadcast while the socket was away never reached this page.
  useEffect(() => {
    if (connectionStatus === 'connected') {
      void syncStatusFromServer();
    }
  }, [connectionStatus, syncStatusFromServer]);

  // A broadcast that arrived mid-change was set aside for the change's
  // answer, but may be the newer of the two (a call ending into wrap-up
  // while the page was asking for Busy): once the change is done, show
  // what the server has.
  useEffect(() => {
    if (!isChangingStatus && statusBroadcastMissedRef.current) {
      statusBroadcastMissedRef.current = false;
      void syncStatusFromServer();
    }
  }, [isChangingStatus, syncStatusFromServer]);

  // Listen for socket status updates
  useEffect(() => {
    if (!socket) return;

    const handleAgentStatus = (data: { status: AgentStatusType; reason?: string }) => {
      logger.debug('[CallFabric] Status from server:', data);
      if (data.reason === 'missed_offer') {
        // An offer went unanswered (backend call_offers): the call went to
        // someone else and nothing more is offered until they're back. A
        // change of this tab's in flight would answer over it: read again
        // once that's done.
        statusChangesRef.current += 1;
        if (isChangingStatus) statusBroadcastMissedRef.current = true;
        sessionStorage.setItem('agent_status', data.status);
        setAgentStatusState(data.status);
        setServerStatusKnown(true);
        toast("You missed a call, so you're on Break. Set yourself Available when you're back.",
          { duration: 15000 });
        return;
      }
      // A wrap-up the server started (agent_presence.release_from_call)
      // shows here; only the tab whose call ended counts it down (below). If
      // every tab counted down, every tab's softphone would go online at
      // once, and one failing would take the account Offline. The server
      // ends a wrap-up no tab does.
      // Only update if not currently changing. Every status change arrives
      // here, from any tab or the server, so all tabs show the account's.
      if (!isChangingStatus) {
        // The account's status, so it also answers for a read this drops.
        statusChangesRef.current += 1;
        sessionStorage.setItem('agent_status', data.status);
        setAgentStatusState(data.status);
        setServerStatusKnown(true);
        // Auto-rejoin is handled by the effect that watches isClientReady.
      } else {
        statusBroadcastMissedRef.current = true;
      }
    };

    socket.on('agent_status', handleAgentStatus);

    return () => {
      socket.off('agent_status', handleAgentStatus);
    };
  }, [socket, isChangingStatus]);

  // Conference socket event handlers
  useEffect(() => {
    if (!socket) return;

    // Handle participant joined event
    const handleParticipantJoined = (data: {
      conference_name: string;
      participant: ConferenceParticipant;
    }) => {
      logger.debug('[CallFabric] Participant joined:', data);

      // Use ref to avoid stale closure
      if (agentConferenceRef.current?.conferenceName === data.conference_name) {
        const base = listFor(data.conference_name);
        setConferenceParticipants(current => withJoined(base(current), data.participant));
      }
    };

    // Joining the room answers with who is on the call already. The join and
    // leave events only name people who come or go after this page joined,
    // so without this a backup or supervisor joining a live call would list
    // only themselves.
    const handleJoinedConference = (data: {
      conference_name: string;
      participants?: ConferenceParticipant[];
    }) => {
      const onCall = data?.participants;
      if (!onCall?.length) return;
      if (agentConferenceRef.current?.conferenceName !== data.conference_name) return;
      const base = listFor(data.conference_name);
      setConferenceParticipants(current => withOnCall(base(current), onCall));
    };

    // Handle participant left event. The server sends the participant
    // object (conferences.py), not a top-level participant_id.
    const handleParticipantLeft = (data: {
      conference_name: string;
      participant?: ConferenceParticipant;
      participant_id?: string;
    }) => {
      logger.debug('[CallFabric] Participant left:', data);
      const leftId = data.participant?.participantId ?? data.participant_id;

      // Use ref to avoid stale closure
      if (leftId && agentConferenceRef.current?.conferenceName === data.conference_name) {
        const base = listFor(data.conference_name);
        setConferenceParticipants(current => withLeft(base(current), leftId, data.participant));
      }
    };

    // Handle customer routed to conference
    const handleCustomerRouted = (data: {
      call_id: string;
      call_db_id?: number;
      caller_number?: string | null;
      queue_id?: string | null;
      context?: AICollectedContext;
      agent_id?: number;
      agent_name?: string;
      conference_name: string;
      customer_call_sid?: string;
      customer_info: {
        phone: string;
        name?: string;
        contact_id?: number | null;
      };
    }) => {
      logger.debug('[CallFabric] Customer routed to conference:', data);
      logger.debug('[CallFabric] Current agent conference (ref):', agentConferenceRef.current?.conferenceName);

      // Use ref to get current value (avoid stale closure)
      const currentConference = agentConferenceRef.current;

      if (currentConference?.conferenceName === data.conference_name) {
        // Add the customer as a new participant, under the id the
        // participant events use (the caller's leg), so the caller is
        // listed once whichever of the two arrives first.
        const customerParticipant: ConferenceParticipant = {
          id: Date.now(), // Temporary ID
          conferenceId: currentConference.id,
          callId: data.call_db_id,
          participantType: 'customer',
          participantId: data.customer_call_sid || data.customer_info.phone,
          displayName: data.customer_info.phone,
          status: 'joining',
          joinedAt: new Date().toISOString(),
          isMuted: false,
          isDeaf: false
        };

        const base = listFor(data.conference_name);
        setConferenceParticipants(current => {
          const prev = base(current);
          return prev.some(p => p.participantId === customerParticipant.participantId)
            ? prev
            : [...prev, customerParticipant];
        });

        // Answering the call already set up its customer (with the AI's
        // context) and ran the callback. This event follows when the caller
        // joins. Rebuilt from it, the customer would lose that context, and
        // the callback would look up a contact with no phone and leave the
        // caller's page for the call list.
        if (connectedCustomerRef.current?.conferenceName === data.conference_name) {
          logger.debug('[CallFabric] Customer already connected for this conference');
          return;
        }

        // Extract AI context from the data
        const aiContext: AICollectedContext = {
          ...data.context,
          // Also check global_data for additional fields
          ...(data.context?.global_data || {})
        };

        // Create the connected customer object
        const customer: ConnectedCustomer = {
          callId: data.call_id,
          callDbId: data.call_db_id,
          callerNumber: data.caller_number || data.customer_info?.phone || '',
          queueId: data.queue_id || '',
          conferenceName: data.conference_name,
          customerInfo: {
            phone: data.customer_info?.phone || '',
            name: data.customer_info?.name,
            contact_id: data.customer_info?.contact_id ?? undefined,
          },
          aiContext,
          connectedAt: new Date()
        };

        // Store the connected customer
        setConnectedCustomer(customer);

        // Call the callback if set (for navigation)
        if (onCustomerConnectedRef.current) {
          onCustomerConnectedRef.current(customer);
        }

        logger.debug('Customer connected:', data.customer_info.name || data.customer_info.phone);
        logger.debug('AI Context:', aiContext);
      } else {
        logger.debug('[CallFabric] Conference name mismatch or no conference. Expected:', currentConference?.conferenceName, 'Got:', data.conference_name);
      }
    };

    // Handle conference status update
    const handleConferenceUpdate = (data: {
      conference_id: number;
      conference_name: string;
      status: 'active' | 'ended';
      participant_count: number;
    }) => {
      logger.debug('[CallFabric] Conference update:', data);

      // Use ref to avoid stale closure
      const currentConference = agentConferenceRef.current;
      if (currentConference?.conferenceName === data.conference_name) {
        const updated = {
          ...currentConference,
          id: data.conference_id,
          status: data.status
        };
        agentConferenceRef.current = updated;
        setAgentConference(updated);
      }
    };

    // Handle call assignment (per-interaction conference model)
    // When a customer is routed to this agent, we receive a call_assignment event
    // with the dial address to join the interaction conference
    const handleCallAssignment = (data: any) => {
      logger.debug('[CallFabric] Call assignment received:', data);

      // Detect if this is a backup/escalation assignment from call_control.py
      // vs a normal queue assignment from callcenter_socketio.py
      const isMultiAgent = data.type === 'backup' || data.type === 'escalation';

      let assignment: CallAssignment;

      if (isMultiAgent) {
        // Backup or escalation assignment: different payload shape
        logger.debug(`[CallFabric] ${data.type} assignment: conference ${data.conference_name}`);
        logger.debug('Requesting agent:', data.requesting_agent);

        assignment = joinOfferAssignment(data);
      } else {
        // Normal queue assignment
        logger.debug('Conference:', data.conference_name);
        logger.debug('Customer:', data.customer_info);
        logger.debug('Agent call SID:', data.agent_call_sid);

        assignment = {
          callId: data.call_id,
          callDbId: data.call_db_id,
          callerNumber: data.caller_number,
          queueId: data.queue_id,
          context: data.context,
          agentId: data.agent_id,
          agentName: data.agent_name,
          conferenceName: data.conference_name,
          agentCallSid: data.agent_call_sid,
          customerInfo: data.customer_info,
          // Another agent handing this call over (call_control.transfer_call):
          // the banner says who, with their note. Accepts like a queue call.
          assignmentType: data.assignment_type === 'transfer' ? 'transfer' : 'normal',
          requestingAgent: data.assignment_type === 'transfer' ? data.transferred_by : undefined,
          transferNote: data.transfer_note || undefined,
        };
      }

      setPendingCallAssignment(assignment);

      // The incoming call from the server will trigger the 'ringing' state
      // UI will show call info from this assignment + standard answer/reject buttons
      logger.debug(`[CallFabric] Call assignment received (${assignment.assignmentType || 'normal'})`);
    };

    socket.on('conference_participant_joined', handleParticipantJoined);
    socket.on('joined_conference', handleJoinedConference);
    socket.on('conference_participant_left', handleParticipantLeft);
    socket.on('customer_routed_to_conference', handleCustomerRouted);
    socket.on('conference_update', handleConferenceUpdate);
    socket.on('call_assignment', handleCallAssignment);
    // The offer ended some other way (backend call_offers.withdraw): declined
    // or answered in another tab, unanswered (the missed-call notice comes
    // with the status change), or the call ended or went elsewhere.
    const handleAssignmentWithdrawn = (data: { call_db_id?: number; reason?: string }) => {
      const pending = pendingCallAssignmentRef.current;
      if (pending && data?.call_db_id != null && Number(pending.callDbId) === Number(data.call_db_id)) {
        setPendingCallAssignment(null);
        pendingCallAssignmentRef.current = null;
        if (data.reason === 'ended') toast('The caller hung up before you answered.');
      }
    };
    socket.on('call_assignment_withdrawn', handleAssignmentWithdrawn);

    return () => {
      socket.off('conference_participant_joined', handleParticipantJoined);
      socket.off('joined_conference', handleJoinedConference);
      socket.off('conference_participant_left', handleParticipantLeft);
      socket.off('customer_routed_to_conference', handleCustomerRouted);
      socket.off('conference_update', handleConferenceUpdate);
      socket.off('call_assignment', handleCallAssignment);
      socket.off('call_assignment_withdrawn', handleAssignmentWithdrawn);
    };
  // The handlers read refs (agentConferenceRef) to avoid stale closures, so
  // only socket is a dependency.
  }, [socket]);

  // When the agent leaves a conference, mark any tracked outbound dial call
  // as ended in the backend. This covers all conference types (Case 1 where
  // the agent was already in conference, Case 2 outbound conference, queue
  // calls).
  useEffect(() => {
    if (!isInConference && outboundDialCallIdRef.current) {
      const callId = outboundDialCallIdRef.current;
      logger.debug('[CallFabric] Conference ended, marking outbound dial call as ended:', callId);
      callsApi.updateStatus(callId, 'ended').catch(() => {});
      outboundDialCallIdRef.current = null;
    }
  }, [isInConference]);

  // Socket-based cleanup for calls where the Call Fabric SDK doesn't fire 'destroy'
  // This handles two scenarios:
  // 1. Takeover calls: SWML connect verb doesn't fire destroy when customer hangs up
  // 2. Outbound conference calls: customer hangs up their phone but agent's SDK leg stays open
  useEffect(() => {
    if (!socket) return;

    // Shared cleanup: hang up the agent's leg in the conference whose call
    // ended, and reset the state that goes with it. A call the agent is on
    // outside it is left alone, so an earlier call's end can't hang up the
    // call that came after it.
    const cleanupSdkState = (reason: string) => {
      logger.debug(`[CallFabric] Socket cleanup (${reason}): resetting SDK state`);

      const leg = conferenceCallRef.current;
      if (leg) {
        try { leg.hangup(); } catch (e) { /* already ended */ }
      }

      // Reset call state when the current call is that leg (or the wrapper
      // around it of an outbound or answered inbound call)
      const currentCall = activeCallRef.current;
      if (currentCall && leg && (currentCall === leg || currentCall.leg === leg)) {
        setCallState('idle');
        setActiveCall(null);
        activeCallRef.current = null;
      }
      outboundDialCallIdRef.current = null;

      // Reset conference state (for outbound conference calls)
      setIsInConference(false);
      isInConferenceRef.current = false;
      setAgentConference(null);
      agentConferenceRef.current = null;
      setConnectedCustomer(null);
      conferenceCallRef.current = null;
    };

    const handleCallEnded = (data: { callId: number; call_sid?: string; conference_name?: string; assigned_agent_id?: number }) => {
      // Match 1: Conference calls by conference name
      const currentConf = agentConferenceRef.current;
      if (currentConf && data.conference_name && data.conference_name === currentConf.conferenceName) {
        cleanupSdkState(`call_ended: conference ${currentConf.conferenceName}`);
        return;
      }

      // Match 2: Outbound dialed calls by DB ID
      if (outboundDialCallIdRef.current && data.callId === outboundDialCallIdRef.current) {
        cleanupSdkState('call_ended: outbound dial');
        return;
      }
    };

    const handleCallUpdate = (data: { call: any }) => {
      const call = data.call;
      if (!call) return;

      // A banner for this call: gone once the call has ended, and (for a
      // call offered to this agent, not a backup/escalation ring into a live
      // call) once it's no longer waiting for them: answered here or in
      // another tab, re-queued, or given to someone else.
      const pending = pendingCallAssignmentRef.current;
      if (pending && pending.callDbId != null && Number(pending.callDbId) === Number(call.id)) {
        const ended = ['ended', 'completed', 'failed'].includes(call.status);
        const isJoin = pending.assignmentType === 'backup' || pending.assignmentType === 'escalation';
        const stillMine = call.status === 'assigned' && Number(call.assigned_agent_id) === Number(user?.id);
        if (ended || (!isJoin && !stillMine)) {
          setPendingCallAssignment(null);
          pendingCallAssignmentRef.current = null;
          if (ended) toast('The caller hung up before you answered.');
        }
      }

      // The outbound call we dialed was answered (SignalWire's state callback,
      // relayed as this update). Left at 'ringing' for the whole call, its
      // end would never start wrap-up and the agent would stay Busy.
      if (call.status === 'active' && outboundDialCallIdRef.current != null
          && Number(call.id) === Number(outboundDialCallIdRef.current)) {
        setCallState((state) => (state === 'ringing' ? 'active' : state));
        return;
      }

      const isEnded = ['ended', 'completed'].includes(call.status);
      if (!isEnded) return;

      // Match 1: Conference calls by conference name (outbound calls, queue calls, takeover)
      // When the customer's call ends, its conference_name matches our active conference
      const currentConf = agentConferenceRef.current;
      if (currentConf && call.conference_name === currentConf.conferenceName) {
        cleanupSdkState(`conference call ended: ${currentConf.conferenceName}`);
        return;
      }

      // Match 2: Outbound dialed call by DB ID
      // This handles the case where the SDK already fired 'destroy' (clearing
      // activeCallRef and agentConferenceRef) before the socket event arrives
      if (outboundDialCallIdRef.current && call.id === outboundDialCallIdRef.current) {
        cleanupSdkState(`outbound dial call_update ended: ${call.id}`);
        return;
      }
    };

    socket.on('call_ended', handleCallEnded);
    socket.on('call_update', handleCallUpdate);

    return () => {
      socket.off('call_ended', handleCallEnded);
      socket.off('call_update', handleCallUpdate);
    };
  }, [socket, user?.id]);

  // Re-join the conference room after a socket reconnect.
  //
  // Room membership is per-connection state on the server: a reconnect gets a
  // new session and the old rooms are gone. The three join_conference emits
  // live inside async join flows, not effects, so nothing re-runs them: the
  // agent stays on the call but stops receiving conference events for it.
  // One handler covers all three because it re-joins whatever conference is
  // current rather than whichever one a closure happened to capture.
  //
  // The isInConference guard is what makes that safe. The SDK's
  // ended/destroy paths clear that flag (they leave agentConferenceRef
  // holding the old name, which is why the flag and not the name is the
  // thing checked), so a conference that has finished cannot be
  // resurrected by a later reconnect.
  useEffect(() => {
    if (!socket) return;
    const rejoinConferenceRoom = () => {
      const conferenceName = agentConferenceRef.current?.conferenceName;
      if (!isInConferenceRef.current || !conferenceName) return;
      const token = localStorage.getItem('access_token');
      if (!token) return;
      logger.debug('[CallFabric] Socket reconnected → re-joining conference room:', conferenceName);
      socket.emit('join_conference', { conference_name: conferenceName, token });
    };
    socket.on('connect', rejoinConferenceRoom);
    return () => {
      socket.off('connect', rejoinConferenceRoom);
    };
  }, [socket]);

  // Status after a page load follows the server. A reload inside the
  // disconnect grace finds the agent as they were, and the effect above
  // brings an Available agent's softphone back online. A sign-in after
  // signing out finds them Offline (sign-out sets it), so they choose when
  // to go Available.

  // Initialize client on mount, clean up on unmount. Keyed on who's signed
  // in: this provider lives above the routes, so it outlasts a sign-out, and
  // the next person to sign in in the same tab must not get the previous
  // one's softphone (their subscriber) and status.
  const sessionUserId = user?.id;
  useEffect(() => {
    // Whose session this run belongs to (none while auth is still loading).
    const ranForUserId = sessionUserId;
    // The ref, which the previous session's cleanup has just cleared, not
    // this render's `client`, which is still that session's and would skip
    // the new softphone when someone else signs in without signing out.
    if (user && !clientRef.current && !initializingRef.current) {
      initializeClient();
    }

    // Hard-refresh / tab close cleanup. React unmount alone isn't enough:
    // Ctrl+Shift+R kills the page synchronously before lifecycle hooks fire,
    // leaving SignalWire's side still considering the subscriber registered.
    // The next page load fails to register with "device already registered
    // for push notifications" until SignalWire's session timeout elapses.
    // beforeunload fires before the page navigates away, which gives a
    // chance to tell SignalWire we're going. Best-effort: the request may
    // not complete before the page dies.
    //
    // On a call, leaving drops it (a WebRTC call can't survive the page), so
    // ask first. Nothing else happens until the page really goes (pagehide):
    // going offline here would leave an agent who stays unregistered.
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      if (isInConferenceRef.current && agentConferenceRef.current?.conferenceName) {
        e.preventDefault();
        e.returnValue = '';
        return;
      }
      goOfflineNow();
    };
    const onPageHide = () => {
      const conferenceName = isInConferenceRef.current ? agentConferenceRef.current?.conferenceName : null;
      if (conferenceName) conferencesApi.agentLeftOnUnload(conferenceName);
      goOfflineNow();
    };
    const goOfflineNow = () => {
      const c = clientRef.current;
      if (c) {
        try {
          // Don't await: page is about to die. Just kick off the request.
          c.offline().catch(() => {});
        } catch {
          // Ignore
        }
      }
    };
    window.addEventListener('beforeunload', onBeforeUnload);
    window.addEventListener('pagehide', onPageHide);

    return () => {
      window.removeEventListener('beforeunload', onBeforeUnload);
      window.removeEventListener('pagehide', onPageHide);
      // Properly disconnect the SDK client to prevent orphaned WebRTC connections
      // This is critical during Vite HMR: without cleanup, old RTCPeerConnections
      // linger and cause "_sdpReady called in wrong state: closed" errors
      const currentClient = clientRef.current;
      if (currentClient) {
        logger.debug('[CallFabric] Cleaning up SDK client on unmount');
        try {
          currentClient.offline().catch(() => {});
        } catch (e) {
          // Ignore cleanup errors
        }
      }
      if (rootElementRef.current) {
        rootElementRef.current.remove();
        rootElementRef.current = null;
      }
      // Reset initialization ref so re-mount can initialize again
      initializingRef.current = false;
      initSessionRef.current += 1;
      initFailureRef.current = null;
      // A signed-in session ended or changed hands: nothing of it carries
      // into the next one. Not when the run had no user: on a refresh the
      // provider mounts before auth restores the user, and the remembered
      // Available must survive that to bring the softphone back online.
      if (ranForUserId != null) {
        clientRef.current = null;
        setClient(null);
        setIsClientReady(false);
        setIsOnline(false);
        hasAttemptedAutoRejoinRef.current = false;
        statusChangesRef.current += 1;
        setServerStatusKnown(false);
        agentStatusRef.current = 'offline';
        setAgentStatusState('offline');
        acwAutoEnteredRef.current = false;
        setAcwSecondsLeft(null);
        pendingCallAssignmentRef.current = null;
        setPendingCallAssignment(null);
      }
    };
    // This is a user-session mount/unmount boundary. Client changes are read
    // through clientRef so cleanup always targets the latest SDK instance.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionUserId]);

  // Helper functions for connected customer
  const setOnCustomerConnected = useCallback((callback: ((customer: ConnectedCustomer) => void) | undefined) => {
    onCustomerConnectedRef.current = callback;
  }, []);

  const clearConnectedCustomer = useCallback(() => {
    setConnectedCustomer(null);
  }, []);

  // Recovery for "WebRTC endpoint registration failed" (SignalWire error
  // -32603). Clears the SDK's persisted subscriber state in localStorage
  // (it stores everything under `sw:*` keys per the registration-runtime
  // spec), tries to politely offline any still-connected client, and
  // reloads the page so the next mount runs `initializeClient`,
  // `getSubscriberToken` and `client.online()` from scratch.
  //
  // Surfaced in the agent header as a "Reset" button when
  // `registrationError` is set.
  const resetCallFabricState = useCallback(async () => {
    logger.warn('[CallFabric] resetCallFabricState invoked: clearing cached SDK state');
    // Best-effort offline. The SDK's offline() can hang if the WebSocket
    // is already dead, so race it against a short timeout.
    try {
      const c = clientRef.current;
      if (c) {
        await Promise.race([
          c.offline().catch(() => {}),
          new Promise((resolve) => setTimeout(resolve, 800)),
        ]);
      }
    } catch (e) {
      logger.debug('[CallFabric] offline() during reset failed (non-fatal):', e);
    }
    // Remove every SDK-owned localStorage key. The SDK stores its protocol-
    // type binding under `sw:{subscriberId}:pt`; clearing all `sw:` keys
    // gives a clean slate even across subscriber switches.
    try {
      const keys = Object.keys(localStorage).filter((k) => k.startsWith('sw:'));
      for (const k of keys) localStorage.removeItem(k);
      logger.warn(`[CallFabric] Cleared ${keys.length} sw:* localStorage keys`);
    } catch (e) {
      logger.warn('[CallFabric] localStorage clear failed:', e);
    }
    // Hard reload bypasses any in-memory module caches and forces a fresh
    // SDK initialization + token mint.
    window.location.reload();
  }, []);

  const value: CallFabricContextType = {
    client,
    activeCall,
    isOnline,
    isInitializing,
    isClientReady,
    error,
    registrationError,
    callState,
    isMuted,
    isOnHold,
    ownLegStartedAt,
    micPermission,
    agentStatus,
    isChangingStatus,
    conferenceJoinError,
    // Conference state
    agentConference,
    conferenceParticipants,
    isInConference,
    // Connected customer state
    connectedCustomer,
    onCustomerConnected: onCustomerConnectedRef.current,
    setOnCustomerConnected,
    clearConnectedCustomer,
    // Actions
    setAgentStatus,
    initializeClient,
    makeCall,
    hangup,
    answerCall,
    requestMicPermission,
    // Call-method dispatch. `activeCall` can be either (a) the raw CF SDK
    // Call from `client.dial(...)` or (b) a wrapped shim we construct for
    // outbound calls. The raw SDK exposes audioMute/audioUnmute; the shim
    // exposes mute/unmute.
    //
    // Conference-joined calls (dial to a SWML resource that ends in
    // join_conference) on @signalwire/client@dev throw
    // ``CapabilityError: Missing audio mute capability`` from audioMute():
    // the SDK's per-call capability set doesn't include audio_mute when the
    // call landed through SWML. We don't get to flip that flag from the
    // client side, and the conference participant verb doesn't grant it.
    //
    // Fallback chain: try every SDK method we can spot, then drop down to
    // toggling the RTCRtpSender.track.enabled flag directly. WebRTC mutes
    // by zeroing the outgoing audio frames, which is exactly what the SDK's
    // happy-path audioMute does under the hood: we're just doing it
    // ourselves when the SDK refuses.
    // On hold the agent's mic is off whatever the mute says; mute waits until
    // they resume (the button is disabled meanwhile).
    mute: () => {
      if (heldRef.current) return Promise.resolve();
      wantMutedRef.current = true;
      return enqueueMuteOp(async () => {
        if (!wantMutedRef.current) return;   // unmuted again before this ran
        if (!(await setLocalAudioMuted(activeCall, true, setMuted))) {
          wantMutedRef.current = mutedRef.current;
        }
      });
    },
    unmute: () => {
      if (heldRef.current) return Promise.resolve();
      wantMutedRef.current = false;
      return enqueueMuteOp(async () => {
        if (wantMutedRef.current) return;    // muted again before this ran
        if (!(await setLocalAudioMuted(activeCall, false, setMuted))) {
          wantMutedRef.current = mutedRef.current;
          return;
        }
        // A mic chosen while muted: switch now that the agent is live anyway.
        if (micChangePendingRef.current) {
          micChangePendingRef.current = false;
          for (const [call, { own }] of deviceCallsRef.current) {
            if (own) await switchMic(call, true);
          }
        }
      });
    },
    hold,
    unhold,
    sendDigits: async (digits: string) => { await activeCall?.sendDigits?.(digits); },
    // Conference actions (per-interaction model)
    joinInteractionConference,
    leaveConference,
    // Recovery
    resetCallFabricState,
    // Takeover calls
    makeCallToSwml,
    // Observer dial (whisper/barge)
    observerCallState,
    startObserverCall,
    stopObserverCall,
    // ACW countdown
    acwSecondsLeft,
    // Pending call assignment
    pendingCallAssignment,
    acceptCallAssignment,
    acceptCallAssignmentWithData,
    rejectCallAssignment
  };

  return (
    <CallFabricContext.Provider value={value}>
      {children}
    </CallFabricContext.Provider>
  );
}

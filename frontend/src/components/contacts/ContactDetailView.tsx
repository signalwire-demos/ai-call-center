import { useState, useEffect, useLayoutEffect, useRef } from 'react';
import toast from 'react-hot-toast';
import {
  ArrowLeft,
  Phone,
  PhoneOff,
  Bot,
  Mail,
  Edit2,
  Star,
  Clock,
  Ban,
  MoreHorizontal,
  Trash2,
  Mic,
  MicOff,
  AlertCircle,
  X,
  PhoneCall,
  Users,
  Loader2,
} from 'lucide-react';
import { Contact, Interaction, TranscriptionMessage, Call, CallLeg } from '../../types/callcenter';
import { contactsApi, callsApi, callControlApi, pageClientId, rememberLeaveToken } from '../../services/api';
import api from '../../services/api';
import { useCallFabric } from '../../hooks/useCallFabric';
import { useCallFabricContext } from '../../contexts/CallFabricContext';
import { useSocketContext } from '../../contexts/SocketContext';
import { LiveCallTab, SentimentData } from './LiveCallTab';
import { AssistRail } from './AssistRail';
import { parseServerTime } from '../../lib/serverTime';
import { summaryLines } from '../../lib/callSummary';
import { shortAgentName } from '../../lib/agentNames';
import { useAssistAvailability } from './useAssistAvailability';
import { AssistWidget, useAssistPanels } from './AssistWidget';
import { CallDetailTab } from './CallDetailTab';
import CallControlPanel from './CallControlPanel';
import { PendingCallbackBanner } from './PendingCallbackBanner';
import { ConferenceParticipants } from './ConferenceParticipants';
import { ObserverControls } from '../shared/ObserverControls';
import { useAuthStore } from '../../stores/authStore';
import { DemoTip, HowItWorks, useDemoTip, useVerifyStore } from '@private';
import { usePageTourStore } from '../../stores/pageTourStore';
import { isSupervisory } from '../../lib/roles';
import { callControlAccess, hangUpControls } from '../../lib/callControlAccess';
import { useCallCapabilities } from '../../hooks/useCallCapabilities';
import { usePermissions } from '../../hooks/usePermissions';
import { useContactPanelMode } from '../../hooks/useContactPanelMode';
import { logger } from '../../lib/logger';
import { mergeTranscript } from '../../lib/transcriptMerge';
import { Tabs, Chip, Button, PillBadge, CallHistoryRow, StatusDot, AI_GLYPH, type TabItem, type RestraintStatus, type RouteStep } from '../restraint';

interface ContactDetailViewProps {
  contact: Contact;
  onContactUpdate: (contact: Contact) => void;
  onContactDelete?: (contactId: number) => void;
  activeCallForContact?: Call; // Inbound/AI call for this contact from parent
  liveSentiment?: SentimentData | null; // Real-time sentiment from AI agent
  /** The agent is on a live call with this contact and Assist is beside it:
   *  the page gives the call the room the list was taking. */
  onLiveFocusChange?: (focused: boolean) => void;
  /** The page's list is hidden for the call; this brings it back. */
  listHidden?: boolean;
  listLabel?: string;
  onShowList?: () => void;
}

/** Renders AI context summary as readable text instead of raw JSON */
export function AISummaryDisplay({ summary }: { summary: string }) {
  // Try to parse as JSON: if it looks like AI context, render it nicely
  try {
    const parsed = JSON.parse(summary);
    if (typeof parsed === 'object' && parsed !== null) {
      const { customer_name, department, reason, outcome, notes, ...rest } = parsed;
      const parts: string[] = [];
      if (reason) parts.push(reason);
      if (notes && notes !== reason) parts.push(notes);
      if (!parts.length) {
        // Fallback: render all values as a sentence
        parts.push(...Object.values(rest).filter(v => typeof v === 'string' && v !== 'unknown' && v !== 'not specified') as string[]);
      }

      return (
        <span className="inline">
          {parts.length > 0 ? (
            <span>{parts.join(' · ')}</span>
          ) : (
            <span className="text-ink-dim">No summary available</span>
          )}
          {(department && department !== 'unknown') && (
            <Chip className="ml-2 !py-0.5 capitalize align-middle">{department}</Chip>
          )}
          {outcome && (
            // Neutral tags; only an abandoned call is marked (color marks deviation).
            <Chip
              dot={outcome === 'abandoned' ? 'error' : undefined}
              className="ml-1 !py-0.5 align-middle"
            >
              {outcome.replace(/_/g, ' ')}
            </Chip>
          )}
        </span>
      );
    }
  } catch {
    // Not JSON: render as plain text
  }
  return <span>{summary}</span>;
}

export function ContactDetailView({
  contact, onContactUpdate, onContactDelete, activeCallForContact, liveSentiment,
  onLiveFocusChange, listHidden = false, listLabel = 'List', onShowList,
}: ContactDetailViewProps) {
  const assist = useAssistAvailability();
  const [interactions, setInteractions] = useState<Interaction[]>([]);
  const [isLoadingInteractions, setIsLoadingInteractions] = useState(false);
  // Call history is paginated (newest-first). We hold the loaded window and
  // append older pages on demand via "Load older calls".
  const [isLoadingMoreInteractions, setIsLoadingMoreInteractions] = useState(false);
  const [interactionsTotal, setInteractionsTotal] = useState(0);
  const [hasMoreInteractions, setHasMoreInteractions] = useState(false);
  const interactionsPageRef = useRef(1);
  const contactIdRef = useRef(contact.id);
  const INTERACTIONS_PER_PAGE = 20;
  const [isEditing, setIsEditing] = useState(false);
  const [activeTab, setActiveTab] = useState<'history' | 'notes' | 'details' | 'live' | 'callDetail'>('history');
  const [showMoreMenu, setShowMoreMenu] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);
  const moreMenuRef = useRef<HTMLDivElement>(null);

  // Selected historical call for detail view
  const [selectedHistoryCall, setSelectedHistoryCall] = useState<Interaction | null>(null);

  // Get shared socket from context
  const { socket } = useSocketContext();

  // Call state
  const [transcription, setTranscription] = useState<TranscriptionMessage[]>([]);
  // Hosted first visit: the last hint of the live call page's sequence
  // (LiveCallTab runs the first three), on what the visitor can do.
  const tabIsPointing = usePageTourStore((s) => s.pointing);
  const takeOverTip = useDemoTip('demo-take-over');
  const listenTip = useDemoTip('demo-listen');
  const landedTip = useDemoTip('demo-call-landed');
  // Listen's player opens where the tabs' hint would sit, so that hint
  // keeps for a later call once they have pressed Listen on this page.
  const [listenUsed, setListenUsed] = useState(false);
  // Where the Call History tab is, for the hint that points at it: the
  // tabs before it come and go with the call.
  const historyTabRef = useRef<HTMLSpanElement>(null);
  const notesTabRef = useRef<HTMLSpanElement>(null);
  const [tabLefts, setTabLefts] = useState({ history: 0, notes: 0 });
  useLayoutEffect(() => {
    // 21px: from the bubble's edge to the tip of its arrow.
    const under = (label: HTMLSpanElement | null) => {
      const tab = label?.closest('button');
      return tab ? Math.max(0, tab.offsetLeft + tab.offsetWidth / 2 - 21) : 0;
    };
    const next = { history: under(historyTabRef.current), notes: under(notesTabRef.current) };
    setTabLefts((prev) => (prev.history === next.history && prev.notes === next.notes ? prev : next));
  }, [contact.id, activeCallForContact?.id, activeCallForContact?.status, activeTab]);
  // Whether a call was live on this contact's page while it was open: its
  // end is when Call History has something to say.
  // Kept by contact: going straight from one contact with a call to another
  // with one must arm it for the second.
  const [liveOnContact, setLiveOnContact] = useState<typeof contact.id | null>(null);
  const callWasLive = liveOnContact === contact.id;
  const [callDuration, setCallDuration] = useState(0);

  // Published list rates for the live cost ticker: one fetch per
  // mount; failure just hides the ticker.
  const [costRates, setCostRates] = useState<Record<string, number> | null>(null);
  useEffect(() => {
    callsApi.costRates().then((r) => setCostRates(r.data.rates)).catch(() => {});
  }, []);
  const [isAICall, setIsAICall] = useState(false);
  const [currentCallSid, setCurrentCallSid] = useState<string | null>(null);

  const inboundCallSid = activeCallForContact?.signalwire_call_sid || (activeCallForContact as any)?.call_sid;
  const effectiveCallSid = currentCallSid || inboundCallSid;

  // Call Fabric hook
  const {
    activeCall,
    isInitializing,
    error: callError,
    callState,
    isMuted,
    makeCall,
    hangup,
    mute,
    unmute,
    connectedCustomer,
  } = useCallFabric();

  // Call Fabric context for taking queued calls
  const { acceptCallAssignmentWithData, agentStatus, isClientReady, isInConference, conferenceParticipants, ownLegStartedAt, isOnHold } = useCallFabricContext();

  // The backend call the agent answered, for when this contact's call row has
  // not been matched (yet): its SID, and its row id for call-control. Only
  // when it is this contact's call: on another contact's page it would put
  // the answered caller's call behind that contact's controls.
  const answeredIsThisContact = !!connectedCustomer && (
    (connectedCustomer.customerInfo?.contact_id != null
      && connectedCustomer.customerInfo.contact_id === contact.id)
    || (!!contact.phone && (connectedCustomer.callerNumber === contact.phone
      || connectedCustomer.customerInfo?.phone === contact.phone))
  );
  const answeredCallSid = answeredIsThisContact ? connectedCustomer?.callId || undefined : undefined;
  const answeredCallDbId = answeredIsThisContact ? connectedCustomer?.callDbId : undefined;
  const { can } = usePermissions();

  // State for taking queued calls
  const [isTakingCall, setIsTakingCall] = useState(false);

  // Call control state (hold lives in CallFabricContext: it is the agent's
  // leg that goes silent)
  const [isRecording, setIsRecording] = useState(false);
  const { user: currentUser } = useAuthStore();
  // Hosted-demo outbound is verify-first: an unverified visitor can't place
  // calls, and even verified the demo only reaches their own number. Gate
  // the contact "Call" button proactively so it isn't a click-to-fail.
  const demoMode = useAuthStore((s) => !!s.runtimeConfig?.demo_mode);
  const isDemoVisitor = useAuthStore((s) => s.user != null && s.user.workspace_id != null);
  const verifyDone = useVerifyStore((s) => s.verified);
  const demoCallGated = demoMode && isDemoVisitor;

  // Per-call capability set, used to gate transport-specific UI like
  // ObserverControls (Listen) and ConferenceParticipants: a call without the
  // multi-party capabilities hides those surfaces.
  const callCaps = useCallCapabilities(activeCallForContact);

  // Hydrate recording state from backend when a call becomes active, so the
  // Record button reflects reality on first render instead of always showing
  // "Record" regardless of the call's actual state.
  useEffect(() => {
    const callId = activeCallForContact?.id;
    if (!callId) {
      setIsRecording(false);
      return;
    }
    let cancelled = false;
    callControlApi
      .getRecordingStatus(callId)
      .then((res) => {
        if (!cancelled) setIsRecording(Boolean(res.data.active));
      })
      .catch(() => {
        // Ignore: endpoint may 404 for non-eligible call types. Default off.
      });
    return () => {
      cancelled = true;
    };
  }, [activeCallForContact?.id]);
  const [takeCallError, setTakeCallError] = useState<string | null>(null);

  // AI Agent form state
  const [showAIForm, setShowAIForm] = useState(false);
  const [availableAgents, setAvailableAgents] = useState<{ id: string; name: string; route: string; description: string }[]>([]);
  const [aiFormData, setAiFormData] = useState({
    agentType: 'outbound-sales',
    contactName: '',
    company: '',
    accountTier: '',
    isVip: false,
    additionalContext: '',
  });
  const [isSubmittingAI, setIsSubmittingAI] = useState(false);
  const [aiFormError, setAiFormError] = useState<string | null>(null);

  // Check if this contact has a call in the queue (waiting, assigned, queued, or urgent)
  // but not if the agent is already in conference (connected to the call)
  const queueStatuses = ['waiting', 'assigned', 'queued', 'urgent'];
  const isCallInQueue = activeCallForContact &&
    queueStatuses.includes(activeCallForContact.status || '') &&
    !isInConference;  // Don't show queue banner when agent is connected
  const queueStatus = activeCallForContact?.queue_status || activeCallForContact?.status;
  const isUrgent = activeCallForContact?.is_urgent || queueStatus === 'urgent';
  const waitTime = activeCallForContact?.wait_time_seconds;

  // Handle taking a queued call
  const handleTakeQueuedCall = async () => {
    if (!activeCallForContact) return;

    setIsTakingCall(true);
    setTakeCallError(null);

    try {
      // Call the take API to assign the call to this agent
      const response = await callsApi.take(activeCallForContact.id);
      const conferenceName = response.data.conference_name || activeCallForContact.conference_name;

      if (!conferenceName) {
        throw new Error('No conference name returned. The call may have ended.');
      }

      // Dial into the conference
      // Pass AI context from the call so it's available for display
      const aiContext = (activeCallForContact as any).aiContext || {};
      logger.debug('[ContactDetail] Passing AI context to call:', aiContext);

      await acceptCallAssignmentWithData({
        callId: String(activeCallForContact.signalwire_call_sid || activeCallForContact.call_sid || activeCallForContact.id),
        callDbId: Number(activeCallForContact.id),
        callerNumber: activeCallForContact.from_number || activeCallForContact.phoneNumber || '',
        queueId: activeCallForContact.queue_id || activeCallForContact.queueId || '',
        conferenceName: conferenceName,
        customerInfo: {
          phone: activeCallForContact.from_number || activeCallForContact.phoneNumber || '',
          name: activeCallForContact.customerName || contact.displayName,
          contactId: contact.id,
        },
        context: aiContext,
      });

      logger.debug('[ContactDetail] Successfully took queued call');
    } catch (error: any) {
      logger.error('[ContactDetail] Failed to take call:', error);
      setTakeCallError(error?.response?.data?.error || error?.message || 'Failed to take call');
    } finally {
      setIsTakingCall(false);
    }
  };

  // Format wait time display
  const formatWaitTime = (seconds?: number) => {
    if (!seconds) return '';
    if (seconds < 60) return `${seconds}s`;
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}m ${secs}s`;
  };

  // Panel mode is derived from the agent's SDK session, not from the inbound
  // Call row's mutable status field. See useContactPanelMode.ts for the full
  // precedence rules. The short version: if callState === 'active' or there's
  // an `activeCall`, panel goes human-active regardless of what the customer-
  // side Call row says, so AI controls don't stick after a handoff.
  const panel = useContactPanelMode(activeCallForContact, contact.id);

  // Outbound AI dispatched from this very page: while the backend's
  // call_update hasn't propagated yet, `isAICall` (local state, set in
  // handleSubmitAIForm) acts as a UI bridge. Once the row arrives, the
  // hook's Rule 4 (handler_type === 'ai') takes over and this term is
  // redundant. The `!showHumanControls` guard hides AI controls whenever the
  // agent is on a live human leg: the SDK is the authoritative tie-breaker.
  const showAIControls = panel.showAIMonitor || (isAICall && !panel.showHumanControls);

  // The agent's conference, when it's this contact's call: on another
  // contact's page it isn't (panel.legElsewhere), and showing it there would
  // put the agent's End and call controls on the wrong call.
  const inThisConference = isInConference && !panel.legElsewhere;
  const isAgentConnected = inThisConference && (callState === 'active' || callState === 'ringing');
  const isOutboundCallInProgress = panel.showRinging;
  const isAgentOnCall = panel.isAgentOnCall || (isAICall && !!currentCallSid);

  // The active-call control surface (header action buttons + the secondary
  // controls row: End / Mute / Take over, CallControlPanel, Listen, conference
  // participants) renders for any live call on this contact: human-active
  // (SDK leg), AI-monitored (the AI is handling the contact's call while the
  // agent watches), or when the agent is in the conference. isAgentOnCall
  // alone is true only for SDK human_active/outbound, so gating on it would
  // hide the whole surface on AI-monitored calls. Individual buttons still
  // self-gate on showAIControls / showHumanControls for the human-vs-AI
  // distinction.
  const hasLiveCallSurface = isAgentOnCall || showAIControls || inThisConference;
  // Hosted first visit: Listen's hint comes first on a live call's page (it
  // is the thing to try while the call is young), and the rest wait for it.
  const listenHintDue = listenTip.shouldShow && activeTab === 'live' && showAIControls && Boolean(activeCallForContact?.id || currentCallSid) && !panel.showHumanControls
    && activeCallForContact?.assigned_agent_id !== currentUser?.id
    && callCaps.canMonitor && can('can_listen_ai_calls');

  // Broader "is there any call activity tied to this contact", for the places
  // that hide the AI form / call-history selector when a queued call exists
  // for the contact.
  const hasAnyActiveCall = isAgentOnCall || !!activeCallForContact;
  useEffect(() => {
    if (hasAnyActiveCall) setLiveOnContact(contact.id);
  }, [hasAnyActiveCall, contact.id]);
  // Hosted first visit: the header's "your call landed here" has done its
  // job once a live call's page is open. Left up, it sits on this page. A
  // caller still waiting in the queue is not under Active Calls yet.
  const landedTipSeen = hasLiveCallSurface && landedTip.shouldShow;
  useEffect(() => {
    if (landedTipSeen) landedTip.dismiss();
    // dismiss is recreated each render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [landedTipSeen]);

  // Get display status for calls
  const getOutboundCallStatus = () => {
    // If agent is in conference (connected to inbound call), show Connected
    if (isAgentConnected) return 'Connected';

    // First check browser callState (for browser-initiated calls)
    if (callState === 'ringing' && !activeCall) return 'Calling...';
    if (callState === 'ringing') return 'Ringing...';
    if (callState === 'active') return 'Connected';
    if (callState === 'ending') return 'Ending...';

    // Then check activeCallForContact status (for server-initiated dial-out)
    if (activeCallForContact?.direction === 'outbound') {
      const status = activeCallForContact.status;
      if (status === 'ringing' || status === 'connecting') return 'Ringing...';
      if (status === 'active') return 'Connected';
      if (status === 'ended' || status === 'failed') return 'Ended';
    }

    return 'Connected';
  };

  // Load interactions when contact changes. Also reset any per-contact
  // drill-down state: without this, switching to a new contact while the
  // callDetail tab is active leaves the previous contact's call detail
  // rendered against the new contact's header.
  useEffect(() => {
    contactIdRef.current = contact.id;
    loadInteractions();
    setSelectedHistoryCall(null);
    if (activeTab === 'callDetail') {
      setActiveTab('history');
    }
    // The live-call trio has to be cleared here too, and it is not just the
    // stale transcript that leaks. `isAICall` and `currentCallSid` feed
    // `isAgentOnCall` and `showAIControls` above, so carrying them across a
    // contact switch renders the previous contact's AI call controls on the
    // new contact's panel: offering actions against a call this contact has
    // nothing to do with.
    //
    // Nothing re-populates these two for the new contact: they are set only
    // by Send AI on this screen. A new contact who genuinely has a live call
    // is driven by the parent's `activeCallForContact` instead, which is
    // where panel mode and `inboundCallSid` come from.
    setTranscription([]);
    setIsAICall(false);
    setCurrentCallSid(null);
    // Form state is per-contact too: an error raised for the previous
    // contact's dial should not greet the next one.
    setAiFormError(null);
    setShowAIForm(false);
    // A 'live' tab is as contact-specific as 'callDetail', but only leave it
    // when the new contact has nothing live: switching between two contacts
    // who are both on a call should stay on 'live', and the auto-live effect
    // may not re-run to put it back.
    if (activeTab === 'live' && !activeCallForContact) {
      setActiveTab('history');
    }
    // activeTab is sampled for a one-time conditional reset; tab changes must
    // not reload the interaction or clear the selected call.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [contact.id]);

  // Track call duration
  useEffect(() => {
    if (!activeCall) {
      setCallDuration(0);
      return;
    }

    const interval = setInterval(() => {
      setCallDuration(prev => prev + 1);
    }, 1000);

    return () => clearInterval(interval);
  }, [activeCall]);

  // A call this desk is only watching (the AI has it) has no line of ours to
  // count from: its time is since it started, as its row in Active Calls
  // shows it. Counted from our own line it would stand at 0:00 for the whole
  // call.
  // The same holds while our line is on another contact's call.
  const watching = !!activeCallForContact && (!activeCall || panel.legElsewhere);
  const watchedStartMs = watching && activeCallForContact
    ? parseServerTime(
        (activeCallForContact as any).answeredAt || (activeCallForContact as any).answered_at
          || activeCallForContact.created_at || (activeCallForContact as any).createdAt
          || (activeCallForContact as any).startTime,
      )
    : null;
  const [watchedSeconds, setWatchedSeconds] = useState(0);
  useEffect(() => {
    if (watchedStartMs == null) {
      setWatchedSeconds(0);
      return;
    }
    const tick = () => setWatchedSeconds(Math.max(0, Math.floor((Date.now() - watchedStartMs) / 1000)));
    tick();
    const interval = setInterval(tick, 1000);
    return () => clearInterval(interval);
  }, [watchedStartMs]);
  const shownDuration = activeCallForContact?.duration || (watching ? watchedSeconds : callDuration);

  // Listen for call end events via WebSocket (clears local call state when remote party hangs up)
  useEffect(() => {
    if (!socket || !currentCallSid) return;

    const handleCallUpdate = (data: { call: any }) => {
      const call = data.call;
      if (!call) return;
      const callSid = call.call_sid || call.signalwire_call_sid || call.signalwireCallSid;
      if (callSid === currentCallSid && ['ended', 'completed', 'failed'].includes(call.status)) {
        logger.debug('[ContactDetail] Call ended via socket event, clearing local state');
        setCurrentCallSid(null);
        setIsAICall(false);
        loadInteractions();
      }
    };

    const handleCallEnded = (data: { call_sid?: string; callId?: number }) => {
      if (data.call_sid === currentCallSid) {
        logger.debug('[ContactDetail] call_ended event received, clearing local state');
        setCurrentCallSid(null);
        setIsAICall(false);
        loadInteractions();
      }
    };

    socket.on('call_update', handleCallUpdate);
    socket.on('call_ended', handleCallEnded);
    return () => {
      socket.off('call_update', handleCallUpdate);
      socket.off('call_ended', handleCallEnded);
    };
    // loadInteractions is intentionally sampled by the event handlers; it is
    // declared later in this large component and is not an event trigger.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [socket, currentCallSid]);

  // Listen for transcription updates via WebSocket
  useEffect(() => {
    if (!effectiveCallSid || !socket) return;

    logger.debug('[ContactDetail] Subscribing to transcription for call:', effectiveCallSid);

    // The live lines this effect has shown, so a history load (the first, or
    // one after a reconnect) keeps those it doesn't hold yet: one that landed
    // while the load was in flight, or after it.
    const liveLines: TranscriptionMessage[] = [];

    // Fetch existing transcription history for this call: on mount, and
    // again after a reconnect, since the lines spoken while the socket was
    // down never arrive as events.
    //
    // Aborted from this effect's cleanup rather than filtered on arrival. The
    // cleanup runs precisely when contact or call changes, i.e. the moment
    // this response stops being wanted, so there is no window and no ref
    // timing to reason about. (Comparing a captured sid against the closure's
    // own `effectiveCallSid` cannot work: they are the same variable.)
    let transcriptFetch: AbortController | null = null;
    const loadTranscriptHistory = () => {
      transcriptFetch?.abort();
      const fetchControl = new AbortController();
      transcriptFetch = fetchControl;
      api.get(`/api/calls/${effectiveCallSid}`, { signal: fetchControl.signal })
        .then(res => {
          const existing: TranscriptionMessage[] = (res.data.transcriptions || []).map((t: any) => ({
            id: String(t.id || t.sequence_number),
            speaker: t.speaker || 'caller',
            text: t.transcript || t.text,
            timestamp: t.created_at || new Date().toISOString(),
            by: t.keywords?.by,
            byUserId: t.keywords?.by_user_id,
          }));
          logger.debug(`[ContactDetail] Loaded ${existing.length} existing transcriptions`);
          setTranscription(mergeTranscript(existing, liveLines, line => line.id));
        })
        .catch(err => {
          if (err?.name === 'CanceledError' || err?.code === 'ERR_CANCELED') return;
          console.debug('[ContactDetail] Could not load transcription history:', err.message);
        });
    };
    loadTranscriptHistory();

    // Join the call room to receive events for this specific call
    const token = localStorage.getItem('access_token');
    if (token) {
      socket.emit('join_call', {
        call_sid: effectiveCallSid,
        token: token
      });
      logger.debug('[ContactDetail] Joined call room:', effectiveCallSid);
    }

    const handleTranscription = (data: any) => {
      // Match by call_sid (could be SignalWire ID or our internal ID)
      if (data.call_sid === effectiveCallSid || data.call_id === effectiveCallSid) {
        logger.debug('[ContactDetail] Received transcription:', data);
        // Map speaker from backend's 'speaker' field, or fallback to mapping 'role'
        // role: 'remote-caller' = caller, 'local-caller' = agent/AI
        let speaker = data.speaker;
        if (!speaker && data.role) {
          speaker = data.role === 'remote-caller' ? 'caller' : 'agent';
        }
        // The stored row's id, as history lines carry it, so a history read
        // and the live events reconcile on it (lib/transcriptMerge).
        const id = data.id != null ? String(data.id) : `live-${Date.now()}`;
        if (liveLines.some(line => line.id === id)) return;
        const entry: TranscriptionMessage = {
          id,
          speaker: speaker || 'caller',
          text: data.text,
          timestamp: new Date().toISOString(),
          by: data.by,
          byUserId: data.by_user_id,
        };
        liveLines.push(entry);
        // A history read that finished just before this event already shows it.
        setTranscription(prev => (prev.some(line => line.id === id) ? prev : [...prev, entry]));
      }
    };

    socket.on('transcription', handleTranscription);

    // Recording state: backend emits `recording_status` from the SignalWire
    // recording webhook (in-progress / completed / failed) and `recording` when
    // a completed recording_url is available. Sync local state to whichever
    // arrives, so the button reflects reality even when the state change wasn't
    // initiated by this client.
    const handleRecordingStatus = (data: { call_sid?: string; status?: string }) => {
      if (data.call_sid !== effectiveCallSid) return;
      const s = (data.status || '').toLowerCase();
      if (s === 'recording' || s === 'in-progress') setIsRecording(true);
      else if (s === 'completed' || s === 'stopped' || s === 'failed' || s === 'no-input') {
        setIsRecording(false);
      }
    };
    const handleRecordingFinished = (data: { call_sid?: string }) => {
      if (data.call_sid !== effectiveCallSid) return;
      setIsRecording(false);
    };
    socket.on('recording_status', handleRecordingStatus);
    socket.on('recording', handleRecordingFinished);

    // Socket.IO room membership is server-side state. When the socket
    // disconnects (network blip, tab sleep, server restart) and reconnects,
    // the server's session for this socket is brand new: the old room
    // subscriptions are gone. The Socket.IO client object itself is reused
    // on reconnect, so the outer effect doesn't re-fire and nothing re-emits
    // join_call; the transcript and the recording status would go dead
    // until a refresh.
    //
    // So this listens to the socket's own `connect` event (fires on every
    // reconnect, not just the first) and re-emits join_call to rejoin the
    // call-id room. Flask-SocketIO join_room is a no-op when already a member.
    const handleSocketReconnect = () => {
      const token = localStorage.getItem('access_token');
      if (token) {
        socket.emit('join_call', { call_sid: effectiveCallSid, token });
        logger.debug('[ContactDetail] Socket reconnected → re-joined call room:', effectiveCallSid);
      }
      // What was said while the socket was down only exists server-side.
      loadTranscriptHistory();
    };
    socket.on('connect', handleSocketReconnect);

    return () => {
      // Drop the history fetch first: this cleanup runs on a contact or
      // call change, which is exactly when its result would land on the
      // wrong screen.
      transcriptFetch?.abort();
      socket.off('transcription', handleTranscription);
      socket.off('recording_status', handleRecordingStatus);
      socket.off('recording', handleRecordingFinished);
      socket.off('connect', handleSocketReconnect);
      // Leave the call room when component unmounts or call changes
      socket.emit('leave_call', { call_sid: effectiveCallSid });
    };
    // contact.id is in the deps so this effect's cleanup - and with it the
    // abort above - runs on a contact change directly, rather than waiting for
    // the reset to change the SID.
  }, [effectiveCallSid, socket, contact.id]);

  // Auto-switch to live tab when call starts (including inbound AI calls and outbound browser calls)
  useEffect(() => {
    if (hasAnyActiveCall) {
      logger.debug('[ContactDetail] Active call detected, switching to live tab. callState:', callState);
      setActiveTab('live');
    }
  }, [hasAnyActiveCall, callState]);

  // Track previous call state to detect when call ends
  // Keyed by contact: bare call objects can't tell "switched away from a
  // contact who had a live call" from "the call ended", and changing contacts
  // would open the new contact's newest history item as though their call
  // had just finished.
  const prevActiveCallRef = useRef({ contactId: contact.id, call: activeCallForContact });
  useEffect(() => {
    const sameContact = prevActiveCallRef.current.contactId === contact.id;
    const hadActiveCall = sameContact ? prevActiveCallRef.current.call : undefined;
    const hasActiveCall = activeCallForContact;

    // Call just ended: show the call detail view
    if (hadActiveCall && !hasActiveCall) {
      logger.debug('[ContactDetail] Call ended, loading interactions and opening detail view');
      // Reload interactions to get the just-completed call
      const endedForContact = contact.id;
      const loadAndSelectCall = async () => {
        try {
          const response = await contactsApi.getInteractions(contact.id, 1, INTERACTIONS_PER_PAGE);
          // Call A ends, agent switches to B, A's interactions land: without
          // this the just-ended call of the previous contact is selected and
          // opened under the new one.
          if (contactIdRef.current !== endedForContact) return;
          const newInteractions = response.data.interactions;
          setInteractions(newInteractions);
          setInteractionsTotal(response.data.total);
          setHasMoreInteractions(response.data.page < response.data.pages);
          interactionsPageRef.current = 1;

          // Select the most recent call (should be the one that just ended)
          if (newInteractions.length > 0) {
            setSelectedHistoryCall(newInteractions[0]);
            setActiveTab('callDetail');
          } else {
            setActiveTab('history');
          }
        } catch (error) {
          logger.error('Failed to load interactions after call ended:', error);
          // A failed reload for the previous contact must not kick the
          // contact now on screen out of their live call.
          if (contactIdRef.current !== endedForContact) return;
          setActiveTab('history');
        }
      };
      loadAndSelectCall();
    }

    prevActiveCallRef.current = { contactId: contact.id, call: activeCallForContact };
  }, [activeCallForContact, contact.id]);

  // When a recording finishes after the call has ended, SignalWire delivers
  // the URL via the /api/webhooks/recording webhook. The socket listener in
  // the transcription effect only fires while the call room is still joined
  // (effectiveCallSid populated). Once the call ends that listener tears
  // down, but the recording URL often arrives a few seconds later.
  //
  // Listen for `recording` and `call_update` events at this higher scope
  // (lifetime = this ContactDetailView mount, not the call room). When
  // either delivers a recording URL for an interaction we currently have
  // in state: either selectedHistoryCall on the call-detail tab, or one
  // of the rows in the history list: patch it in place. No full refetch,
  // no flicker.
  useEffect(() => {
    if (!socket) return;

    // replace: the call's own record (call_update) says which recording it
    // has, e.g. the whole call's in place of a clip that came first.
    const patchInteraction = (sid: string | undefined, recordingUrl: string, replace = false) => {
      if (!sid || !recordingUrl) return;

      setInteractions((prev) =>
        prev.map((it) => {
          const itSid = (it as any).signalwireCallSid
            || (it as any).signalwire_call_sid
            || (it as any).callSid;
          return itSid === sid && (replace || !it.recordingUrl)
            ? { ...it, recordingUrl }
            : it;
        }),
      );

      setSelectedHistoryCall((prev) => {
        if (!prev) return prev;
        const prevSid = (prev as any).signalwireCallSid
          || (prev as any).signalwire_call_sid
          || (prev as any).callSid;
        if (prevSid === sid && (replace || !prev.recordingUrl)) {
          return { ...prev, recordingUrl };
        }
        return prev;
      });
    };

    // A call's Record clips, as the server has them now (call_update).
    const patchClips = (sid: string | undefined, recordingClips: Interaction['recordingClips']) => {
      if (!sid || !recordingClips?.length) return;
      const sidOf = (it: any) => it.signalwireCallSid || it.signalwire_call_sid || it.callSid;
      setInteractions((prev) => prev.map((it) => (sidOf(it) === sid ? { ...it, recordingClips } : it)));
      setSelectedHistoryCall((prev) => (prev && sidOf(prev) === sid ? { ...prev, recordingClips } : prev));
    };

    const handleRecording = (data: { call_sid?: string; recording_url?: string }) => {
      if (data.call_sid && data.recording_url) {
        patchInteraction(data.call_sid, data.recording_url);
      }
    };

    // call_update fires when any call field changes, including recording_url
    // (/api/webhooks/recording emits one). Same patch logic: pull the URL out
    // of the payload if present.
    const handleCallUpdate = (data: { call: any }) => {
      const call = data?.call;
      if (!call) return;
      const sid = call.signalwireCallSid || call.signalwire_call_sid || call.call_sid;
      const url = call.recordingUrl || call.recording_url;
      if (sid && url) patchInteraction(sid, url, true);
      patchClips(sid, call.recordingClips);
    };

    socket.on('recording', handleRecording);
    socket.on('call_update', handleCallUpdate);

    return () => {
      socket.off('recording', handleRecording);
      socket.off('call_update', handleCallUpdate);
    };
  }, [socket]);

  // Close menu when clicking outside
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (moreMenuRef.current && !moreMenuRef.current.contains(event.target as Node)) {
        setShowMoreMenu(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  // Fetch available AI agents on mount
  useEffect(() => {
    api.get('/api/ai/agents')
      .then(res => {
        setAvailableAgents(res.data.agents);
        if (res.data.agents.length > 0) {
          setAiFormData(prev => ({ ...prev, agentType: res.data.agents[0].id }));
        }
      })
      .catch(err => logger.error('Failed to fetch AI agents:', err));
  }, []);

  const handleDeleteContact = async () => {
    if (!confirm(`Delete ${contact.displayName}? This will also delete all call history for this contact.`)) {
      return;
    }

    setIsDeleting(true);
    try {
      await contactsApi.delete(contact.id);
      setShowMoreMenu(false);
      onContactDelete?.(contact.id);
    } catch (error) {
      logger.error('Failed to delete contact:', error);
      alert('Failed to delete contact');
    } finally {
      setIsDeleting(false);
    }
  };

  const loadInteractions = async () => {
    // Same captured-contact convention as loadMoreInteractions below. This is
    // reachable from the socket handlers, not just the contact-change effect:
    // a call ends, this fetch starts, the agent switches contact, and without
    // the guard the previous contact's interaction list overwrites the new
    // one's.
    const cid = contact.id;
    setIsLoadingInteractions(true);
    try {
      const response = await contactsApi.getInteractions(contact.id, 1, INTERACTIONS_PER_PAGE);
      if (contactIdRef.current !== cid) return;
      setInteractions(response.data.interactions);
      setInteractionsTotal(response.data.total);
      setHasMoreInteractions(response.data.page < response.data.pages);
      interactionsPageRef.current = 1;
    } catch (error) {
      logger.error('Failed to load interactions:', error);
    } finally {
      // Guarded like the success path: if A's request settles while B's
      // is still in flight, clearing the flag here drops the spinner and
      // lets A's retained history render under B until B's arrives.
      if (contactIdRef.current === cid) {
        setIsLoadingInteractions(false);
      }
    }
  };

  // Append the next page of older calls. The backend returns newest-first, so
  // each subsequent page walks further back in time. Threaded through the same
  // endpoint so a future sort param drops in here unchanged.
  const loadMoreInteractions = async () => {
    if (isLoadingMoreInteractions) return;
    const cid = contact.id;
    const nextPage = interactionsPageRef.current + 1;
    setIsLoadingMoreInteractions(true);
    try {
      const response = await contactsApi.getInteractions(cid, nextPage, INTERACTIONS_PER_PAGE);
      // Guard against a contact switch mid-flight: never append one contact's
      // page onto another contact's freshly-reset list.
      if (contactIdRef.current !== cid) return;
      setInteractions((prev) => {
        // Dedupe by id in case a real-time insert shifted the offset window.
        const seen = new Set(prev.map((it) => it.id));
        const fresh = response.data.interactions.filter((it) => !seen.has(it.id));
        return [...prev, ...fresh];
      });
      setInteractionsTotal(response.data.total);
      setHasMoreInteractions(response.data.page < response.data.pages);
      interactionsPageRef.current = nextPage;
    } catch (error) {
      logger.error('Failed to load more interactions:', error);
    } finally {
      setIsLoadingMoreInteractions(false);
    }
  };

  const [dialError, setDialError] = useState<string | null>(null);

  const handleCall = async () => {
    setDialError(null);

    // No going Available first: that would put the agent in the queue's pool,
    // and a waiting caller could be offered to them mid-dial. makeCall makes
    // them busy for the call from whatever status they're in.
    try {
      // Pass contact context to the call
      const context = {
        contact_id: contact.id,
        contact_name: contact.displayName,
        account_tier: contact.accountTier,
        is_vip: contact.isVip,
        total_calls: contact.totalCalls,
        company: contact.company,
      };

      logger.debug('[ContactDetail] Initiating call to:', contact.phone);
      setIsAICall(false);
      setTranscription([]);
      const result = await makeCall(contact.phone, context);
      logger.debug('[ContactDetail] Call initiated:', result);
    } catch (error: any) {
      logger.error('[ContactDetail] Failed to initiate call:', error);
      setDialError(error?.message || 'Failed to initiate call');
    }
  };

  const handleSendAI = () => {
    // Pre-fill form fields from contact data
    setAiFormData(prev => ({
      ...prev,
      contactName: contact.displayName || '',
      company: contact.company || '',
      accountTier: contact.accountTier || 'free',
      isVip: contact.isVip || false,
      additionalContext: '',
    }));
    setShowAIForm(true);
    setAiFormError(null);
  };

  const handleSubmitAIForm = async () => {
    setIsSubmittingAI(true);
    setAiFormError(null);
    // The dial outlives this screen: if the agent moves to another contact
    // while it is in flight, its result must not mark that contact as being
    // on an AI call.
    const requestedForContact = contactIdRef.current;

    try {
      const response = await api.post('/api/ai/outbound-call', {
        phone: contact.phone,
        contact_id: contact.id,
        agent_type: aiFormData.agentType,
        context: {
          contact_name: aiFormData.contactName,
          account_tier: aiFormData.accountTier,
          is_vip: aiFormData.isVip,
          company: aiFormData.company || undefined,
          total_calls: contact.totalCalls,
          notes: contact.notes,
          additional_context: aiFormData.additionalContext || undefined,
        }
      });

      if (response.data.success) {
        if (contactIdRef.current !== requestedForContact) return;
        setIsAICall(true);
        setCurrentCallSid(response.data.call_sid);
        setTranscription([]);
        setShowAIForm(false);
      }
    } catch (error: any) {
      logger.error('Failed to send AI agent:', error);
      // Same reasoning as the success branch: the failure belongs to the
      // contact the dial was for, not to whoever is on screen now.
      if (contactIdRef.current === requestedForContact) {
        setAiFormError(error?.response?.data?.error || error?.message || 'Failed to initiate AI call');
      }
    } finally {
      setIsSubmittingAI(false);
    }
  };

  // A backup or an escalated supervisor leaves the call; the handling agent
  // ends it (lib/callControlAccess.hangUpControls).
  const userIsSupervisor = isSupervisory(currentUser?.role);
  const hangUpChoice = hangUpControls(
    callControlAccess(activeCallForContact, currentUser?.id, userIsSupervisor).isHandler,
    userIsSupervisor,
  );

  const handleEndCall = async () => {
    // End the call first (the backend hangs up the caller and records that
    // it was on purpose), then our own leg. In the other order the
    // conference ends under the caller before the backend knows why, and a
    // caller whose agent's line drops goes back to the queue.
    const callId = activeCallForContact?.id
      || activeCallForContact?.signalwire_call_sid
      || (activeCallForContact as any)?.signalwireCallSid;
    const callSid = effectiveCallSid || callId;
    try {
      if (callSid) {
        logger.debug('[ContactDetail] Ending call via API:', callSid);
        await api.post(`/api/calls/${callSid}/end`);
      }
    } catch (error) {
      logger.error('Failed to end call:', error);
    }
    if (activeCall) {
      try {
        await hangup();
      } catch (err) {
        logger.warn('[ContactDetail] hangup() failed (may already be disconnected):', err);
      }
    }
    setTranscription([]);
    setCurrentCallSid(null);
    setIsAICall(false);
    // Reload interactions to show the new call in history
    loadInteractions();
  };

  // Leave without ending the call: only our own line hangs up, and the
  // customer stays with the agent handling them.
  const handleLeaveCall = async () => {
    if (activeCall) {
      try {
        await hangup();
      } catch (err) {
        logger.warn('[ContactDetail] hangup() failed (may already be disconnected):', err);
      }
    }
    setTranscription([]);
    setCurrentCallSid(null);
    setIsAICall(false);
    loadInteractions();
  };

  // Handle taking over an AI call
  const handleTakeOver = async () => {
    const callSid = effectiveCallSid;
    if (!callSid) {
      logger.error('No call SID available for takeover');
      return;
    }

    // Claim the takeover; the call becomes ours, and the caller is moved
    // into its conference, when our line joins (backend call_takeover).
    // Taken from Break or Offline, the wrap-up goes back there.
    const statusAfterCall = agentStatus === 'break' || agentStatus === 'offline' ? agentStatus : undefined;
    let join: { dial_address: string; token: string; conference_name: string; call_id: number; leave_token?: string };
    try {
      logger.debug('[TakeOver] Initiating takeover for call:', callSid);
      join = (await api.post(`/api/calls/${callSid}/takeover`, { client_id: pageClientId() })).data;
      rememberLeaveToken(join.conference_name, Number(currentUser?.id), join.leave_token);
    } catch (error: any) {
      logger.error('Failed to take over call:', error);
      toast.error(error.response?.data?.error || "Couldn't take over the call.");
      return;
    }

    try {
      // Joins like an Answer: the call is then an ordinary one in its
      // conference (End, Hold, Transfer, Backup all apply).
      await acceptCallAssignmentWithData({
        callId: callSid,
        callDbId: join.call_id,
        callerNumber: activeCallForContact?.from_number || '',
        queueId: activeCallForContact?.queue_id || '',
        conferenceName: join.conference_name,
        preparedJoin: { dialAddress: join.dial_address, token: join.token },
        customerInfo: {
          phone: activeCallForContact?.from_number || '',
          name: contact.displayName,
          contactId: contact.id,
        },
        context: (activeCallForContact as any)?.aiContext || {},
        statusAfterCall,
      });
      setIsAICall(false);
      logger.debug('[TakeOver] Dialing in; the call is ours when our line joins');
    } catch (error: any) {
      logger.error('Takeover dial failed:', error);
      // Nothing changed on the call; let someone else take it over.
      // With our token: another tab of ours may be the one joining.
      api.post(`/api/calls/${callSid}/takeover/cancel`, { token: join.token }).catch(() => {});
      toast.error("Couldn't connect you to the call. The AI is still with the caller.");
    }
  };

  // Handle selecting a call from history
  const handleSelectHistoryCall = (interaction: Interaction) => {
    setSelectedHistoryCall(interaction);
    setActiveTab('callDetail');
  };

  // A wrap-up saved on Call Detail goes into the page's copies of the call:
  // otherwise, reopened from the history list, it would show the stale,
  // empty one.
  const patchSelectedCall = (patch: Partial<Interaction>) => {
    const id = selectedHistoryCall?.id;
    if (id == null) return;
    setSelectedHistoryCall((prev) => (prev && prev.id === id ? { ...prev, ...patch } : prev));
    setInteractions((rows) => rows.map((row) => (row.id === id ? { ...row, ...patch } : row)));
  };

  // Handle closing the call detail tab
  const handleCloseCallDetail = () => {
    setSelectedHistoryCall(null);
    setActiveTab('history');
  };

  const formatCallDuration = (seconds: number) => {
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${secs.toString().padStart(2, '0')}`;
  };

  const formatDate = (dateString?: string) => {
    if (!dateString) return 'Never';
    // Server times are UTC without a marker; count calendar days, as the
    // call history's day headers do.
    const at = parseServerTime(dateString);
    if (at == null) return 'Invalid date';
    const days = Math.round((startOfDay(Date.now()) - startOfDay(at)) / 86_400_000);
    if (days <= 0) return 'Today';
    if (days === 1) return 'Yesterday';
    if (days < 7) return `${days} days ago`;
    return new Date(at).toLocaleDateString();
  };

  const formatDuration = (seconds?: number) => {
    if (!seconds) return '--';
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${secs.toString().padStart(2, '0')}`;
  };

  // The caller's name in transcripts: a first name, else a display name that
  // is not just their number.
  const callerName = contact.firstName
    || (/^[+\d\s().-]+$/.test(contact.displayName || '') ? undefined : contact.displayName);

  // Agent Assist rail: beside the whole view while the agent is on a live
  // call with a person, on every tab. Without this contact's call row, the
  // call the agent answered (connectedCustomer). Never the softphone's own
  // leg id, which names no call here (the rail's requests would 404).
  const assistCallSid = effectiveCallSid || answeredCallSid;
  const assistRailVisible =
    !!assistCallSid &&
    callState === 'active' &&
    !showAIControls &&
    (assist.coachPermitted || assist.factbookEnabled);
  // What Assist's tools have opened on this call: tabs in the widget beside
  // the rail, and lines in the rail's log that point at them. The widget
  // folds away with the rail.
  const assistPanels = useAssistPanels(
    assistRailVisible ? assistCallSid : null, assistRailVisible && assist.coachAllowed);
  const [assistCollapsed, setAssistCollapsed] = useState(false);
  const [assistOn, setAssistOn] = useState(false);
  // Preview switch, set from the console: localStorage['assist.layout'] = 'one'.
  const [assistUnified] = useState(() => { try { return localStorage.getItem('assist.layout') === 'one'; } catch { return false; } });
  useEffect(() => {
    onLiveFocusChange?.(assistRailVisible);
    return () => onLiveFocusChange?.(false);
  }, [assistRailVisible, onLiveFocusChange]);


  // The tabs' hint, and word of it for the hints that come after
  // (CallControlPanel's, which wait while it is up).
  const tabsTip = useDemoTip('demo-page-tabs');
  const tabsHintDue = hasAnyActiveCall && activeTab === 'live' && !tabIsPointing
    && (!takeOverTip.shouldShow || !(showAIControls && can('can_listen_ai_calls')))
    && !listenHintDue && !listenUsed;
  const setTabsHintUp = usePageTourStore((s) => s.setTabsHintUp);
  useEffect(() => {
    setTabsHintUp(tabsHintDue && tabsTip.shouldShow);
    return () => setTabsHintUp(false);
  }, [tabsHintDue, tabsTip.shouldShow, setTabsHintUp]);
  return (
    <div className="relative h-full flex bg-canvas">
    <div className="flex-1 min-w-0 h-full flex flex-col">
      {/* Header: contact identity on page bg (Restraint rs-main). No raised
          band: the KPI strip below is the only bordered card. */}
      <div className="px-6 pt-5 pb-4">
        {listHidden && onShowList && (
          <button
            type="button"
            onClick={onShowList}
            className="inline-flex items-center gap-1.5 mb-2.5 text-[12.5px] text-ink-muted hover:text-ink"
          >
            <ArrowLeft className="w-3.5 h-3.5" aria-hidden />
            {listLabel}
          </button>
        )}
        {/* chead: avatar · name/phone · inline actions (rs-chead) */}
        <div className="flex items-center gap-3.5">
          {/* Avatar: 46px rounded square monogram (rs-bigav) */}
          <div className="w-[46px] h-[46px] rounded-xl bg-canvas-elevated border border-rule-strong flex items-center justify-center text-ink text-[17px] font-semibold flex-shrink-0">
            {contact.displayName.split(' ').map((w) => w[0]).filter(Boolean).slice(0, 2).join('').toUpperCase() || '?'}
          </div>

          {/* Name + phone */}
          <div className="min-w-0">
            <div className="flex items-center gap-x-2 gap-y-1 flex-wrap">
              <h2 className="text-[23px] font-semibold text-ink tracking-tight leading-tight truncate">
                {contact.displayName}
              </h2>
              {contact.isVip && (
                <Star className="w-4 h-4 text-status-warning fill-status-warning flex-shrink-0" />
              )}
              {contact.isBlocked && (
                <Chip dot="error"><Ban className="w-2.5 h-2.5" />Blocked</Chip>
              )}
              {/* Tags sit beside the name: on their own row under it they
                  made the header a tall stack with empty space to its right. */}
              {(contact.tags || []).map((tag, index) => (
                <Chip key={index} className="flex-shrink-0">{tag}</Chip>
              ))}
            </div>
            <div className="mono text-[11.5px] text-ink-dim mt-[3px]">{contact.phone}</div>
          </div>

          {/* rs-actions: inline, right-aligned */}
          <div className="ml-auto flex items-center gap-2">
            {hasLiveCallSurface ? (
              <>
                {/* Live duration + cost pill (green=connected, amber=ringing, ✦=AI) */}
                <PillBadge
                  ai={showAIControls}
                  dot={showAIControls ? undefined : callState === 'ringing' || isOnHold ? 'warning' : 'success'}
                  time={
                    isOutboundCallInProgress && callState !== 'active'
                      ? getOutboundCallStatus()
                      : formatCallDuration(shownDuration)
                  }
                  cost={
                    costRates && callState === 'active'
                      ? `~$${(
                          ((activeCallForContact?.duration || callDuration) / 60) *
                          (showAIControls
                            ? (costRates.ai_runtime_per_min || 0) + (costRates.voice_inbound_per_min || 0)
                            : (costRates.voice_inbound_per_min || 0) +
                              (costRates.webrtc_per_min || 0) +
                              2 * (costRates.conference_per_participant_min || 0))
                        ).toFixed(2)}`
                      : undefined
                  }
                />
                {showAIControls && <Chip ai>AI Agent</Chip>}
                {!showAIControls && isOnHold && (
                  <Chip dot="warning" title="The caller hears hold music; your mic and speaker are off for this call">On hold</Chip>
                )}
                {!showAIControls && activeCall && (
                  <Button
                    variant="secondary"
                    onClick={() => (isMuted ? unmute() : mute())}
                    disabled={isOnHold}
                    title={isOnHold ? 'Your mic is off while the call is on hold' : undefined}
                    icon={isMuted ? <MicOff className="w-3.5 h-3.5" /> : <Mic className="w-3.5 h-3.5" />}
                  >
                    {isMuted ? 'Unmute' : 'Mute'}
                  </Button>
                )}
                {showAIControls && can('can_listen_ai_calls') && (
                  <span className="relative inline-flex">
                    <Button
                      variant="secondary"
                      onClick={handleTakeOver}
                      disabled={isInitializing}
                      icon={<Phone className="w-3.5 h-3.5" />}
                    >
                      Take over
                    </Button>
                    <HowItWorks feature="take-over" name="Take over" className="ml-1.5 self-center" />
                    {/* Hosted first visit, after the transcript's hint: what
                        they can do about the call they are watching. */}
                    <DemoTip
                      id="demo-take-over"
                      show={takeOverTip.shouldShow && !tabIsPointing && !listenHintDue && activeTab === 'live'}
                      title="You can step in if you need to"
                      body="The AI can finish this call on its own. Take over is for when you'd rather handle it yourself: the call is transferred to you and the AI drops off."
                      placement="bottom-end"
                      autoAdvanceMs={8000}
                    />
                  </span>
                )}
                {hangUpChoice.leave && (
                  <Button variant="danger" onClick={handleLeaveCall} icon={<PhoneOff className="w-3.5 h-3.5" />}>
                    Leave call
                  </Button>
                )}
                {hangUpChoice.endForEveryone && (
                  <Button
                    variant={hangUpChoice.leave ? 'secondary' : 'danger'}
                    onClick={handleEndCall}
                    icon={<PhoneOff className="w-3.5 h-3.5" />}
                  >
                    {hangUpChoice.leave ? 'End for everyone' : 'End call'}
                  </Button>
                )}
              </>
            ) : (
              <>
                <Button
                  variant="primary"
                  onClick={handleCall}
                  // On a call with another contact: placing a call from here
                  // would add this contact to that conversation (makeCall
                  // dials into the agent's current conference).
                  disabled={isInitializing || demoCallGated || panel.legElsewhere}
                  icon={<Phone className="w-3.5 h-3.5" />}
                  title={
                    panel.legElsewhere
                      ? "You're on a call with another contact. End it before calling."
                      : demoCallGated
                      ? (verifyDone
                          ? 'In the demo, calls go to your own verified number: use "Have the AI call me"'
                          : 'The demo only calls your own phone: use "Link your phone" in the top bar')
                      : undefined
                  }
                >
                  {isInitializing ? 'Connecting…' : 'Call'}
                </Button>
                {/* "Send AI agent" dials the contact in production, but in the
                    demo the backend forces the visitor's own verified number,
                    so it would be misleading here. Hidden in demo; the banner's
                    "Have the AI call me" is the equivalent. */}
                {!demoCallGated && (
                  <Button variant="secondary" onClick={handleSendAI} icon={<Bot className="w-3.5 h-3.5" />}>
                    Send AI agent
                  </Button>
                )}
                {contact.email && (
                  <Button
                    variant="secondary"
                    onClick={() => window.open(`mailto:${contact.email}`)}
                    icon={<Mail className="w-3.5 h-3.5" />}
                  >
                    Email
                  </Button>
                )}
              </>
            )}

            {/* ⋯ overflow: Edit + Delete */}
            <div className="relative" ref={moreMenuRef}>
              <Button
                variant="secondary"
                iconOnly
                onClick={() => setShowMoreMenu(!showMoreMenu)}
                aria-label="More actions"
              >
                <MoreHorizontal className="w-4 h-4" />
              </Button>
              {showMoreMenu && (
                <div className="absolute right-0 mt-1 w-48 panel-raised rounded-md shadow-panel z-50 animate-fade-up overflow-hidden">
                  <button
                    onClick={() => { setShowMoreMenu(false); setIsEditing(true); }}
                    className="w-full flex items-center gap-2 px-3 py-2 text-ink hover:bg-canvas-hover transition-colors text-[13px]"
                  >
                    <Edit2 className="w-4 h-4" />
                    Edit contact
                  </button>
                  <button
                    onClick={handleDeleteContact}
                    disabled={isDeleting}
                    className="w-full flex items-center gap-2 px-3 py-2 text-status-error hover:bg-canvas-hover transition-colors disabled:opacity-50 text-[13px]"
                  >
                    <Trash2 className="w-4 h-4" />
                    {isDeleting ? 'Deleting…' : 'Delete contact'}
                  </button>
                </div>
              )}
            </div>
          </div>
        </div>

        {dialError && (
          <div className="flex items-center gap-2 px-3 py-1 mt-2.5 w-fit bg-status-error-soft border border-status-error/30 rounded text-status-error text-[12px]">
            <span>{dialError}</span>
            <button onClick={() => setDialError(null)} className="ml-1 hover:text-ink">✕</button>
          </div>
        )}

        {/* Active-call secondary controls, in a secondary row: call control
            panel, observer (Listen) and conference participant list. */}
        {hasLiveCallSurface && (
          <>
            <div className="flex items-center gap-2 mt-3 flex-wrap">
              <CallControlPanel
                callId={activeCallForContact?.id || currentCallSid || answeredCallDbId || ''}
                callSid={effectiveCallSid || ''}
                isAICall={showAIControls}
                isHumanCall={!showAIControls}
                isInConference={inThisConference}
                isRecording={isRecording}
                userRole={currentUser?.role}
                call={activeCallForContact}
                onRecordingChange={setIsRecording}
                assistCallSid={assistCallSid}
              />
              {(activeCallForContact?.id || currentCallSid)
                && !panel.showHumanControls
                && activeCallForContact?.assigned_agent_id !== currentUser?.id
                && callCaps.canMonitor && (
                <span className="relative inline-flex">
                  <ObserverControls
                    // One panel per call: reused for another contact's call, the
                    // same panel would stop this call's Listen and claim one on that.
                    key={String(activeCallForContact?.id ?? currentCallSid)}
                    callId={(activeCallForContact?.id ?? currentCallSid) as string | number}
                    callType={showAIControls ? 'ai' : 'human'}
                    // They found it: the hint about it has done its job.
                    onListenStarted={() => { setListenUsed(true); if (listenTip.shouldShow) listenTip.dismiss(); }}
                  />
                  {/* Hosted first visit: the first hint on this page. */}
                  <DemoTip
                    id="demo-listen"
                    show={listenHintDue}
                    title="Hear the call live"
                    body="Listen plays the call in your browser, the caller and the AI both, without either of them knowing you are there."
                    placement="bottom-start"
                    tone="live"
                    autoAdvanceMs={8000}
                  />
                </span>
              )}
            </div>
            {inThisConference && callCaps.isMultiPartyCapable
              && conferenceParticipants.length > 0 && (
              <ConferenceParticipants
                participants={conferenceParticipants}
                className="mt-3"
              />
            )}
          </>
        )}

        {/* Someone else's human-handled call has none of the surface above,
            and it can be listened to from the calls list: without a control
            here, a Listen started on its row would have nothing to carry over
            to and would stop when the row opened this page. */}
        {!hasLiveCallSurface && activeCallForContact?.id != null
          && !panel.showHumanControls
          // Someone is on it, in a conference: a call still waiting in a
          // queue has neither, and Whisper and Barge would be refused.
          // (assigned and answered: an offer not yet accepted has no leg)
          && activeCallForContact.assigned_agent_id != null
          && activeCallForContact.status === 'active'
          && Number(activeCallForContact.assigned_agent_id) !== Number(currentUser?.id)
          && callCaps.canMonitor && callCaps.isMultiPartyCapable && (
          <div className="flex items-center gap-2 mt-3 flex-wrap">
            <ObserverControls
              key={String(activeCallForContact.id)}
              callId={activeCallForContact.id as string | number}
              callType="human"
            />
          </div>
        )}

        {/* Queue Status Banner */}
        {isCallInQueue && (
          <div className={`mt-4 p-3 rounded border ${
            isUrgent
              ? 'bg-canvas-raised border-urgent'
              : queueStatus === 'assigned'
              ? 'bg-info/10 border-info/30'
              : 'bg-canvas-raised border-wait'
          }`}>
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-3">
                <div className={`w-9 h-9 rounded flex items-center justify-center ${
                  isUrgent ? 'bg-canvas-raised border border-urgent' : 'bg-canvas-raised border border-wait'
                }`}>
                  <Users className={`w-4 h-4 ${isUrgent ? 'text-urgent-soft' : 'text-wait-soft'}`} />
                </div>
                <div>
                  <div className="flex items-center gap-2">
                    <span className={`font-medium text-[13px] ${isUrgent ? 'text-urgent-soft' : queueStatus === 'assigned' ? 'text-info-soft' : 'text-wait-soft'}`}>
                      {isUrgent ? 'Urgent · ' : ''}
                      {queueStatus === 'assigned' ? 'Assigned to you' : 'In queue'}
                    </span>
                    {activeCallForContact?.queue_id && (
                      <span className="chip chip-muted">{activeCallForContact.queue_id}</span>
                    )}
                  </div>
                  <div className="flex items-center gap-3 text-[12px] text-ink-dim mt-0.5">
                    {waitTime !== undefined && waitTime > 0 && (
                      <span className="flex items-center gap-1">
                        <Clock className="w-3 h-3" />
                        <span className="mono">Waiting {formatWaitTime(waitTime)}</span>
                      </span>
                    )}
                  </div>
                </div>
              </div>
              <button
                onClick={handleTakeQueuedCall}
                disabled={isTakingCall || !isClientReady}
                className="btn-primary"
              >
                <PhoneCall className="w-3.5 h-3.5" />
                {isTakingCall ? 'Connecting…' : 'Take call'}
              </button>
            </div>
            {takeCallError && (
              <div className="mt-2 p-2 bg-canvas-raised border border-urgent rounded text-urgent-soft text-[12px] flex items-center gap-2">
                <AlertCircle className="w-3.5 h-3.5" />
                {takeCallError}
              </div>
            )}
          </div>
        )}

        {/* Pending callback banner */}
        <PendingCallbackBanner contactId={contact.id} />

        {callError && (
          <div className="mt-2 p-2 bg-canvas-raised border border-urgent rounded text-urgent-soft text-[12px] flex items-center gap-2">
            <AlertCircle className="w-3.5 h-3.5" />
            {callError}
          </div>
        )}

        {/* AI Agent Configuration Form */}
        {showAIForm && !hasAnyActiveCall && (
          <div className="mt-4 p-4 bg-canvas-raised border border-ai rounded">
            <div className="flex items-center justify-between mb-3">
              <div className="flex items-center gap-2">
                <Bot className="w-3.5 h-3.5 text-ai-soft" />
                <span className="kicker text-ai">Dispatch AI agent</span>
              </div>
              <button
                onClick={() => setShowAIForm(false)}
                className="btn-ghost !p-1"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>

            <div className="mb-3">
              <label className="block kicker mb-1">Agent</label>
              <select
                value={aiFormData.agentType}
                onChange={(e) => setAiFormData({ ...aiFormData, agentType: e.target.value })}
                className="input"
              >
                {availableAgents.map(agent => (
                  <option key={agent.id} value={agent.id}>{agent.name}</option>
                ))}
              </select>
              {availableAgents.find(a => a.id === aiFormData.agentType)?.description && (
                <p className="text-[11.5px] text-ink-dim mt-1">
                  {availableAgents.find(a => a.id === aiFormData.agentType)?.description}
                </p>
              )}
            </div>

            <div className="mb-3">
              <label className="block kicker mb-2">Context sent to AI</label>
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <label className="block text-[10.5px] text-ink-dim mb-1 uppercase tracking-wider">Name</label>
                  <input type="text" className="input !py-1.5"
                    value={aiFormData.contactName}
                    onChange={(e) => setAiFormData({ ...aiFormData, contactName: e.target.value })} />
                </div>
                <div>
                  <label className="block text-[10.5px] text-ink-dim mb-1 uppercase tracking-wider">Company</label>
                  <input type="text" className="input !py-1.5"
                    value={aiFormData.company}
                    onChange={(e) => setAiFormData({ ...aiFormData, company: e.target.value })} />
                </div>
                <div>
                  <label className="block text-[10.5px] text-ink-dim mb-1 uppercase tracking-wider">Tier</label>
                  <select
                    value={aiFormData.accountTier}
                    onChange={(e) => setAiFormData({ ...aiFormData, accountTier: e.target.value })}
                    className="input !py-1.5"
                  >
                    <option value="prospect">Prospect</option>
                    <option value="free">Free</option>
                    <option value="pro">Pro</option>
                    <option value="enterprise">Enterprise</option>
                  </select>
                </div>
                <div className="flex items-end pb-1">
                  <label className="flex items-center gap-2 cursor-pointer text-[13px]">
                    <input type="checkbox" className="w-3.5 h-3.5 rounded-sm accent-sw-fuchsia"
                      checked={aiFormData.isVip}
                      onChange={(e) => setAiFormData({ ...aiFormData, isVip: e.target.checked })} />
                    <span className={aiFormData.isVip ? 'text-wait-soft' : 'text-ink-muted'}>
                      <Star className="w-3 h-3 inline mr-1" />VIP
                    </span>
                  </label>
                </div>
              </div>
            </div>

            <div className="mb-3">
              <label className="block kicker mb-1">Additional context (optional)</label>
              <textarea
                value={aiFormData.additionalContext}
                onChange={(e) => setAiFormData({ ...aiFormData, additionalContext: e.target.value })}
                placeholder="e.g., Follow up on previous quote, ask about renewal..."
                className="input resize-none"
                rows={2}
              />
            </div>

            {aiFormError && (
              <div className="mb-3 p-2 bg-canvas-raised border border-urgent rounded text-urgent-soft text-[11.5px] flex items-center gap-2">
                <AlertCircle className="w-3 h-3" />
                {aiFormError}
              </div>
            )}

            <div className="flex gap-2">
              <button
                onClick={handleSubmitAIForm}
                disabled={isSubmittingAI}
                className="btn-secondary !border-ai !text-ai-soft hover:!bg-canvas-hover"
              >
                {isSubmittingAI ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Bot className="w-3.5 h-3.5" />}
                {isSubmittingAI ? 'Sending…' : 'Send agent'}
              </button>
              <button onClick={() => setShowAIForm(false)} className="btn-ghost">Cancel</button>
            </div>
          </div>
        )}

        {/* KPI strip: bordered card, 5 equal divider-separated cells (Restraint).
            Each cell keeps the HeroStat parts (kicker, value, tone), with
            tone-aware sentiment coloring (live/urgent/default). */}
        {hasAnyActiveCall ? (
          /* During a live/AI call the KPIs collapse to a quiet one-line statline
             (rc-statline) so the live transcript / coach surface dominates. */
          <div className="mt-[18px] flex items-center gap-6 flex-wrap text-[12px] text-ink-dim">
            <span>Total calls <b className="mono font-medium text-ink ml-0.5">{contact.totalCalls}</b></span>
            <span>
              Avg sentiment{' '}
              <b className={`mono font-medium ml-0.5 ${
                contact.averageSentiment != null
                  ? contact.averageSentiment > 0.3 ? 'text-status-success'
                    : contact.averageSentiment < -0.3 ? 'text-status-error' : 'text-ink'
                  : 'text-ink'
              }`}>
                {contact.averageSentiment != null ? (contact.averageSentiment > 0 ? '+' : '') + contact.averageSentiment.toFixed(1) : '—'}
              </b>
            </span>
            <span>Tier <b className="font-medium text-ink capitalize ml-0.5">{contact.accountTier}</b></span>
            <span>Last contact <b className="mono font-medium text-ink ml-0.5">{formatDate(contact.lastInteractionAt)}</b></span>
          </div>
        ) : (
          <div className="mt-[18px] grid grid-cols-5 border border-rule rounded-lg bg-canvas-raised overflow-hidden">
            <div className="px-4 py-3 border-r border-rule">
              <HeroStat kicker="Total calls" value={String(contact.totalCalls)} />
            </div>
            <div className="px-4 py-3 border-r border-rule">
              <HeroStat
                kicker="Avg sentiment"
                value={contact.averageSentiment != null ? (contact.averageSentiment > 0 ? '+' : '') + contact.averageSentiment.toFixed(1) : '—'}
                tone={
                  contact.averageSentiment != null
                    ? contact.averageSentiment > 0.3 ? 'live'
                      : contact.averageSentiment < -0.3 ? 'urgent'
                      : 'default'
                    : 'default'
                }
              />
            </div>
            <div className="px-4 py-3 border-r border-rule">
              <HeroStat kicker="Tier" value={contact.accountTier} isTier />
            </div>
            <div className="px-4 py-3 border-r border-rule">
              <HeroStat
                kicker="Open tickets"
                value={String(
                  (contact as any).openTickets
                    ?? contact.customFields?.openTickets
                    ?? contact.customFields?.open_tickets
                    ?? '—',
                )}
              />
            </div>
            <div className="px-4 py-3">
              <HeroStat kicker="Last contact" value={formatDate(contact.lastInteractionAt)} isSmall />
            </div>
          </div>
        )}
      </div>

      {/* Tabs: Restraint underline subtabs (active = fuchsia underline). Live
          and Call Detail render conditionally; AI-handled live call carries the
          turquoise ✦ signal in its label rather than a colored underline. */}
      <div className="relative px-5 pt-1">
        {/* Hosted first visit, last of the page's hints: the other tabs.
            Above them: below, it would sit on the controls of the live tab. */}
        <span className="absolute top-1 z-30 h-0 w-0" style={{ left: tabLefts.notes }}>
          <DemoTip
            id="demo-page-tabs"
            show={tabsHintDue}
            title="More on this caller"
            body="Notes are what your team has written about this person. Details is their contact record."
            placement="top-start"
            autoAdvanceMs={8000}
          />
        </span>
        {/* Hosted first visit: the call has just ended and the page has
            turned to Call History, which is the moment to say what it is. */}
        <span className="absolute top-9 z-30 h-0 w-0" style={{ left: tabLefts.history }}>
          <DemoTip
            id="demo-call-wrapup"
            show={callWasLive && !hasAnyActiveCall && activeTab === 'history'}
            title="That call is saved here"
            body="Every call with this person is kept in Call History. Select one to open it and read back its transcript and summary."
            placement="bottom-start"
            tone="live"
            autoAdvanceMs={10000}
          />
        </span>
        <Tabs
          value={activeTab}
          onChange={(v) => setActiveTab(v)}
          tabs={[
            ...(hasAnyActiveCall
              ? [{
                  value: 'live' as const,
                  label: (
                    <span className={`inline-flex items-center gap-1.5 ${showAIControls ? 'text-ai' : ''}`}>
                      {showAIControls ? (
                        <><span aria-hidden>{AI_GLYPH}</span>AI Call</>
                      ) : isOutboundCallInProgress && callState !== 'active' ? (
                        getOutboundCallStatus()
                      ) : (
                        <><StatusDot status="success" size="chip" />Live Call</>
                      )}
                    </span>
                  ),
                } as TabItem<typeof activeTab>]
              : []),
            { value: 'history' as const, label: <span ref={historyTabRef}>Call History</span> },
            ...(selectedHistoryCall
              ? [{
                  value: 'callDetail' as const,
                  label: 'Call Detail',
                  onClose: handleCloseCallDetail,
                } as TabItem<typeof activeTab>]
              : []),
            { value: 'notes' as const, label: <span ref={notesTabRef}>Notes</span> },
            { value: 'details' as const, label: 'Details' },
          ]}
        />
      </div>

      {/* Tab Content */}
      <div className="flex-1 min-h-0 overflow-y-auto">
        {activeTab === 'live' && hasAnyActiveCall && (
          <LiveCallTab
            transcription={transcription}
            isAICall={showAIControls}
            callSid={effectiveCallSid || answeredCallSid}
            callDuration={shownDuration}
            callState={callState}
            isOutboundCallInProgress={isOutboundCallInProgress}
            aiContext={connectedCustomer?.aiContext || (activeCallForContact as any)?.aiContext}
            sentiment={liveSentiment}
            canSteerAI={can('can_listen_ai_calls')}
            holdHints={listenHintDue}
            needsTranslation={(activeCallForContact as any)?.needs_translation}
            callerLanguage={(activeCallForContact as any)?.caller_language}
            callerName={callerName}
            aiAgentName={(activeCallForContact as any)?.aiAgentName || (activeCallForContact as any)?.ai_agent_name}
            selfSince={
              // Set by every dial and answer of the agent's own leg (queue
              // accepts included) and cleared when that leg ends; only while
              // the agent is on this call.
              ownLegStartedAt != null
                && callState === 'active'
                && activeCallForContact?.assigned_agent_id === currentUser?.id
                ? ownLegStartedAt
                : null
            }
          />
        )}
        {activeTab === 'history' && (
          <InteractionHistory
            interactions={interactions}
            total={interactionsTotal}
            isLoading={isLoadingInteractions}
            hasMore={hasMoreInteractions}
            isLoadingMore={isLoadingMoreInteractions}
            onLoadMore={loadMoreInteractions}
            formatDuration={formatDuration}
            onSelectCall={handleSelectHistoryCall}
          />
        )}
        {activeTab === 'callDetail' && selectedHistoryCall && (
          <CallDetailTab
            interaction={selectedHistoryCall}
            callerName={callerName}
            formatDate={formatDate}
            formatDuration={formatDuration}
            onInteractionPatch={patchSelectedCall}
          />
        )}
        {activeTab === 'notes' && (
          <NotesTab contact={contact} onUpdate={onContactUpdate} />
        )}
        {activeTab === 'details' && (
          <DetailsTab
            contact={contact}
            callerLanguage={
              (interactions[0]?.aiContext as any)?.caller_language ||
              (interactions[0]?.aiContext as any)?.caller_id_language ||
              (interactions[0] as any)?.caller_language ||
              undefined
            }
          />
        )}
      </div>

      {/* Edit Modal */}
      {isEditing && (
        <EditContactModal
          contact={contact}
          onClose={() => setIsEditing(false)}
          onSave={onContactUpdate}
        />
      )}
    </div>
    {assistRailVisible && (
      <AssistRail
        callSid={assistCallSid!} panels={assistPanels}
        onCollapsedChange={setAssistCollapsed} onAttachedChange={setAssistOn}
        unified={assistUnified}
      />
    )}
    {assistRailVisible && !assistCollapsed && !assistUnified && <AssistWidget panels={assistPanels} waiting={assistOn} />}
    </div>
  );
}

function HeroStat({
  kicker,
  value,
  tone = 'default',
  isTier,
  isSmall,
}: {
  kicker: string;
  value: string;
  tone?: 'default' | 'live' | 'urgent';
  isTier?: boolean;
  isSmall?: boolean;
}) {
  // Restraint rs-kpis: sentence-case 11px label over a calm mono 17px value;
  // color only marks sentiment deviation (success/error), Tier reads as a word.
  void isSmall;
  const color = tone === 'live' ? 'text-status-success' : tone === 'urgent' ? 'text-status-error' : 'text-ink';
  return (
    <div className="flex flex-col gap-[3px]">
      <span className="text-[11px] font-medium text-ink-dim">{kicker}</span>
      {isTier ? (
        <span className={`text-[17px] font-semibold capitalize leading-none ${color}`}>{value}</span>
      ) : (
        <span className={`mono text-[17px] font-medium leading-none tabular-nums ${color}`}>{value}</span>
      )}
    </div>
  );
}

const LIVE_STATUSES = new Set([
  'initiated', 'ringing', 'queued', 'assigned', 'active', 'ai_active', 'in_progress', 'in-progress', 'answered',
]);

/** Only what deviates from a normal call; a healthy call shows nothing. */
function historySignals(interaction: Interaction, aiOutcome?: string): Array<{ label: string; status: RestraintStatus }> {
  const signals: Array<{ label: string; status: RestraintStatus }> = [];
  const status = interaction.status || '';
  if (status === 'abandoned' || status === 'failed' || aiOutcome === 'abandoned') {
    signals.push({ label: status === 'failed' ? 'Failed' : 'Abandoned', status: 'error' });
  } else if (status === 'missed' || status === 'no_answer' || status === 'no-answer' || status === 'busy') {
    signals.push({ label: status === 'busy' ? 'Busy' : 'Missed', status: 'warning' });
  } else if (LIVE_STATUSES.has(status)) {
    signals.push({ label: 'Live now', status: 'success' });
  }
  if (interaction.sentimentScore != null && interaction.sentimentScore < -0.3) {
    signals.push({ label: 'Negative sentiment', status: 'warning' });
  }
  return signals;
}

/** Who handled the call. The backend builds it; legs are the fallback. */
function historyRoute(interaction: Interaction): RouteStep[] {
  if (interaction.route && interaction.route.length > 0) {
    const named = interaction.route.map((step) => (
      step.kind === 'ai' ? { ...step, name: shortAgentName(step.name) } : step
    ));
    return named.filter((step, i) => i === 0 || step.kind !== named[i - 1].kind || step.name !== named[i - 1].name);
  }
  const legs = interaction.legs || [];
  if (legs.length > 0) {
    return legs.map((leg: CallLeg): RouteStep => (
      leg.legType === 'ai_agent'
        ? { kind: 'ai', name: shortAgentName(leg.aiAgentName || 'AI') }
        : { kind: 'agent', name: leg.userName || 'Agent' }
    ));
  }
  if (interaction.handlerType === 'ai') return [{ kind: 'ai', name: shortAgentName(interaction.aiAgentName || 'AI') }];
  return [];
}

const startOfDay = (ms: number) => {
  const d = new Date(ms);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
};

function dayLabel(dayStart: number): string {
  const days = Math.round((startOfDay(Date.now()) - dayStart) / 86_400_000);
  if (days === 0) return 'Today';
  if (days === 1) return 'Yesterday';
  const d = new Date(dayStart);
  return d.toLocaleDateString(undefined, {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    ...(d.getFullYear() !== new Date().getFullYear() ? { year: 'numeric' as const } : {}),
  });
}

function InteractionHistory({
  interactions,
  total,
  isLoading,
  hasMore,
  isLoadingMore,
  onLoadMore,
  formatDuration,
  onSelectCall,
}: {
  interactions: Interaction[];
  total: number;
  isLoading: boolean;
  hasMore: boolean;
  isLoadingMore: boolean;
  onLoadMore: () => void;
  formatDuration: (seconds?: number) => string;
  onSelectCall: (interaction: Interaction) => void;
}) {
  if (isLoading) {
    return (
      <div className="p-8 text-center text-ink-dim">
        <Loader2 className="w-5 h-5 mx-auto mb-2 animate-spin" />
        <span className="text-[12px]">Loading history…</span>
      </div>
    );
  }

  if (interactions.length === 0) {
    return (
      <div className="p-10 text-center">
        <Clock className="w-5 h-5 mx-auto mb-3 text-ink-faint" />
        <p className="font-display text-[20px] text-ink-muted mb-1">No history yet</p>
        <p className="text-[12px] text-ink-dim">Calls with this contact will show up here.</p>
      </div>
    );
  }

  // Newest first, grouped by the local day the call started (server times
  // are UTC without a marker; parseServerTime reads them as such).
  const groups: Array<{ day: number; items: Array<{ interaction: Interaction; at: number | null }> }> = [];
  for (const interaction of interactions) {
    const at = parseServerTime(interaction.createdAt);
    const day = at == null ? 0 : startOfDay(at);
    const last = groups[groups.length - 1];
    if (last && last.day === day) last.items.push({ interaction, at });
    else groups.push({ day, items: [{ interaction, at }] });
  }

  return (
    <div className="px-6 pt-1 pb-2">
      {groups.map((group, groupIndex) => {
        // The oldest loaded day may continue past the loaded page.
        const countIsComplete = !hasMore || groupIndex < groups.length - 1;
        return (
          <section key={`${group.day}-${groupIndex}`}>
            <h4 className="flex items-baseline gap-2 pt-4 pb-1.5 text-[12px] text-ink-muted">
              <span className="font-medium">{group.day ? dayLabel(group.day) : 'Earlier'}</span>
              {countIsComplete && (
                <span>{group.items.length} {group.items.length === 1 ? 'call' : 'calls'}</span>
              )}
            </h4>
            <div className="flex flex-col gap-0.5">
              {group.items.map(({ interaction, at }) => {
                const { headline, detail, outcome } = summaryLines(interaction.summary);
                const status = interaction.status || '';
                const missed = interaction.direction === 'inbound'
                  && ['missed', 'no_answer', 'no-answer', 'busy', 'abandoned', 'failed'].includes(status);
                const rawCost = interaction.estimatedCost;
                const cost = rawCost != null
                  ? `$${Number(rawCost) < 0.1 ? Number(rawCost).toFixed(3) : Number(rawCost).toFixed(2)}`
                  : undefined;
                return (
                  <CallHistoryRow
                    key={interaction.id}
                    direction={interaction.direction === 'inbound' ? 'inbound' : 'outbound'}
                    missed={missed}
                    headline={headline}
                    route={historyRoute(interaction)}
                    signals={historySignals(interaction, outcome)}
                    time={at == null ? undefined : new Date(at).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}
                    duration={interaction.duration ? formatDuration(interaction.duration) : undefined}
                    cost={cost}
                    detail={detail}
                    onClick={() => onSelectCall(interaction)}
                  />
                );
              })}
            </div>
          </section>
        );
      })}

      {/* Load-more footer: paginated call history. Only shown when the loaded
          window doesn't yet cover every call for this contact. */}
      {hasMore && (
        <div className="flex flex-col items-center gap-1.5 py-4">
          <button
            type="button"
            onClick={onLoadMore}
            disabled={isLoadingMore}
            className="inline-flex items-center gap-2 rounded-lg border border-rule bg-canvas-raised px-4 py-2 text-[12px] font-medium text-ink-muted hover:bg-canvas-hover hover:text-ink transition-colors disabled:opacity-60 disabled:cursor-default"
          >
            {isLoadingMore ? (
              <>
                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                Loading…
              </>
            ) : (
              'Load older calls'
            )}
          </button>
          {total > 0 && (
            <span className="text-[11px] text-ink-dim mono">
              Showing {interactions.length} of {total}
            </span>
          )}
        </div>
      )}
    </div>
  );
}

function NotesTab({
  contact,
  onUpdate,
}: {
  contact: Contact;
  onUpdate: (contact: Contact) => void;
}) {
  const [notes, setNotes] = useState(contact.notes || '');
  const [isSaving, setIsSaving] = useState(false);

  const handleSave = async () => {
    setIsSaving(true);
    try {
      const response = await contactsApi.update(contact.id, { notes });
      onUpdate(response.data);
    } catch (error) {
      logger.error('Failed to save notes:', error);
    } finally {
      setIsSaving(false);
    }
  };

  return (
    <div className="p-5">
      <div className="kicker mb-2">Notes</div>
      <textarea
        value={notes}
        onChange={(e) => setNotes(e.target.value)}
        placeholder="What should the next person who talks to this contact know?"
        className="input h-56 resize-none leading-relaxed"
      />
      <div className="flex justify-end mt-3">
        <button
          onClick={handleSave}
          disabled={isSaving || notes === (contact.notes || '')}
          className="btn-primary"
        >
          {isSaving ? 'Saving…' : 'Save notes'}
        </button>
      </div>
    </div>
  );
}

function DetailsTab({ contact, callerLanguage }: { contact: Contact; callerLanguage?: string }) {
  return (
    <div className="p-5">
      <div className="kicker mb-3">Details</div>
      <div className="panel rounded-md">
        <DetailRow label="First name"    value={contact.firstName} />
        <DetailRow label="Last name"     value={contact.lastName} />
        <DetailRow label="Display name"  value={contact.displayName} />
        <DetailRow label="Phone"         value={contact.phone} mono />
        <DetailRow label="Email"         value={contact.email} />
        <DetailRow label="Company"       value={contact.company} />
        <DetailRow label="Job title"     value={contact.jobTitle} />
        <DetailRow label="Account tier"  value={contact.accountTier} />
        <DetailRow label="Status"        value={contact.accountStatus} />
        <DetailRow label="Caller language" value={callerLanguage} />
        <DetailRow label="External ID"   value={contact.externalId} mono />
        <DetailRow label="VIP"           value={contact.isVip ? 'Yes' : 'No'} />
        <DetailRow label="Blocked"       value={contact.isBlocked ? 'Yes' : 'No'} />
        <DetailRow label="Created"       value={new Date(contact.createdAt).toLocaleString()} mono />
        <DetailRow label="Updated"       value={new Date(contact.updatedAt).toLocaleString()} mono />
      </div>

      {contact.customFields && Object.keys(contact.customFields).length > 0 && (
        <div className="mt-6">
          <div className="kicker mb-3">Custom fields</div>
          <div className="panel rounded-md">
            {Object.entries(contact.customFields).map(([key, value]) => (
              <DetailRow key={key} label={key} value={String(value)} />
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

function DetailRow({ label, value, mono }: { label: string; value?: string; mono?: boolean }) {
  return (
    <div className="flex items-center px-3 py-2.5 border-b border-rule last:border-b-0 text-[13px]">
      <span className="w-36 text-ink-dim text-[11.5px] uppercase tracking-wider">{label}</span>
      <span className={`${mono ? 'mono' : ''} ${value ? 'text-ink' : 'text-ink-faint'}`}>
        {value || '—'}
      </span>
    </div>
  );
}

function EditContactModal({
  contact,
  onClose,
  onSave,
}: {
  contact: Contact;
  onClose: () => void;
  onSave: (contact: Contact) => void;
}) {
  const [formData, setFormData] = useState({
    firstName: contact.firstName || '',
    lastName: contact.lastName || '',
    displayName: contact.displayName,
    phone: contact.phone,
    email: contact.email || '',
    company: contact.company || '',
    jobTitle: contact.jobTitle || '',
    accountTier: contact.accountTier,
    isVip: contact.isVip,
    isBlocked: contact.isBlocked,
  });
  const [isSaving, setIsSaving] = useState(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setIsSaving(true);
    try {
      const response = await contactsApi.update(contact.id, formData);
      onSave(response.data);
      onClose();
    } catch (error) {
      logger.error('Failed to update contact:', error);
    } finally {
      setIsSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/70 backdrop-blur-sm flex items-center justify-center z-50 animate-fade-in">
      <div className="panel-raised rounded-md shadow-panel p-6 w-full max-w-lg mx-4 max-h-[calc(var(--app-vh,1vh)*90)] overflow-y-auto">
        <div className="mb-5">
          <div className="kicker mb-1">Edit</div>
          <h2 className="font-display text-[26px] text-ink leading-none">Contact</h2>
        </div>

        <form onSubmit={handleSubmit} className="space-y-3.5">
          <div className="grid grid-cols-2 gap-3">
            <ModalField label="First name">
              <input type="text" className="input"
                value={formData.firstName}
                onChange={(e) => setFormData({ ...formData, firstName: e.target.value })} />
            </ModalField>
            <ModalField label="Last name">
              <input type="text" className="input"
                value={formData.lastName}
                onChange={(e) => setFormData({ ...formData, lastName: e.target.value })} />
            </ModalField>
          </div>

          <ModalField label="Display name" required>
            <input type="text" className="input" required
              value={formData.displayName}
              onChange={(e) => setFormData({ ...formData, displayName: e.target.value })} />
          </ModalField>

          <ModalField label="Phone" required>
            <input type="tel" className="input mono" required
              value={formData.phone}
              onChange={(e) => setFormData({ ...formData, phone: e.target.value })} />
          </ModalField>

          <ModalField label="Email">
            <input type="email" className="input"
              value={formData.email}
              onChange={(e) => setFormData({ ...formData, email: e.target.value })} />
          </ModalField>

          <div className="grid grid-cols-2 gap-3">
            <ModalField label="Company">
              <input type="text" className="input"
                value={formData.company}
                onChange={(e) => setFormData({ ...formData, company: e.target.value })} />
            </ModalField>
            <ModalField label="Job title">
              <input type="text" className="input"
                value={formData.jobTitle}
                onChange={(e) => setFormData({ ...formData, jobTitle: e.target.value })} />
            </ModalField>
          </div>

          <ModalField label="Account tier">
            <select className="input"
              value={formData.accountTier}
              onChange={(e) => setFormData({ ...formData, accountTier: e.target.value as any })}>
              <option value="prospect">Prospect</option>
              <option value="free">Free</option>
              <option value="pro">Pro</option>
              <option value="enterprise">Enterprise</option>
            </select>
          </ModalField>

          <div className="flex items-center gap-6 pt-1">
            <label className="flex items-center gap-2 cursor-pointer text-[13px]">
              <input type="checkbox" className="w-3.5 h-3.5 rounded-sm accent-sw-fuchsia"
                checked={formData.isVip}
                onChange={(e) => setFormData({ ...formData, isVip: e.target.checked })} />
              <span className="text-ink">VIP customer</span>
            </label>
            <label className="flex items-center gap-2 cursor-pointer text-[13px]">
              <input type="checkbox" className="w-3.5 h-3.5 rounded-sm accent-urgent"
                checked={formData.isBlocked}
                onChange={(e) => setFormData({ ...formData, isBlocked: e.target.checked })} />
              <span className="text-ink">Blocked</span>
            </label>
          </div>

          <div className="flex justify-end gap-2 pt-4 border-t border-rule">
            <button type="button" onClick={onClose} className="btn-ghost">Cancel</button>
            <button type="submit" disabled={isSaving} className="btn-primary">
              {isSaving ? 'Saving…' : 'Save changes'}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

function ModalField({ label, required, children }: { label: string; required?: boolean; children: React.ReactNode }) {
  return (
    <label className="block">
      <span className="block kicker mb-1">
        {label}{required && <span className="text-signal-soft ml-0.5">*</span>}
      </span>
      {children}
    </label>
  );
}

export default ContactDetailView;

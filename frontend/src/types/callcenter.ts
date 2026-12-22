export type AgentStatus = 'available' | 'busy' | 'after-call' | 'break' | 'offline';

// Contact types
export type AccountTier = 'prospect' | 'free' | 'pro' | 'enterprise';
export type AccountStatus = 'active' | 'churned' | 'prospect';

export interface Contact {
  id: number;
  firstName?: string;
  lastName?: string;
  displayName: string;
  phone: string;
  email?: string;
  avatarUrl?: string;
  company?: string;
  jobTitle?: string;
  accountTier: AccountTier;
  accountStatus: AccountStatus;
  externalId?: string;
  isVip: boolean;
  isBlocked: boolean;
  tags: string[];
  notes?: string;
  customFields: Record<string, any>;
  totalCalls: number;
  lastInteractionAt?: string;
  averageSentiment?: number;
  /** Rolling caller-memory digest: newest-first terminal calls,
   *  {ended_at, reason, summary, disposition, handler, ai_agent}. */
  interactionDigest?: Array<{
    call_id?: number;
    ended_at?: string;
    channel?: string;
    direction?: string;
    handler?: string;
    ai_agent?: string;
    reason?: string;
    disposition?: string;
    summary?: string;
  }>;
  createdAt: string;
  updatedAt: string;
}

export interface ContactMinimal {
  id: number;
  displayName: string;
  phone: string;
  company?: string;
  accountTier: AccountTier;
  isVip: boolean;
  totalCalls: number;
  lastInteractionAt?: string;
}

export interface CallLeg {
  id: number;
  callId: number;
  userId?: number;
  legType: 'ai_agent' | 'human_agent' | 'transfer';
  legNumber: number;
  aiAgentName?: string;
  userName?: string;
  status: 'connecting' | 'active' | 'completed';
  startedAt: string;
  endedAt?: string;
  duration?: number;
  transitionReason?: string;
  summary?: string;
  // Conference tracking
  conferenceId?: number;
  conferenceName?: string;
}

// Conference types for conference-based routing
export type ConferenceType = 'agent' | 'ai' | 'hold' | 'interaction';
export type ParticipantType = 'customer' | 'agent' | 'backup' | 'ai' | 'supervisor';
export type ParticipantStatus = 'joining' | 'active' | 'left' | 'muted';

export interface Conference {
  id: number;
  conferenceName: string;
  conferenceType: ConferenceType;
  ownerUserId?: number;
  ownerAiAgent?: string;
  queueId?: string;
  status: 'active' | 'ended';
  createdAt: string;
  endedAt?: string;
  participants?: ConferenceParticipant[];
}

export interface ConferenceParticipant {
  id: number;
  conferenceId: number;
  callId?: number;
  participantType: ParticipantType;
  participantId: string;
  /** The caller's number, or the agent's / supervisor's name. */
  displayName?: string | null;
  callSid?: string;
  direction?: 'inbound' | 'outbound';  // For reporting/debugging
  status: ParticipantStatus;
  joinedAt: string;
  leftAt?: string;
  duration?: number;
  isMuted: boolean;
  isDeaf: boolean;
}

export interface Interaction {
  id: number;
  contactId?: number;
  userId: number;
  signalwireCallSid: string;
  fromNumber?: string;
  destination: string;
  destinationType: string;
  direction: 'inbound' | 'outbound';
  handlerType: 'human' | 'ai';
  aiAgentName?: string;
  status: string;
  transcriptionActive: boolean;
  recordingUrl?: string;
  /** Clips from the Record button, besides the call's recording. */
  recordingClips?: { url: string; at?: string }[];
  summary?: string;
  duration?: number;
  sentimentScore?: number;
  aiContext: Record<string, any>;
  createdAt: string;
  answeredAt?: string;
  endedAt?: string;
  contact?: ContactMinimal;
  legs?: CallLeg[];  // Call legs for tracking handler transitions
  /** Who handled the call, in order (GET /api/contacts/:id/interactions). */
  route?: Array<{ kind: 'ai' | 'queue' | 'agent'; name: string }>;
  estimatedCost?: number | null;
  // Wrap-up: set by the human agent post-call.
  dispositionCode?: string | null;
  agentNotes?: string | null;
  wrappedUpAt?: string | null;
  // Provenance of the wrap-up values: 'ai' when auto-filled from the post-prompt
  // report, 'agent' once a human edits. Drives the "Captured by AI" badge.
  wrapUpSource?: 'ai' | 'agent' | null;
  // Technical ending classification (how the call ended): deterministic,
  // distinct from dispositionCode (business outcome). See Call.compute_end_reason.
  endReason?: string | null;
}

export interface ContactsListResponse {
  contacts: ContactMinimal[];
  total: number;
  page: number;
  pages: number;
  hasNext: boolean;
  hasPrev: boolean;
}

export interface InteractionsListResponse {
  interactions: Interaction[];
  total: number;
  page: number;
  pages: number;
}

export type QueueSeverity = 'normal' | 'warning' | 'critical';
export type QueueTrend = 'increasing' | 'decreasing' | 'stable';
export type CallPriority = 'low' | 'medium' | 'high' | 'urgent';
export type Sentiment = 'very_negative' | 'negative' | 'neutral' | 'positive' | 'very_positive';

export interface Agent {
  id: string;
  name: string;
  email: string;
  status: AgentStatus;
  avatar?: string;
  skills?: string[];
  currentCall?: string;
  queues: string[];
}

export interface Queue {
  id: string;
  name: string;
  waiting: number;
  avgWait: number; // in seconds
  longest: number; // in seconds
  severity: QueueSeverity;
  trend: QueueTrend;
  slaCompliance: number; // percentage
  waitingCalls: QueuedCall[];
}

export interface QueuedCall {
  id: string;
  customerName?: string;
  phoneNumber: string;
  priority: CallPriority;
  waitTime: number; // in seconds
  isVip?: boolean;
  returnCustomer?: boolean;
  previousCalls?: number;
  aiSummary?: string;
  sentiment?: Sentiment;
  queueId: string;
}

export interface Call {
  id: number | string;
  customerName?: string;
  phoneNumber?: string;
  from_number?: string;  // Alias for phoneNumber (backend uses snake_case)
  startTime?: string | Date;  // ISO string or Date object
  created_at?: string;  // Backend timestamp
  endedAt?: string;  // Backend to_dict serialises this (camelCase); stamped by teardown
  duration?: number;
  status: 'waiting' | 'assigned' | 'connecting' | 'ringing' | 'active' | 'ai_active' | 'on_hold' | 'ended' | 'completed' | 'failed';
  direction?: 'inbound' | 'outbound';  // Populated by mapCall from backend
  isOnHold?: boolean;
  queueId?: string;
  queue_id?: string;  // Backend snake_case
  priority?: CallPriority;
  is_urgent?: boolean;  // For priority calls (timeout exceeded)
  queue_status?: 'waiting' | 'assigned' | 'urgent' | 'active';  // Computed queue status with urgency
  transcription?: TranscriptionMessage[];
  recordingUrl?: string;
  transferHistory?: Transfer[];
  assignedTo?: string;  // Agent ID
  sentiment?: number;  // -1 to 1
  aiSummary?: string;
  ai_summary?: string;  // Backend snake_case
  transferCount?: number;

  // Language / translation. The backend has served both of these for weeks
  // and nothing read them, so an agent on a translated call got the added
  // latency with no indication why: and would talk over the caller.
  caller_language?: string;
  needs_translation?: boolean;

  // Handler information
  handler_type?: 'human' | 'ai';
  ai_agent_name?: string;

  // Contact linkage
  contact_id?: number;
  contact?: ContactMinimal;

  // SignalWire identifiers
  signalwire_call_sid?: string;
  call_sid?: string;

  // Queue tracking
  assigned_agent_id?: number;  // Agent assigned to handle this call
  // Who is handling it now (Call.resolve_handler_id: the assigned agent, or
  // who took it over): the only one the server lets hold, transfer or
  // return it. Null when nobody can be on it yet, or it has ended.
  handler_agent_id?: number | null;
  userId?: number;  // The call's owner (Call.user_id)
  assigned_at?: string;  // When agent was notified
  conference_name?: string;  // Interaction conference name (null until the call reaches a queue)
  wait_time_seconds?: number;  // How long caller has been waiting
  // Time spent waiting for a person (the hold cap's clock): earlier queue
  // stays summed, plus the open stay since queue_wait_since. Queued calls only.
  queue_wait_earlier_seconds?: number;
  queue_wait_since?: string | null;

  // Call transport: 'conference' (caller in interaction conf). 'bridge', a
  // two-leg transport, can still appear on older rows.
  transport?: 'conference' | 'bridge';
  // Per-call capability set shipped from backend (call_transport.capabilities).
  // UI button visibility gates on membership in this list: never on transport
  // directly. Keep in sync with backend/app/services/call_transport/base.py.
  capabilities?: string[];
}

// Mirrors backend/app/services/call_transport/base.py Capability enum. Keep
// in sync; the source of truth is the backend.
export type CallCapability =
  | 'hold'
  | 'unhold'
  | 'record_start'
  | 'record_stop'
  | 'monitor_listen'
  | 'whisper'
  | 'barge'
  | 'takeover'
  | 'transfer'
  | 'live_translate'
  | 'sidecar_coach';

export interface TranscriptionMessage {
  id?: string;
  // 'caller' is an alias for 'customer'; 'system' rows are synthetic markers
  // (e.g. the AI-to-human handoff divider): rendered as a seam, not speech.
  // 'say' | 'ai_instruction' | 'dtmf': typed actions (a Say message, a
  // message to the AI, keypad digits), with who did it in `by`. 'hold' and
  // 'unhold' mark the caller going on and off hold.
  speaker: 'agent' | 'customer' | 'ai' | 'caller' | 'system' | 'say' | 'ai_instruction' | 'dtmf' | 'hold' | 'unhold';
  speakerName?: string;
  by?: string;
  byUserId?: number | null;
  text: string;
  timestamp: string | Date;  // ISO string or Date object
  sentiment?: Sentiment;
  metadata?: Record<string, any>;
}

export interface Transfer {
  from: string;
  to: string;
  type: 'warm' | 'cold';
  timestamp: Date;
  notes?: string;
}

export interface CustomerContext {
  customerId?: string;
  customerName?: string;
  accountNumber?: string;
  email?: string;
  phone?: string;
  previousCalls?: number;
  lastCallDate?: Date;
  issueDescription?: string;
  department?: string;
  priority?: CallPriority;
  sentiment?: Sentiment;
  isVip?: boolean;
  notes?: string[];
  tags?: string[];

  // AI-specific context
  aiSummary?: string;
  aiConfidence?: number;
  aiIntent?: string;
  aiActions?: string[];
  extractedInfo?: ExtractedInfo[];
}

export interface ExtractedInfo {
  key: string;
  label: string;
  value: string;
  confidence?: number;
}

export interface AgentStats {
  callsToday: number;
  avgHandleTime: number; // in seconds
  queueDepth: number;
  longestWait: number; // in seconds
}

// Configurable Queue System types
export type RoutingStrategy = 'fifo' | 'round_robin' | 'priority' | 'skill_based';

export interface QueueConfig {
  id: number;
  slug: string;
  display_name: string;
  description: string | null;
  is_active: boolean;
  routing_strategy: RoutingStrategy;
  ai_agent_route: string | null;
  default_priority: number;
  sla_threshold_seconds: number;
  max_wait_before_ai_fallback: number;
  agent_count?: number;
  created_at?: string;
  updated_at?: string;
}

export interface QueueAgentAssignmentType {
  id: number;
  queue_id: number;
  queue_slug: string;
  queue_display_name: string;
  routing_strategy: RoutingStrategy;
  user_id: number;
  user_name: string | null;
  user_email: string;
  skill_level: number;
  is_activated: boolean;
}

export interface QueueAttemptTimeline {
  id: number;
  callId: number;
  queueId?: number | null;
  queueSlug: string;
  queueDisplayName?: string | null;
  attemptNumber: number;
  priority?: number | null;
  routingStrategy?: string | null;
  transport?: 'conference' | 'bridge' | null;
  enteredAt: string;
  serviceStartedAt: string;
  firstOfferedAt?: string | null;
  lastOfferedAt?: string | null;
  lastOfferedAgentId?: number | null;
  lastOfferedAgentName?: string | null;
  offerCount: number;
  declinedOfferCount: number;
  lastDeclinedAt?: string | null;
  lastDeclinedAgentId?: number | null;
  lastDeclinedAgentName?: string | null;
  acceptedAt?: string | null;
  acceptedAgentId?: number | null;
  acceptedAgentName?: string | null;
  exitedAt?: string | null;
  exitReason?: string | null;
  waitSeconds?: number | null;
}

export type HandlingSegmentType = 'ai' | 'human' | 'hold' | 'consultation';

export interface HandlingSegmentTimeline {
  id: number;
  callId: number;
  queueAttemptId?: number | null;
  type: HandlingSegmentType;
  agentId?: number | null;
  agentName?: string | null;
  aiAgentName?: string | null;
  transport?: 'conference' | 'bridge' | null;
  startedAt: string;
  endedAt?: string | null;
  endReason?: string | null;
  durationSeconds?: number | null;
  details: Record<string, unknown>;
}

/** One persisted AI tool invocation, as served by the timeline endpoint. */
export interface AIToolCallTimeline {
  id: number;
  functionName: string | null;
  /** The platform's clock for the invocation, shared with its live event. */
  epochTime?: number | string | null;
  arguments: Record<string, any>;
  /** Which webhook produced it: 'post_prompt' (always on) or 'debug_events'. */
  source?: string | null;
  at: string | null;
}

/** Where one transfer tool actually sent the caller (POST /api/internal/transfer-decision). */
export interface AITransferTimeline {
  id: number;
  /** The tool that ran: transfer_to_human, escalate_to_human, transfer_to_ai_specialist. */
  tool: string | null;
  target: 'ai_specialist' | 'human_queue' | null;
  department: string | null;
  sourceAgent?: string | null;
  /** True when transfer_to_human resolved to the assistant instead of a queue. */
  fellThrough: boolean;
  /** Why: ABSENT (no option named), CONFIRM_DECLINED (asked, chose the assistant),
   *  CONFIRM_UNRESOLVED (asked twice, unclear), CONFIRMED / CONFIRMED_BY_ANSWER,
   *  MODEL_READ (asked for a person in words the gate does not list). */
  evidence?: string | null;
  /** Decision order as counted by the agents; rows are served in this order. */
  seq?: number | null;
  at: string | null;
}

export interface CallTimelineResponse {
  callId: number;
  signalwireCallId: string;
  transport?: 'conference' | 'bridge' | null;
  queueAttempts: QueueAttemptTimeline[];
  handlingSegments: HandlingSegmentTimeline[];
  /** Optional: an older backend omits it. */
  aiToolCalls?: AIToolCallTimeline[];
  /** Optional, same reason. Ordered: the call's transfer history. */
  aiTransfers?: AITransferTimeline[];
  /** Optional. Which AI agents took the call, in order (each agent's own registration). */
  aiSessions?: { id: number; agentName: string | null; at: string | null }[];
}

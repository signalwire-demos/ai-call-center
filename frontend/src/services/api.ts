import axios from 'axios';
import { Socket } from 'socket.io-client';
import { AuthResponse, Call, Transcription } from '../types';
import {
  CallTimelineResponse,
  Contact,
  ContactMinimal,
  ContactsListResponse,
  InteractionsListResponse,
} from '../types/callcenter';
import { isAuthRefusal } from '../lib/authErrors';
import { tokenExpired } from '../lib/tokenExpiry';

// No baseURL anywhere: requests use relative URLs on the page's own origin,
// and nginx routes /api/* to the backend.
axios.defaults.headers.common['Content-Type'] = 'application/json';

const api = axios.create({
  headers: {
    'Content-Type': 'application/json',
  },
  // Required so the demo session cookie (HttpOnly, set by /api/demo/start)
  // round-trips on subsequent requests like /heartbeat. Same-origin so
  // CORS isn't a concern; this is just the cookie include flag.
  withCredentials: true,
});

// Add auth token to requests
api.interceptors.request.use((config) => {
  const token = localStorage.getItem('access_token');
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }

  // Drop any baseURL that might have been set
  if (config.baseURL) {
    delete config.baseURL;
  }

  return config;
});

// Auth endpoints answer 401 for wrong credentials or a dead refresh token.
// They must never take the refresh-and-retry path below: a failed refresh is
// itself a 401, so retrying it through that path recurses without end
// (hundreds of refreshes a second, with the app stuck on "authenticating").
const AUTH_PATHS = ['/api/auth/login', '/api/auth/refresh', '/api/auth/register'];
const isAuthPath = (url?: string) => !!url && AUTH_PATHS.some((path) => url.includes(path));

// One refresh at a time: requests that 401 together share it instead of
// each spending the refresh token.
let refreshInFlight: Promise<string> | null = null;
function refreshAccessToken(refreshToken: string): Promise<string> {
  if (!refreshInFlight) {
    // Plain axios, not `api`, so the refresh can't pass back through the
    // interceptor below.
    refreshInFlight = axios
      .post('/api/auth/refresh', { refresh_token: refreshToken }, { withCredentials: true })
      .then((response) => {
        const accessToken: string = response.data.access_token;
        localStorage.setItem('access_token', accessToken);
        return accessToken;
      })
      .finally(() => {
        refreshInFlight = null;
      });
  }
  return refreshInFlight;
}

/** The stored access token, refreshed first when it has expired or is about
 *  to (lib/tokenExpiry). For what sends it outside axios (the socket), which
 *  the 401 refresh below never sees. Falls back to the stored token. */
export async function freshAccessToken(): Promise<string> {
  const stored = localStorage.getItem('access_token') || '';
  if (!tokenExpired(stored, Date.now() / 1000)) return stored;
  const refreshToken = localStorage.getItem('refresh_token');
  if (!refreshToken) return stored;
  try {
    return await refreshAccessToken(refreshToken);
  } catch {
    return stored;
  }
}

/** A new access token from the refresh token, whatever the stored one's exp
 *  says: for when the server refused it (a browser clock behind the server's
 *  makes an expired token look valid to freshAccessToken). Falls back to the
 *  stored token. */
export async function refreshedAccessToken(): Promise<string> {
  const stored = localStorage.getItem('access_token') || '';
  const refreshToken = localStorage.getItem('refresh_token');
  if (!refreshToken) return stored;
  try {
    return await refreshAccessToken(refreshToken);
  } catch {
    return stored;
  }
}

// Add interceptor to handle 401 errors
api.interceptors.response.use(
  (response) => response,
  async (error) => {
    // Hosted-demo soft-blocks return 403 with code 'demo_blocked'.
    // Self-scope refusals (acting on a call that isn't yours in the demo)
    // return 403 with code 'demo_scope': their message explains how to
    // unlock via phone verification, so prefer the server text. Content-
    // moderation rejections return 422 with code 'moderation_blocked'.
    // All surface a single user-visible toast and re-reject so callers
    // can short-circuit cleanly (the request was intentionally refused,
    // not a transient failure to retry).
    const code = error.response?.data?.code;
    if (
      (error.response?.status === 403 && (code === 'demo_blocked' || code === 'demo_scope')) ||
      (error.response?.status === 422 && code === 'moderation_blocked')
    ) {
      // Lazy import to avoid circular dep on the toast lib at module
      // load. Only fires for users actually in demo mode.
      try {
        const { default: toast } = await import('react-hot-toast');
        const fallback =
          code === 'moderation_blocked'
            ? 'Your input was flagged. Please rephrase.'
            : 'That action is not available in demo mode.';
        const message =
          code === 'demo_scope'
            ? [error.response.data.error, error.response.data.detail].filter(Boolean).join(' ')
            : error.response.data.error;
        toast.error(message || fallback);
      } catch {
        // Toast lib unavailable: error still bubbles via the reject below.
      }
      return Promise.reject(error);
    }

    if (
      error.response?.status === 401 &&
      error.config &&
      !error.config._retry &&
      !isAuthPath(error.config.url)
    ) {
      error.config._retry = true;
      const refreshToken = localStorage.getItem('refresh_token');

      if (refreshToken) {
        try {
          const accessToken = await refreshAccessToken(refreshToken);
          error.config.headers.Authorization = `Bearer ${accessToken}`;
          return api(error.config);
        } catch (refreshError) {
          // A refresh that got no answer (backend restarting, network
          // down) leaves the session for the next try; pass that failure
          // on rather than the 401, which would read as a refusal.
          if (!isAuthRefusal(refreshError)) {
            return Promise.reject(refreshError);
          }
          localStorage.removeItem('access_token');
          localStorage.removeItem('refresh_token');
          // Already on the sign-in page: a reload would only restart the
          // check that just failed.
          if (window.location.pathname !== '/login') {
            window.location.href = '/login';
          }
        }
      }
    }
    return Promise.reject(error);
  }
);

export const authApi = {
  login: (email: string, password: string) =>
    api.post<AuthResponse>('/api/auth/login', { email, password }),

  register: (email: string, password: string) =>
    api.post<AuthResponse>('/api/auth/register', { email, password }),

  refresh: (refresh_token: string) =>
    api.post<AuthResponse>('/api/auth/refresh', { refresh_token }),

  me: () =>
    api.get<{ user: any }>('/api/auth/me'),

  updateMyLanguages: (languages: string[]) =>
    api.put<{ user: any }>('/api/auth/me/languages', { languages }),
};

// Runtime config: public endpoint, fetched on app boot to decide
// whether to render the production login or the hosted-demo landing.
export interface DemoPhoneNumber {
  label: string;
  number: string;
}

import type { Branding } from '../lib/branding';

export interface RuntimeConfig {
  demo_mode: boolean;
  demo_phone_numbers: DemoPhoneNumber[];
  // Self-service signup (ALLOW_PUBLIC_REGISTRATION). Off by default: the
  // login page hides its "Create an account" link and /register redirects
  // to /login, because the endpoint would 403 anyway.
  registration_enabled?: boolean;
  // No admin account exists and signup is off, so nobody can sign in yet.
  first_account_needed?: boolean;
  // AI Coach gate (COACH_ENABLED, off by default and never in the demo). When
  // false the UI shows a "coming soon" teaser instead of the live coach panel.
  coach_enabled?: boolean;
  // Workspace lifetime in days (hosted demo only): feeds landing/banner
  // copy so it tracks the operator's WORKSPACE_TTL_DAYS.
  workspace_ttl_days?: number | null;
  // White-label branding; null/absent means stock SignalWire.
  branding?: Branding | null;
  // "Clone this yourself" target (DEMO_REPO_URL), hosted demo only. Null when
  // unset: render no CTA rather than a wrong link.
  repo_url?: string | null;
  /** Hosted only: a visitor can send a test caller right now. */
  test_calls_available?: boolean;
}

export const runtimeApi = {
  get: () => api.get<RuntimeConfig>('/api/config/runtime'),
};



export const callsApi = {
  list: (params?: {
    page?: number;
    per_page?: number;
    search?: string;
    status?: string;  // Can be comma-separated for multiple statuses
    agent_id?: string;
  }) => {
    const urlParams = new URLSearchParams();
    if (params?.page) urlParams.append('page', params.page.toString());
    if (params?.per_page) urlParams.append('per_page', params.per_page.toString());
    if (params?.search?.trim()) urlParams.append('search', params.search.trim());
    // Backend expects multiple status params (e.g., ?status=active&status=ai_active)
    if (params?.status) {
      const statuses = params.status.split(',');
      statuses.forEach(s => urlParams.append('status', s.trim()));
    }
    if (params?.agent_id) urlParams.append('agent_id', params.agent_id);
    return api.get<{ calls: Call[]; total: number; page: number; pages: number }>(`/api/calls?${urlParams}`);
  },

  get: (call_sid: string) =>
    api.get<{ call: Call; transcriptions: Transcription[] }>(`/api/calls/${call_sid}`),

  getTimeline: (call_id: number | string) =>
    api.get<CallTimelineResponse>(`/api/calls/${call_id}/timeline`),

  // Cost transparency: estimates at published list rates
  costRates: () =>
    api.get<{ rates: Record<string, number>; disclaimer: string }>('/api/calls/cost-rates'),
  costSummary: () =>
    api.get('/api/calls/cost-summary'),
  getCost: (call_sid: string) =>
    api.get(`/api/calls/${call_sid}/cost`),

  end: (call_sid: string) =>
    api.post<{ success: boolean; call_sid: string; message: string }>(`/api/calls/${call_sid}/end`),

  take: (call_id: number | string) =>
    api.post<{ success: boolean; call_id: number; message: string; conference_name?: string }>(`/api/calls/${call_id}/take`),

  // Turn down the call (or backup/escalation ring) the agent was offered.
  decline: (call_id: number | string) =>
    api.post<{ success: boolean; declined: 'ring' | 'requeued' }>(`/api/calls/${call_id}/decline`),

  // Update call status (called when agent joins/leaves conference)
  updateStatus: (call_id: number | string, status: string) =>
    api.put<{ success: boolean; call_id: number; status: string }>(`/api/calls/${call_id}/status`, { status }),

  getTranscript: (call_sid: string) =>
    api.get<{ call_sid: string; transcript: string; summary?: any }>(
      `/api/calls/${call_sid}/transcript`
    ),

  // Get all queued calls (waiting, assigned, urgent) sorted by urgency
  getQueuedCalls: () =>
    api.get<{ calls: Call[]; total: number }>('/api/queues/all/calls'),

  // Get real-time agent stats for header bar
  getMyStats: () =>
    api.get<{ success: boolean; stats: { callsToday: number; avgHandleTime: number; queueDepth: number; longestWait: number } }>('/api/calls/my-stats'),

  // Wrap-up: disposition codes + agent notes for ended calls.
  listDispositions: () =>
    api.get<{
      dispositions: Array<{ code: string; label: string; description: string }>;
    }>('/api/calls/dispositions'),
  saveWrapUp: (
    call_id: number | string,
    payload: { disposition_code?: string | null; agent_notes?: string | null }
  ) =>
    api.put<{
      success: boolean;
      call: {
        id: number;
        disposition_code: string | null;
        agent_notes: string | null;
        wrapped_up_at: string | null;
        wrap_up_source: 'ai' | 'agent' | null;
      };
    }>(`/api/calls/${call_id}/wrap-up`, payload),
};

// =============================================================================
// Callbacks API
// =============================================================================

export type CallbackStatus = 'pending' | 'scheduled' | 'claimed' | 'completed' | 'expired';
export type CallbackOutcome =
  | 'success'
  | 'no-answer'
  | 'voicemail'
  | 'declined'
  | 'wrong-number'
  | 'expired';

export interface Callback {
  id: number;
  callId: number | null;
  contactId: number | null;
  queueId: string | null;
  phoneNumber: string;
  callerName: string | null;
  reason: string | null;
  aiContext: Record<string, unknown>;
  requestedAt: string;
  expiresAt: string;
  /** When the caller asked to be called; null for as soon as possible. */
  scheduledFor: string | null;
  claimedByAgentId: number | null;
  claimedAt: string | null;
  completedAt: string | null;
  attempts: number;
  outcome: CallbackOutcome | null;
  notes: string | null;
  status: CallbackStatus;
  isExpired: boolean;
  waitMinutes: number | null;
  contact?: ContactMinimal;
}

export const callbacksApi = {
  list: (params?: { queue_id?: string; status?: CallbackStatus | 'all'; mine?: boolean; limit?: number }) => {
    const qs = new URLSearchParams();
    if (params?.queue_id) qs.set('queue_id', params.queue_id);
    if (params?.status) qs.set('status', params.status);
    if (params?.mine) qs.set('mine', 'true');
    if (params?.limit) qs.set('limit', String(params.limit));
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return api.get<{ callbacks: Callback[]; total: number }>(`/api/callbacks${suffix}`);
  },

  pendingCount: (queue_id?: string) => {
    const suffix = queue_id ? `?queue_id=${encodeURIComponent(queue_id)}` : '';
    return api.get<{ pending: number }>(`/api/callbacks/pending-count${suffix}`);
  },

  get: (id: number) => api.get<{ callback: Callback }>(`/api/callbacks/${id}`),

  forContact: (contactId: number) =>
    api.get<{ callback: Callback | null }>(`/api/callbacks/for-contact/${contactId}`),

  create: (payload: {
    phone_number: string;
    call_id?: number | string;
    contact_id?: number;
    queue_id?: string;
    caller_name?: string;
    reason?: string;
    ai_context?: Record<string, unknown>;
    expiry_hours?: number;
  }) => api.post<{ callback: Callback }>('/api/callbacks', payload),

  claim: (id: number) => api.put<{ callback: Callback }>(`/api/callbacks/${id}/claim`, {}),
  release: (id: number) => api.put<{ callback: Callback }>(`/api/callbacks/${id}/release`, {}),
  /** Set when the caller is to be called (ISO with offset; null for as soon
   *  as possible) and return the row to the pool. */
  schedule: (id: number, scheduledFor: string | null) =>
    api.put<{ callback: Callback }>(`/api/callbacks/${id}/schedule`, { scheduled_for: scheduledFor }),
  recordOutcome: (
    id: number,
    payload: { outcome: CallbackOutcome; notes?: string; retry?: boolean }
  ) =>
    api.put<{ callback: Callback; retry?: Callback }>(`/api/callbacks/${id}/outcome`, payload),

  dial: (id: number) =>
    api.post<{ callback: Callback; call_id: string; outbound_call_db_id: number }>(
      `/api/callbacks/${id}/dial`
    ),
};

// One per page load: only the tab that answers an offer first may join it
// (the backend refuses another tab's Answer of the same offer).
const PAGE_CLIENT_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);
export const pageClientId = () => PAGE_CLIENT_ID;

// Per conference this page joined: the server's credential for being told,
// as the page unloads, that our leg is gone (agentLeftOnUnload). The access
// token can expire during a long call, and an unloading page can't refresh it.
const leaveTokens: Record<string, { agentId: number; token: string }> = {};
export const rememberLeaveToken = (conferenceName?: string, agentId?: number, token?: string) => {
  if (conferenceName && agentId && token) leaveTokens[conferenceName] = { agentId, token };
};

export const conferencesApi = {
  // Prepare a conference join: stores params in Redis and returns a token.
  // Called before dialing, so the params reach the join reliably.
  prepareJoin: (params: {
    agent_id: number;
    conference_name: string;
    call_id?: number | string;
    // Assignment-driven joins only, and only for the person the ring waits
    // on; an escalation's whisper comes from the ring, not from here.
    // Observer shapes (monitor/whisper/barge) come from their own
    // permission-gated endpoints: the backend rejects them here with a 400.
    type?: 'backup' | 'escalation';
    context?: Record<string, any>;
  }) =>
    api.post<{ token: string; dial_address: string; conference_name: string; leave_token?: string }>(
      '/api/conferences/prepare-join',
      { ...params, client_id: PAGE_CLIENT_ID }
    ).then((response) => {
      rememberLeaveToken(params.conference_name, params.agent_id, response.data.leave_token);
      return response;
    }),

  // The page is going away mid-call (a reload, the tab closed). Its WebRTC
  // leg can't outlive the page, and SignalWire would keep it up ~60 s until
  // the media times out, the caller in silence; the server ends it now and
  // the caller goes back to the front of the queue. keepalive lets the
  // request outlive the page (axios can't).
  agentLeftOnUnload: (conferenceName: string) => {
    const token = localStorage.getItem('access_token');
    const leave = leaveTokens[conferenceName];
    try {
      fetch(`/api/conferences/${encodeURIComponent(conferenceName)}/agent-left`, {
        method: 'POST',
        keepalive: true,
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify({
          client_id: PAGE_CLIENT_ID,
          agent_id: leave?.agentId,
          leave_token: leave?.token,
        }),
      }).catch(() => {});
    } catch {
      // The page is going regardless.
    }
  },
};

export const transcriptionApi = {
  control: (call_sid: string, action: 'start' | 'stop' | 'summarize', prompt?: string) =>
    api.put<{ success: boolean; call_sid: string; action: string; message: string }>(
      `/api/calls/${call_sid}/transcription`,
      { action, prompt }
    ),
};

export const contactsApi = {
  list: (params?: {
    search?: string;
    page?: number;
    per_page?: number;
    sort_by?: 'last_interaction' | 'name' | 'created';
    include_blocked?: boolean;
  }) => {
    const queryParams = new URLSearchParams();
    if (params?.search) queryParams.append('search', params.search);
    if (params?.page) queryParams.append('page', params.page.toString());
    if (params?.per_page) queryParams.append('per_page', params.per_page.toString());
    if (params?.sort_by) queryParams.append('sort_by', params.sort_by);
    if (params?.include_blocked) queryParams.append('include_blocked', 'true');
    return api.get<ContactsListResponse>(`/api/contacts?${queryParams}`);
  },

  get: (contactId: number) =>
    api.get<Contact>(`/api/contacts/${contactId}`),

  create: (data: Partial<Contact>) =>
    api.post<Contact>('/api/contacts', data),

  update: (contactId: number, data: Partial<Contact>) =>
    api.put<Contact>(`/api/contacts/${contactId}`, data),

  delete: (contactId: number) =>
    api.delete(`/api/contacts/${contactId}`),

  lookup: (phone: string) =>
    api.get<Contact | { contact: null; found: false }>(`/api/contacts/lookup?phone=${encodeURIComponent(phone)}`),

  lookupOrCreate: (data: { phone: string; firstName?: string; lastName?: string; displayName?: string; company?: string }) =>
    api.post<{ contact: Contact; created: boolean }>('/api/contacts/lookup-or-create', data),

  getInteractions: (contactId: number, page?: number, per_page?: number) => {
    const params = new URLSearchParams();
    if (page) params.append('page', page.toString());
    if (per_page) params.append('per_page', per_page.toString());
    return api.get<InteractionsListResponse>(`/api/contacts/${contactId}/interactions?${params}`);
  },

  getRecent: (limit?: number) =>
    api.get<{ contacts: ContactMinimal[] }>(`/api/contacts/recent${limit ? `?limit=${limit}` : ''}`),
};


// Agent Assist settings, per workspace (backend/app/services/assist_settings.py)
export type CoachMode = 'off' | 'on_request' | 'auto';

export interface AssistSettings {
  default_mode: CoachMode;
  agents_can_change_mode: boolean;
  /** In Auto, also look at the call when the agent finishes speaking. */
  react_to_agent: boolean;
  any_language: boolean;
  rail_display: 'expanded' | 'collapsed';
  kb_search: boolean;
  react_after_ms: number;
  min_gap_ms: number;
  model: string;
}

/** How a sidecar lets Assist use one tool. */
export type AssistToolMode = 'off' | 'auto' | 'confirm';

/** A version of Assist an admin set up (Settings > Agent Assist, Sidecars). */
export interface AssistSidecar {
  id: number;
  name: string;
  scope: string;
  /** Only the tools the admin decided; the rest follow their default. */
  tools: Record<string, AssistToolMode>;
  queue_slugs: string[];
  is_default: boolean;
  updated_at?: string | null;
}

export type AssistSidecarInput = Omit<AssistSidecar, 'id' | 'updated_at'>;

export interface AssistSidecarOptions {
  sidecars: AssistSidecar[];
  /** The tools bound to Assist, each with how it behaves by default. */
  tools: Array<{ name: string; description: string; default: AssistToolMode }>;
  queues: Array<{ slug: string; name: string }>;
  limits: { scope: number; name: number };
}

/** The part the Assist rail reads (GET /api/calls/assist-settings). */
export type AssistRailSettings = Pick<
  AssistSettings, 'default_mode' | 'agents_can_change_mode' | 'rail_display' | 'kb_search'
> & {
  /** An admin chose how the rail starts (it is not just the default). */
  rail_display_saved?: boolean;
};

// Call handling settings, per workspace (backend/app/services/call_handling_settings.py)
export interface CallHandlingSettings {
  /** Read the AI's summary to the agent before they join the caller. */
  agent_whisper: boolean;
  /** IANA name: the clock callback times are agreed in with callers. */
  time_zone: string;
}

// Admin API
export const adminApi = {
  // Agent routing config
  getAgentConfig: () =>
    api.get('/api/admin/agent-config'),

  updateAgentConfig: (config: Record<string, string>) =>
    api.put('/api/admin/agent-config', config),

  // White-label branding: applies live via runtime-config refetch
  getBranding: () =>
    api.get('/api/admin/branding'),
  updateBranding: (branding: Record<string, string>) =>
    api.put('/api/admin/branding', branding),

  // Agent Assist: the coach's defaults and the Assist rail
  getAssistSettings: () =>
    api.get<{ settings: AssistSettings; defaults: AssistSettings }>('/api/admin/assist-settings'),
  updateAssistSettings: (changes: Partial<AssistSettings>) =>
    api.put<{ settings: AssistSettings }>('/api/admin/assist-settings', changes),

  // Sidecars: versions of Assist an admin sets up
  listAssistSidecars: () => api.get<AssistSidecarOptions>('/api/admin/assist-sidecars'),
  createAssistSidecar: (sidecar: AssistSidecarInput) =>
    api.post<{ sidecar: AssistSidecar; sidecars: AssistSidecar[] }>('/api/admin/assist-sidecars', sidecar),
  updateAssistSidecar: (id: number, changes: Partial<AssistSidecarInput>) =>
    api.put<{ sidecar: AssistSidecar; sidecars: AssistSidecar[] }>(`/api/admin/assist-sidecars/${id}`, changes),
  deleteAssistSidecar: (id: number) =>
    api.delete<{ sidecars: AssistSidecar[] }>(`/api/admin/assist-sidecars/${id}`),

  // Call handling: how calls are connected
  getCallHandlingSettings: () =>
    api.get<{ settings: CallHandlingSettings; defaults: CallHandlingSettings }>('/api/admin/call-handling-settings'),
  updateCallHandlingSettings: (changes: Partial<CallHandlingSettings>) =>
    api.put<{ settings: CallHandlingSettings }>('/api/admin/call-handling-settings', changes),

  // Document collections
  getCollections: () =>
    api.get('/api/admin/collections'),
  createCollection: (data: { name: string; display_name: string; description?: string }) =>
    api.post('/api/admin/collections', data),
  updateCollection: (id: number, data: { display_name?: string; description?: string }) =>
    api.put(`/api/admin/collections/${id}`, data),
  deleteCollection: (id: number) =>
    api.delete(`/api/admin/collections/${id}`),

  // Documents
  getDocuments: (collectionId: number) =>
    api.get(`/api/admin/collections/${collectionId}/documents`),
  createDocument: (collectionId: number, data: { title: string; content: string }) =>
    api.post(`/api/admin/collections/${collectionId}/documents`, data),
  updateDocument: (id: number, data: { title?: string; content?: string }) =>
    api.put(`/api/admin/documents/${id}`, data),
  deleteDocument: (id: number) =>
    api.delete(`/api/admin/documents/${id}`),
  reindexCollection: (id: number) =>
    api.post(`/api/admin/collections/${id}/reindex`),

  // Agent-collection assignments
  getAgentAssignments: () =>
    api.get('/api/admin/agent-assignments'),
  updateAgentAssignments: (assignments: { assignments: Array<{ agent_id: string; collection_id: number }> }) =>
    api.put('/api/admin/agent-assignments', assignments),

  // User management
  listUsers: () =>
    api.get('/api/admin/users'),
  createUser: (user: { email: string; name: string; role: 'admin' | 'supervisor' | 'agent'; password: string }) =>
    api.post('/api/admin/users', user),
  updateUserRole: (id: number, role: 'admin' | 'supervisor' | 'agent') =>
    api.put(`/api/admin/users/${id}`, { role }),
  updateUserLanguages: (id: number, languages: string[]) =>
    api.put(`/api/admin/users/${id}/languages`, { languages }),
  updateUserPermissions: (id: number, permissions: Record<string, boolean>) =>
    api.put(`/api/admin/users/${id}/permissions`, { permissions }),
  updateUserKbFactbookMode: (id: number, kb_factbook_mode: 'off' | 'manual' | 'auto') =>
    api.put(`/api/admin/users/${id}/kb-factbook-mode`, { kb_factbook_mode }),
  // Admin-set: only the prompt-tone preset is set here. Per-call mode lives
  // in the LiveCallTab Coach panel as an in-call agent toggle, gated by the
  // `can_use_coach` permission flag.
  updateUserCoachIntensity: (
    id: number,
    coach_intensity: 'terse' | 'standard' | 'verbose',
  ) =>
    api.put(`/api/admin/users/${id}/coach-settings`, { coach_intensity }),
  deleteUser: (id: number) =>
    api.delete(`/api/admin/users/${id}`),
  // Recovery for stuck Call Fabric registrations (stale WebRTC endpoints on
  // SignalWire's side). Deletes the SignalWire subscriber and clears local
  // credentials so the next /api/fabric/token call mints a fresh one.
  resetUserSubscriber: (id: number) =>
    api.post<{
      success: boolean;
      message: string;
      deleted_subscriber_id?: string | null;
      new_subscriber_id?: string | null;
      user?: Record<string, unknown>;
      sw_warning?: string;
      recreate_error?: string;
    }>(
      `/api/admin/users/${id}/reset-subscriber`,
    ),

  // Phone number management
  getPhoneNumbers: () =>
    api.get('/api/admin/phone-numbers'),
  updatePhoneNumber: (
    sid: string,
    action: 'assign' | 'unassign',
    config?: { target_mode?: 'ai_triage' | 'ai_specialist' | 'human_direct'; target_queue_slug?: string | null },
  ) =>
    api.post(`/api/admin/phone-numbers/${sid}`, { action, ...(config || {}) }),
  getWebhookUrl: () =>
    api.get('/api/admin/webhook-url'),

  // Deployment: where SignalWire reaches this stack, and the rotation tools.
  getDeploymentInventory: () =>
    api.get<import('../components/unified/DeploymentUrlCard').DeploymentInventory>(
      '/api/admin/deployment/inventory',
    ),
  setDeploymentUrl: (url: string, rehostPrevious = true) =>
    api.put<{
      ok: boolean;
      previous_url: string | null;
      url: string;
      rehost: { ok: boolean; runs: { from_host: string; change_count: number }[] } | null;
    }>('/api/admin/deployment/public-url', { url, rehost_previous: rehostPrevious }),
  syncFabricWebhooks: () =>
    api.post('/api/admin/fabric/sync-webhooks'),
  rehostFabric: (fromHost: string, toHost: string, dryRun = true) =>
    api.post<{ change_count: number; applied: { kind: string; id: string }[]; errors: unknown[] }>(
      '/api/admin/fabric/rehost',
      { from_host: fromHost, to_host: toHost, dry_run: dryRun },
    ),
  pruneFabric: (dryRun = true, ids?: string[]) =>
    api.post<{ ok: boolean; deleted: string[]; errors: unknown[]; candidates: unknown[] }>(
      '/api/admin/fabric/prune',
      { dry_run: dryRun, ...(ids ? { ids } : {}) },
    ),

  // Queue management
  getQueues: () =>
    api.get('/api/admin/queues'),
  createQueue: (data: { slug: string; display_name: string; description?: string; routing_strategy?: string; ai_agent_route?: string; default_priority?: number; sla_threshold_seconds?: number; max_wait_before_ai_fallback?: number }) =>
    api.post('/api/admin/queues', data),
  updateQueue: (id: number, data: Record<string, unknown>) =>
    api.put(`/api/admin/queues/${id}`, data),
  deleteQueue: (id: number) =>
    api.delete(`/api/admin/queues/${id}`),
  getQueueAgents: (queueId: number) =>
    api.get(`/api/admin/queues/${queueId}/agents`),
  updateQueueAgents: (queueId: number, assignments: Array<{ user_id: number; skill_level?: number }>) =>
    api.put(`/api/admin/queues/${queueId}/agents`, { assignments }),

  // Webhook event log: every signed callback we accept is recorded for
  // post-hoc debugging. UI paginates; backend defaults page=1, per_page=50.
  listWebhookEvents: (params?: {
    event_type?: string;
    call_id?: number;
    processed?: boolean;
    page?: number;
    per_page?: number;
  }) => {
    const qs = new URLSearchParams();
    if (params?.event_type) qs.set('event_type', params.event_type);
    if (params?.call_id) qs.set('call_id', String(params.call_id));
    if (typeof params?.processed === 'boolean') qs.set('processed', String(params.processed));
    if (params?.page) qs.set('page', String(params.page));
    if (params?.per_page) qs.set('per_page', String(params.per_page));
    const suffix = qs.toString() ? `?${qs.toString()}` : '';
    return api.get<{
      events: Array<{
        id: number;
        call_id: number | null;
        event_type: string;
        payload: unknown;
        processed: boolean;
        error_message: string | null;
        created_at: string | null;
      }>;
      page: number;
      per_page: number;
      total: number;
      has_more: boolean;
    }>(`/api/admin/webhook-events${suffix}`);
  },
  listWebhookEventTypes: () =>
    api.get<{ event_types: string[] }>('/api/admin/webhook-events/event-types'),

  // MCP Gateway management: customer-configurable external tool integrations
  // (Salesforce, Zendesk, custom MCP servers, etc.) per agent.
  listMcpGateways: () =>
    api.get('/api/admin/mcp-gateways'),
  createMcpGateway: (data: McpGatewayInput) =>
    api.post('/api/admin/mcp-gateways', data),
  updateMcpGateway: (id: number, data: McpGatewayInput) =>
    api.put(`/api/admin/mcp-gateways/${id}`, data),
  deleteMcpGateway: (id: number) =>
    api.delete(`/api/admin/mcp-gateways/${id}`),
  testMcpGateway: (id: number) =>
    api.post<{ ok: boolean; services?: McpGatewayService[]; error?: string }>(
      `/api/admin/mcp-gateways/${id}/test`
    ),
};

export type McpGatewayAuthType = 'none' | 'basic' | 'bearer';

export interface McpGatewayInput {
  name: string;
  description?: string;
  gateway_url: string;
  auth_type: McpGatewayAuthType;
  auth_user?: string;
  auth_password?: string;
  auth_token?: string;
  services_filter?: Array<string | { name: string; tools?: string | string[] }>;
  bound_agent_ids: string[];
  enabled?: boolean;
}

export interface McpGateway {
  id: number;
  name: string;
  description: string | null;
  gateway_url: string;
  auth_type: McpGatewayAuthType;
  auth_user: string | null;
  has_auth_password: boolean;
  has_auth_token: boolean;
  services_filter: Array<string | { name: string; tools?: string | string[] }>;
  bound_agent_ids: string[];
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface McpGatewayService {
  name: string;
  description?: string | null;
  enabled?: boolean;
  tools: string[];
}

// Real-time call control
export interface TransferTargets {
  agents: { id: number; name: string; status: string; available: boolean }[];
  queues: { slug: string; name: string }[];
  current_queue: string | null;
}

export interface HoldState {
  on_hold: boolean;
  since: string | null;
  by: string | null;
  by_user_id: number | null;
}

export const callControlApi = {
  // Hold/Resume
  // Hold music on the caller's leg; the agent's side is silenced by
  // CallFabricContext.hold, which calls these.
  holdStatus: (callId: number | string) =>
    api.get<HoldState>(`/api/call-control/${callId}/hold`),
  hold: (callId: number | string) =>
    api.post<HoldState & { success: boolean; call_id: number }>(`/api/call-control/${callId}/hold`),
  unhold: (callId: number | string) =>
    api.post<HoldState & { success: boolean; call_id: number }>(`/api/call-control/${callId}/unhold`),

  // Speak typed text to the caller. The event stream reports when it played
  // (calling.play's status webhook); a 202 only means it was sent.
  playTts: (callId: number | string, text: string) =>
    api.post<{ success: boolean; call_id: number; control_id: string }>(`/api/call-control/${callId}/play`, { text }),

  // Recording
  startRecording: (callId: number | string) =>
    api.post<{ success: boolean; call_id: number; recording: boolean; control_id?: string }>(`/api/call-control/${callId}/record/start`),
  stopRecording: (callId: number | string) =>
    api.post<{ success: boolean; call_id: number; recording: boolean }>(`/api/call-control/${callId}/record/stop`),
  getRecordingStatus: (callId: number | string) =>
    api.get<{ active: boolean; control_id: string | null; recording_url: string | null }>(`/api/call-control/${callId}/record/status`),


  // Monitoring (supervisor/admin only)
  // `session` names the listening panel: everyone listening shares the call's
  // tap, and Stop from one panel leaves the others listening. Stop without it
  // ends all of this user's listening to the call.
  startMonitor: (callId: number | string, session?: string) =>
    api.post<{ success: boolean; monitor_type: 'tap'; control_id: string }>(`/api/call-control/${callId}/monitor/start`, { session }),
  stopMonitor: (callId: number | string, session?: string) =>
    api.post<{ success: boolean; monitor_type: string }>(`/api/call-control/${callId}/monitor/stop`, { session }),
  // A listening panel saying it still is; `listening: false` = it was dropped.
  renewMonitor: (callId: number | string, session: string) =>
    api.post<{ listening: boolean }>(`/api/call-control/${callId}/monitor/renew`, { session }),

  // Observer whisper/barge (supervisor-initiated, permission-gated). Both
  // return a dial_address the browser dials via Call Fabric
  // (startObserverCall); hanging up that call is the stop action.
  observeWhisper: (callId: number | string) =>
    api.post<{ success: boolean; mode: 'whisper'; token: string; dial_address: string; conference_name: string }>(`/api/call-control/${callId}/observe/whisper`),
  observeBarge: (callId: number | string) =>
    api.post<{ success: boolean; mode: 'barge'; token: string; dial_address: string; conference_name: string }>(`/api/call-control/${callId}/observe/barge`),

  // Where a call can be handed: the workspace's agents (who can take it
  // now) and its queues.
  transferTargets: (callId: number | string) =>
    api.get<TransferTargets>(`/api/call-control/${callId}/transfer-targets`),
  // Blind transfer to a named agent; the response tells this browser to
  // hang up (frontend_action 'sdk_hangup'), like Return to queue.
  transfer: (callId: number | string, body: { agent_id: number; note?: string }) =>
    api.post<{ success: boolean; call_id: number; to: { id: number; name: string }; frontend_action?: string }>(
      `/api/call-control/${callId}/transfer`, body),
  // Return to queue: drop the agent off the call and send the caller back to
  // queue routing with the original AI context preserved. The reason is
  // mandatory and must be one of the codes the backend recognises. Soft cap
  // of 2 returns on a single call: the third attempt returns 409
  // must_escalate.
  returnToQueue: (
    callId: number | string,
    body: { reason: string; target_queue_slug?: string; note?: string },
  ) =>
    api.post<{
      success: boolean;
      call_id: number;
      status: string;
      queue_id: string;
      return_count: number;
      frontend_action: 'sdk_hangup';
    }>(`/api/call-control/${callId}/return-to-queue`, body),

  // Multi-agent conferencing
  requestBackup: (callId: number | string, queueId?: string) =>
    api.post<{ success: boolean; selected_agent_id: number; selected_agent_name: string; leg_id: number }>(`/api/call-control/${callId}/request-backup`, { queue_id: queueId }),
  escalate: (callId: number | string, whisper?: boolean) =>
    api.post<{ success: boolean; supervisor_id: number; supervisor_name: string; leg_id: number; whisper_mode: boolean }>(`/api/call-control/${callId}/escalate`, { whisper }),

  // Live translate (bidirectional STT + translate + TTS on the customer leg)
  startTranslate: (callId: number | string, fromLang: string, toLang: string) =>
    api.post<{ success: boolean; call_id: number; action: string; from_lang: string; to_lang: string }>(
      `/api/call-control/${callId}/translate/start`,
      { from_lang: fromLang, to_lang: toLang }
    ),
  stopTranslate: (callId: number | string) =>
    api.post<{ success: boolean; call_id: number }>(`/api/call-control/${callId}/translate/stop`),
  getTranslateStatus: (callId: number | string) =>
    api.get<{ active: boolean; from_lang: string | null; to_lang: string | null; caller_language: string | null; needs_translation: boolean }>(
      `/api/call-control/${callId}/translate/status`
    ),
};

// Agent-facing queue operations
export const queueApi = {
  getMyQueues: () =>
    api.get('/api/queues/my-queues'),
  toggleQueueActivation: (assignmentId: number, isActivated: boolean) =>
    api.put(`/api/queues/my-queues/${assignmentId}/activate`, { is_activated: isActivated }),
  getAvailableQueues: () =>
    api.get('/api/queues/available'),
  selfSubscribe: (queueId: number) =>
    api.post(`/api/queues/self-subscribe/${queueId}`),
  getActiveQueueConfigs: () =>
    api.get('/api/queues/config/active'),
  // The signed-in agent's status. A change answers with the status they
  // have now, which is what the page shows: on a call they stay Busy
  // (reason 'on_call').
  getMyStatus: () =>
    api.get<{ status: string }>('/api/queues/agent/status'),
  // forLeg: Busy only because this tab joined a call it isn't assigned (a
  // backup ring, Whisper, Barge); a browser that comes back after the tab
  // closed gets Available, not that Busy.
  setMyStatus: (status: string, forLeg = false) =>
    api.put<{ status: string; reason?: string }>(
      '/api/queues/agent/status', forLeg ? { status, for: 'leg' } : { status }),
  // SLA wallboard aggregate
  getWallboard: () =>
    api.get('/api/queues/wallboard'),
  // Per-agent scorecards (supervisor/admin only)
  getAgentScorecards: (periodHours?: number) =>
    api.get<{ period_hours: number; agents: AgentScorecard[] }>(
      '/api/queues/agents/scorecards',
      { params: periodHours ? { period_hours: periodHours } : undefined },
    ),
};

// Row shape from GET /api/queues/agents/scorecards
export interface AgentScorecard {
  user_id: number;
  name: string;
  email: string;
  role: string;
  status: string;
  calls_handled: number;
  average_handle_time: number;
  total_talk_time: number;
  average_sentiment: number | null;
  returned_to_queue: number;
}

// WebSocket service: a compatibility layer over the shared socket from
// SocketContext. Prefer useSocketContext() in components.
class SocketService {
  private socket: Socket | null = null;

  // Set the shared socket from SocketContext
  setSocket(socket: Socket | null) {
    this.socket = socket;
  }

  connect(): Socket | null {
    return this.socket;
  }

  disconnect() {
    // Managed by SocketContext
  }

  getSocket(): Socket | null {
    return this.socket;
  }
}

export const socketService = new SocketService();

export default api;

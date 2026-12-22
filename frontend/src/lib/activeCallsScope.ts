/**
 * Whether a call_update belongs in the Active Calls list: the calls a reload
 * lists (callsApi.list with the live statuses), and, for anyone who isn't a
 * supervisor, only their own (placed or handling), as the server scopes that
 * list. The update goes to the whole workspace with any status; unfiltered,
 * the list would fill with queued callers shown as Live and other agents'
 * calls, which then vanish on reload.
 */
const LIVE_STATUSES = new Set(['active', 'answered', 'ai_active', 'connecting', 'ringing']);

interface RawCall {
  status?: string;
  userId?: number | null;
  user_id?: number | null;
  assigned_agent_id?: number | null;
  assignedAgentId?: number | null;
}

export function inActiveCalls(raw: RawCall, userId: number | string | undefined, seesAll: boolean): boolean {
  if (!raw.status || !LIVE_STATUSES.has(raw.status)) return false;
  if (seesAll) return true;
  if (userId == null) return false;
  const me = Number(userId);
  const owner = raw.userId ?? raw.user_id;
  const handler = raw.assigned_agent_id ?? raw.assignedAgentId;
  return (owner != null && Number(owner) === me) || (handler != null && Number(handler) === me);
}

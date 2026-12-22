import { useState, useEffect, useMemo } from 'react';
import { Search, Phone, ShieldCheck } from 'lucide-react';
import { Call, QueueConfig } from '../../types/callcenter';
import { CallListSkeletonGroup } from '../shared/Skeleton';
import { getQueueDisplayName } from '../../lib/queueColors';
import { SegmentedControl, RailLiveCallRow } from '../restraint';
import type { RestraintStatus } from '../restraint';
import { useAuthStore } from '../../stores/authStore';
import { DemoTip, useDemoTip, useTestCallsAvailable, useVerifyStore } from '@private';
import { parseServerTime } from '../../lib/serverTime';
import { ObserverControls } from '../shared/ObserverControls';
import { useCallCapabilities } from '../../hooks/useCallCapabilities';

interface ActiveCallsListProps {
  calls: Call[];
  onSelectCall: (call: Call) => void;
  isLoading?: boolean;
  queueConfigs?: QueueConfig[];
  /** Contact id of the call open in the detail pane: highlights its row. */
  selectedContactId?: number;
  /** Callers waiting in a queue. They are not on this list, and an empty
   * list that says "no calls" while one waits reads as nothing happening. */
  queuedCount?: number;
}

type FilterType = 'all' | 'my-calls' | 'ai-active';

export function ActiveCallsList({ calls, onSelectCall, isLoading, queueConfigs, selectedContactId, queuedCount = 0 }: ActiveCallsListProps) {
  const [searchQuery, setSearchQuery] = useState('');
  const [activeFilter, setActiveFilter] = useState<FilterType>('all');
  const [queueFilter, setQueueFilter] = useState<string | null>(null);
  const rowTip = useDemoTip('demo-call-row');
  const myId = useAuthStore((s) => s.user?.id);

  const queuePills = useMemo(() => {
    if (!queueConfigs || queueConfigs.length === 0) return [];
    const counts: Record<string, number> = {};
    calls.forEach((c) => {
      const slug = c.queue_id || '';
      if (slug) counts[slug] = (counts[slug] || 0) + 1;
    });
    return queueConfigs.map((q) => ({
      slug: q.slug,
      label: q.display_name,
      count: counts[q.slug] || 0,
    }));
  }, [queueConfigs, calls]);

  // Base = search + queue filtered (not the active-tab filter) so the segmented
  // counts stay stable as you switch tabs.
  const baseCalls = calls.filter((call) => {
    if (queueFilter && (call.queue_id || '') !== queueFilter) return false;
    if (searchQuery) {
      const query = searchQuery.toLowerCase();
      const matches =
        call.from_number?.toLowerCase().includes(query) ||
        call.phoneNumber?.toLowerCase().includes(query) ||
        call.contact?.displayName?.toLowerCase().includes(query) ||
        call.contact?.company?.toLowerCase().includes(query);
      if (!matches) return false;
    }
    return true;
  });

  // Calls this user is on: handling them, or placed them (an inbound call's
  // owner is the workspace's account). Counting every human call would make
  // a supervisor's "My calls" the whole floor.
  const isMine = (c: Call) => c.handler_type === 'human' && (c.status === 'active' || c.status === 'connecting')
    && myId != null && (Number(c.assigned_agent_id) === Number(myId)
      || (c.direction === 'outbound' && Number((c as any).userId ?? (c as any).user_id) === Number(myId)));
  const isAi = (c: Call) => c.status === 'ai_active' || c.handler_type === 'ai';

  const filteredCalls = baseCalls.filter((call) => {
    switch (activeFilter) {
      case 'my-calls':
        return isMine(call);
      case 'ai-active':
        return isAi(call);
      default:
        return true;
    }
  });

  const filterButtons: { key: FilterType; label: string; count: number }[] = [
    { key: 'all', label: 'All', count: baseCalls.length },
    { key: 'my-calls', label: 'My calls', count: baseCalls.filter(isMine).length },
    { key: 'ai-active', label: 'AI active', count: baseCalls.filter(isAi).length },
  ];

  return (
    <div className="h-full flex flex-col">
      {/* Rail head: search · segmented filter · queue chips · count */}
      <div className="px-3 pt-3.5 pb-2 flex flex-col gap-2.5">
        {/* Search */}
        <div className="flex items-center gap-2 bg-canvas border border-rule rounded-lg px-2.5 py-2">
          <Search className="w-3.5 h-3.5 text-ink-dim flex-shrink-0" />
          <input
            type="text"
            placeholder="Search calls…"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="flex-1 bg-transparent text-[12.5px] text-ink placeholder:text-ink-dim focus:outline-none"
          />
        </div>

        {/* Filter tabs */}
        <SegmentedControl<FilterType>
          value={activeFilter}
          onChange={setActiveFilter}
          options={filterButtons.map((filter) => ({
            value: filter.key,
            label: (
              <span className="inline-flex items-center gap-1">
                {filter.label}
                {filter.count > 0 && <span className="mono text-[10px] text-ink-dim">{filter.count}</span>}
              </span>
            ),
          }))}
        />

        {/* Queue chips: neutral rounded pills (rx-qchip), active = raised */}
        {queuePills.length > 0 && (
          <div className="flex flex-wrap gap-1.5">
            <QueueChip active={queueFilter === null} onClick={() => setQueueFilter(null)}>
              All queues
            </QueueChip>
            {queuePills.map((pill) => {
              const isActive = queueFilter === pill.slug;
              return (
                <QueueChip
                  key={pill.slug}
                  active={isActive}
                  onClick={() => setQueueFilter(isActive ? null : pill.slug)}
                >
                  {pill.label}
                  {pill.count > 0 && <span className="mono text-[9.5px] ml-1 opacity-70">{pill.count}</span>}
                </QueueChip>
              );
            })}
          </div>
        )}

        <div className="flex items-center justify-between px-1">
          <span className="text-[11px] font-medium text-ink-dim">Active</span>
          <span className="mono text-[11px] text-ink-dim">{filteredCalls.length}</span>
        </div>
      </div>

      {/* Flat call list: one dense row per call (rs-lrow) */}
      <div className="flex-1 overflow-y-auto px-2 pb-2 flex flex-col gap-0.5">
        {isLoading ? (
          <CallListSkeletonGroup count={3} />
        ) : filteredCalls.length === 0 ? (
          queuedCount > 0 ? <CallersWaiting queuedCount={queuedCount} /> : <EmptyState />
        ) : (
          filteredCalls.map((call, index) => (
            <div key={call.id} className="relative">
              <ActiveCallRow
                call={call}
                onSelectCall={(picked) => {
                  // Opening it is having found it.
                  if (rowTip.shouldShow) rowTip.dismiss();
                  onSelectCall(picked);
                }}
                queueConfigs={queueConfigs}
                selected={selectedContactId != null && call.contact?.id === selectedContactId}
              />
              {/* Hosted first visit: the next thing to do with a live call. */}
              {index === 0 && (
                <DemoTip
                  id="demo-call-row"
                  show={rowTip.shouldShow}
                  title="This is the call, live"
                  body="Press Listen to hear it as it happens, or click the call to open the caller's page with the transcript."
                  // Below the row: the list clips anything hung off its side.
                  placement="bottom-start"
                  tone="live"
                  autoAdvanceMs={15000}
                />
              )}
            </div>
          ))
        )}
      </div>
    </div>
  );
}

// Someone is on hold for a person: that is not "no calls". It comes before
// every other reading of an empty list.
function CallersWaiting({ queuedCount }: { queuedCount: number }) {
  return (
    <div className="p-8 text-center">
      <Phone className="w-5 h-5 mx-auto mb-3 text-ink-dim" />
      <p className="text-[15px] font-semibold text-ink mb-1">
        {queuedCount === 1 ? 'A caller is waiting' : `${queuedCount} callers are waiting`}
      </p>
      <p className="text-[12px] text-ink-dim leading-relaxed max-w-[240px] mx-auto">
        {queuedCount === 1 ? 'They are' : 'All'} on hold for a person, under Queue. A call
        shows here once someone, or the AI, is on it.
      </p>
    </div>
  );
}

function EmptyState() {

  // In hosted demo, an unverified visitor can't receive calls yet (inbound
  // is rejected until their number is bound). Show a locked state that ties
  // the empty list to the verification action, rather than a misleading
  // "all quiet."
  const isDemo = useAuthStore((s) => s.runtimeConfig?.demo_mode);
  const isVisitor = useAuthStore((s) => s.user != null && s.user.workspace_id != null);
  const verified = useVerifyStore((s) => s.verified);
  const hydrated = useVerifyStore((s) => s.hydrated);
  const testCalls = useTestCallsAvailable();

  if (isDemo && isVisitor && hydrated && !verified) {
    return (
      <div className="p-8 text-center">
        <Phone className="w-5 h-5 mx-auto mb-3 text-ink-dim" />
        <p className="text-[15px] font-semibold text-ink-muted mb-1">
          No calls yet
        </p>
        <p className="text-[12px] text-ink-dim leading-relaxed max-w-[240px] mx-auto">
          {testCalls
            ? 'Send a test call from the corner of the screen and it lands here, answered by your AI receptionist.'
            : 'A call to the demo number lands here, answered by your AI receptionist.'}
        </p>
        <p className="mt-2 inline-flex items-center gap-1 text-[11.5px] text-ai-soft">
          <ShieldCheck className="w-3 h-3" />
          To call in yourself, use “Link your phone” in the bar at the top.
        </p>
      </div>
    );
  }

  return (
    <div className="p-8 text-center">
      <Phone className="w-5 h-5 mx-auto mb-3 text-ink-dim" />
      <p className="text-[15px] font-semibold text-ink-muted mb-1">All quiet</p>
      <p className="text-[12px] text-ink-dim">No calls in flight right now.</p>
    </div>
  );
}

function QueueChip({ children, active, onClick }: { children: React.ReactNode; active: boolean; onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      className={`inline-flex items-center px-2.5 py-1 rounded-full text-[11px] font-medium border transition-colors ${
        active
          ? 'bg-canvas-hover text-ink border-rule-strong'
          : 'bg-transparent text-ink-muted hover:text-ink border-rule-strong'
      }`}
    >
      {children}
    </button>
  );
}

function ActiveCallRow({
  call,
  onSelectCall,
  queueConfigs,
  selected,
}: {
  call: Call;
  onSelectCall: (call: Call) => void;
  queueConfigs?: QueueConfig[];
  selected?: boolean;
}) {
  const isAI = call.status === 'ai_active' || call.handler_type === 'ai';
  const isConnecting = call.status === 'connecting' || call.status === 'ringing';
  const contactName = call.contact?.displayName || call.from_number || 'Unknown';
  // The contact's first tag, as in the contact list: a hosted test caller
  // is marked by one.
  const contactTag = call.contact?.tags?.[0];
  const queueSlug = call.queue_id || '';
  const isNegativeSentiment = call.sentiment !== undefined && call.sentiment < -0.3;
  const myId = useAuthStore((s) => s.user?.id);
  const callCaps = useCallCapabilities(call);
  // Listen from the list, not only from the contact page (where a new user
  // may never look). Same rule as there: a call you are not on, that can be
  // monitored; ObserverControls applies the permission itself.
  const canListenHere = !isConnecting && callCaps.canMonitor
    && call.id != null && Number(call.assigned_agent_id) !== Number(myId)
    // After a takeover the call is theirs by handler, with no assignment.
    && Number(call.handler_agent_id) !== Number(myId);

  // True elapsed time since the call started, derived from the call's start
  // timestamp rather than a counter seeded on mount (call.duration is null
  // while a call is live, and a mount counter restarts at 0:00 whenever the
  // Active Calls tab opens). Prefer answeredAt (when audio began), then
  // createdAt, then startTime; REST ships camelCase, the Call type declares
  // snake_case, so read both. Server timestamps carry no timezone marker;
  // parseServerTime reads them as UTC (a local-time read puts the start hours
  // ahead: a stuck 0:00).
  const startMs = parseServerTime(
    (call as any).answeredAt || (call as any).answered_at
      || call.created_at || (call as any).createdAt || (call as any).startTime,
  );
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (isConnecting) return;
    setNow(Date.now());
    const interval = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(interval);
  }, [isConnecting]);
  const liveDuration = startMs != null
    ? Math.max(0, Math.floor((now - startMs) / 1000))
    : (call.duration || 0);

  const formatDuration = (seconds: number) => {
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${String(secs).padStart(2, '0')}`;
  };

  // 3-tier sentiment dot: clearly negative is red, sliding (mildly negative)
  // is an amber watch, neutral/positive is silent. Connecting (no sentiment
  // yet) is amber.
  const s = call.sentiment;
  const dot: RestraintStatus =
    isConnecting ? 'warning'
    : s == null ? 'neutral'
    : s < -0.3 ? 'error'
    : s < 0 ? 'warning'
    : 'neutral';
  const queueDisplayName = queueSlug ? getQueueDisplayName(queueSlug, queueConfigs) : '';
  // Show the real handler identity: the AI specialist's name (✦ Support AI) for
  // AI legs; human legs fall back to status (we don't carry the agent name here).
  const handler = isAI
    // "Answered by", so the label reads as who is handling the call and never
    // as a description of the caller.
    ? { label: `Answered by ${call.ai_agent_name || 'AI'}`, ai: true }
    : { label: isConnecting ? 'Connecting' : 'Live' };

  return (
    <RailLiveCallRow
      className="group"
      name={contactName}
      tag={contactTag}
      queue={queueDisplayName || undefined}
      handler={handler}
      sentiment={dot}
      duration={isConnecting ? '—:—' : formatDuration(liveDuration)}
      attention={isNegativeSentiment}
      selected={selected}
      onClick={() => onSelectCall(call)}
      trailing={canListenHere ? (
        // Its own click: listening must not also open the contact.
        <span onClick={(e) => e.stopPropagation()} className="inline-flex">
          <ObserverControls
            key={String(call.id)}
            callId={call.id as string | number}
            callType={isAI ? 'ai' : 'human'}
            compact
            listenOnly
          />
        </span>
      ) : undefined}
    />
  );
}

export default ActiveCallsList;

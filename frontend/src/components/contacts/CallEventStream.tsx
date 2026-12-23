/**
 * CallEventStream: real-time event feed for active calls
 *
 * Shows a scrollable, timestamped list of call events as they happen:
 * state changes, hold/unhold, record, play, DTMF, AI tool calls,
 * conference events, sentiment updates, etc.
 *
 * Subscribes to `call_event` socket events.
 */

import React, { useState, useEffect, useRef } from 'react';
import {
  Activity,
  Pause,
  Circle,
  Volume2,
  Hash,
  Headphones,
  Users,
  Bot,
  TrendingUp,
  Phone,
  PhoneOff,
  ArrowRightLeft,
  ChevronDown,
  ChevronUp,
} from 'lucide-react';
import { AI_GLYPH } from '../restraint';
import { parseServerTime } from '../../lib/serverTime';
import { callsApi } from '../../services/api';
import { useSocketContext } from '../../contexts/SocketContext';

interface CallEvent {
  /**
   * Stable per-emit id. A viewer with a call open belongs to both the call
   * room and its workspace room, so the backend's single logical event is
   * delivered to this socket twice; we render the first and drop the echo.
   */
  event_id?: string;
  call_id: number | string;
  /**
   * SignalWire call SID. Backend emits carry both ids: `call_id` is the DB id
   * (what workspace routing keys on) and `call_sid` the SignalWire one. This
   * panel is mounted with the SID, so without this field every event a backend
   * producer keyed by DB id would be filtered out below.
   */
  call_sid?: string | null;
  event_type: string;
  data: Record<string, any>;
  timestamp: string;
}

interface CallEventStreamProps {
  callId: number | string;
  callSid?: string;
  maxEvents?: number;
}

// Every event gets a neutral icon. Color is kept for the few that mean
// something: AI activity (the glyph), recording (red) and a caller who
// sounds negative (amber). See eventSignal.
const EVENT_ICONS: Record<string, React.ElementType> = {
  state_change: Phone,
  hold: Pause,
  record: Circle,
  play: Volume2,
  dtmf: Hash,
  monitor: Headphones,
  conference: Users,
  ai_tool_call: Bot,
  sentiment: TrendingUp,
  transcription: Activity,
  transfer: ArrowRightLeft,
  ended: PhoneOff,
};

function eventSignal(event: CallEvent): 'ai' | 'error' | 'warning' | null {
  const { event_type, data } = event;
  if (event_type === 'ai_tool_call') return 'ai';
  if (event_type === 'record' && (data.action === 'recording' || data.action === 'error')) return 'error';
  if (event_type === 'play' && data.state === 'error') return 'error';
  if (event_type === 'hold' && data.action === 'music_error') return 'error';
  if (event_type === 'hold' && data.action === 'hold') return 'warning';
  if (event_type === 'sentiment') {
    const score = data.score ?? data.sentiment_score;
    if (typeof score === 'number' && score < -0.3) return 'warning';
  }
  return null;
}

function formatEventTime(timestamp: string): string {
  // Server timestamps carry no timezone marker; read them as UTC.
  const date = new Date(parseServerTime(timestamp) ?? Date.now());
  return date.toLocaleTimeString('en-US', {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

function getEventDescription(event: CallEvent): string {
  const { event_type, data } = event;

  switch (event_type) {
    case 'state_change':
      return `Status changed to ${data.status || data.new_status || 'unknown'}`;
    case 'hold':
      if (data.action === 'hold') return `Caller on hold (${data.agent || 'agent'})`;
      if (data.action === 'music_playing') return 'Hold music playing to the caller';
      if (data.action === 'music_error') return "Hold music couldn't play to the caller";
      return `Back from hold (${data.agent || 'agent'})`;
    case 'record':
      if (data.action === 'start') return `Recording requested by ${data.agent || 'agent'}`;
      if (data.action === 'recording') return 'Recording';
      if (data.action === 'saved') return 'Recording saved';
      if (data.action === 'error') return "The recording didn't start";
      return `Recording stopped by ${data.agent || 'agent'}`;
    case 'play':
      if (data.action === 'play_tts') {
        const quoted = data.text ? `"${data.text.length > 60 ? `${data.text.slice(0, 60)}…` : data.text}"` : 'the message';
        if (data.state === 'finished') return `Played to the caller: ${quoted}`;
        if (data.state === 'error') return `Couldn't play to the caller: ${quoted}`;
        return `Sending to the caller: ${quoted}`;
      }
      return `Audio playing: ${data.url || 'file'}`;
    case 'dtmf':
      return `DTMF sent: ${data.digits}`;
    case 'monitor':
      return data.action === 'start'
        ? `${data.agent || 'Supervisor'} started monitoring (${data.monitor_type || 'tap'})`
        : `${data.agent || 'Supervisor'} stopped monitoring`;
    case 'conference':
      if (data.action === 'backup_requested') return `${data.requesting_agent} requested backup agent`;
      if (data.action === 'escalation_requested') return `${data.requesting_agent} escalated to ${data.supervisor}${data.whisper_mode ? ' (whisper)' : ''}`;
      if (data.action === 'participant_joined') return `${data.participant || 'Someone'} joined the conference`;
      if (data.action === 'participant_left') return `${data.participant || 'Someone'} left the conference`;
      return `Conference event: ${data.action || 'update'}`;
    case 'ai_tool_call':
      return `AI called: ${data.function_name || data.tool || 'function'}`;
    case 'sentiment': {
      const score = data.score || data.sentiment_score;
      const label = score > 0.3 ? 'positive' : score < -0.3 ? 'negative' : 'neutral';
      return `Sentiment: ${label} (${typeof score === 'number' ? score.toFixed(2) : score})${data.reason ? ` - ${data.reason}` : ''}`;
    }
    case 'transfer':
      if (data.action === 'transfer') {
        return `${data.from || 'Agent'} transferred the call to ${data.to || 'a colleague'}${data.note ? `: "${data.note}"` : ''}`;
      }
      if (data.action === 'handed_back') return "The transfer didn't go through; the call stayed with its agent";
      if (data.action === 'unanswered') return 'The transfer went unanswered; the call is back in its queue';
      return `Transfer to ${data.destination || data.target || 'agent'}`;
    case 'ended':
      return `Call ended: ${data.reason || 'hangup'}`;
    default:
      return JSON.stringify(data).substring(0, 80);
  }
}

/** One tool call seen twice: read from the call's record and sent live. The
 *  two copies share no id. Both carry the platform's clock for the invocation
 *  (`epoch_time`), which tells two calls of one function apart; a copy
 *  without it is matched on the function and (within seconds) the time it
 *  was recorded. */
function sameToolCall(a: CallEvent, b: CallEvent): boolean {
  if (a.event_type !== 'ai_tool_call' || b.event_type !== 'ai_tool_call') return false;
  if (a.event_id && a.event_id === b.event_id) return true;
  const fromRecord = (e: CallEvent) => String(e.event_id ?? '').startsWith('tool-');
  if (fromRecord(a) === fromRecord(b)) return false;
  if (a.data?.function_name !== b.data?.function_name) return false;
  const [invokedA, invokedB] = [a.data?.epoch_time, b.data?.epoch_time];
  if (invokedA != null && invokedB != null) return invokedA === invokedB;
  const at = (e: CallEvent) => parseServerTime(e.timestamp);
  const [first, second] = [at(a), at(b)];
  return first != null && second != null && Math.abs(first - second) < 5000;
}

export default function CallEventStream({ callId, callSid, maxEvents = 100 }: CallEventStreamProps) {
  const [events, setEvents] = useState<CallEvent[]>([]);
  // Preview switch (localStorage['live.compact'] = '1'): the box starts
  // folded, and a Say line is not listed here: it is in the transcript.
  const compact = (() => { try { return localStorage.getItem('live.compact') === '1'; } catch { return false; } })();
  const [expanded, setExpanded] = useState(!compact);
  const scrollRef = useRef<HTMLDivElement>(null);
  const { socket } = useSocketContext();

  // What the AI had already done when this panel opened. Its tool calls
  // reach us as each AI session ends (the receptionist's at the hand-off), so
  // a call opened after that moment would have none to show and sit on
  // "Waiting for call events" with the routing long done. They are kept with
  // the call:
  // read them once and put them ahead of whatever arrives live.
  useEffect(() => {
    if (!callSid) return;
    let cancelled = false;
    callsApi.getTimeline(callSid)
      .then((response) => {
        if (cancelled) return;
        const earlier: CallEvent[] = (response.data.aiToolCalls ?? [])
          .filter((tool) => tool.functionName && tool.at)
          .map((tool) => ({
            event_id: `tool-${tool.id}`,
            call_id: callId,
            call_sid: callSid,
            event_type: 'ai_tool_call',
            data: {
              function_name: tool.functionName,
              arguments: tool.arguments ?? {},
              epoch_time: tool.epochTime ?? null,
            },
            timestamp: tool.at as string,
          }));
        if (earlier.length === 0) return;
        setEvents((prev) => {
          const fresh = earlier.filter((e) => !prev.some((p) => sameToolCall(p, e)));
          return [...fresh, ...prev].slice(-maxEvents);
        });
      })
      .catch(() => { /* the panel still fills from live events */ });
    return () => { cancelled = true; };
  }, [callId, callSid, maxEvents]);

  useEffect(() => {
    if (!socket) return;

    const handleCallEvent = (event: CallEvent) => {
      // Filter to events for this call, matching on either id the event
      // carries: producers key `call_id` by DB id, this panel is mounted with
      // the SignalWire SID, so neither side alone is enough.
      const eventIds = [event.call_id, event.call_sid]
        .filter(value => value !== null && value !== undefined)
        .map(String);
      const wanted = [callId, callSid]
        .filter(value => value !== null && value !== undefined)
        .map(String);
      if (!eventIds.some(id => wanted.includes(id))) return;

      setEvents(prev => {
        // Drop the room echo. Deliberately inside the state updater rather
        // than a ref: both copies can arrive before a re-render, and `prev`
        // is the only view of the list that is guaranteed current.
        if (event.event_id && prev.some(e => e.event_id === event.event_id)) {
          return prev;
        }
        // Or the copy of it read from the call's record as the panel opened.
        if (prev.some(e => sameToolCall(e, event))) return prev;
        const updated = [...prev, event];
        // Keep only the most recent events
        return updated.slice(-maxEvents);
      });
    };

    socket.on('call_event', handleCallEvent);
    return () => {
      socket.off('call_event', handleCallEvent);
    };
  }, [socket, callId, callSid, maxEvents]);

  // Auto-scroll to bottom on new events
  useEffect(() => {
    if (scrollRef.current && expanded) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [events, expanded]);

  return (
    <div className="mt-3">
      <button
        onClick={() => setExpanded(!expanded)}
        className="flex items-center gap-2 text-[12px] text-ink-muted hover:text-ink transition-colors mb-1"
      >
        {expanded ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
        <span className="font-medium text-ink">Events</span>
        {events.length > 0 && <span>{events.length}</span>}
      </button>

      {expanded && (
        <div
          ref={scrollRef}
          className="max-h-48 overflow-y-auto bg-canvas-raised border border-rule rounded-md py-1"
        >
          {events.length === 0 ? (
            <div className="p-3 text-center text-ink-muted text-[12px]">
              Waiting for call events…
            </div>
          ) : (
            events.map((event, idx) => {
              const Icon = EVENT_ICONS[event.event_type] || Activity;
              const signal = eventSignal(event);
              return (
                <div key={idx} className="flex items-start gap-2.5 px-3 py-1.5">
                  <span className="mono text-[11px] text-ink-muted mt-px shrink-0">
                    {formatEventTime(event.timestamp)}
                  </span>
                  <span className="w-3.5 h-4 flex items-center justify-center shrink-0">
                    {signal === 'ai' ? (
                      <span aria-hidden className="text-[12px] text-ai">{AI_GLYPH}</span>
                    ) : signal ? (
                      <span
                        aria-hidden
                        className={`w-1.5 h-1.5 rounded-full ${signal === 'error' ? 'bg-status-error' : 'bg-status-warning'}`}
                      />
                    ) : (
                      <Icon className="w-3.5 h-3.5 text-ink-muted" />
                    )}
                  </span>
                  <span className="text-[12.5px] text-fg-secondary leading-snug">
                    {getEventDescription(event)}
                  </span>
                </div>
              );
            })
          )}
        </div>
      )}
    </div>
  );
}

import { useState, useEffect, useRef } from 'react';
import { friendlyAgentName, shortAgentName } from '../../lib/agentNames';
import { parseServerTime } from '../../lib/serverTime';
import { useAuthStore } from '../../stores/authStore';
import { TranscriptTurns, type SpeakerName, type TranscriptMarker } from './TranscriptTurns';
import { PhoneIncoming, PhoneOutgoing, Mic, Play, Download, User, Bot } from 'lucide-react';
import { Interaction, CallLeg } from '../../types/callcenter';
import type { CallTimelineResponse } from '../../types/callcenter';
import api, { callsApi } from '../../services/api';
import { logger } from '../../lib/logger';
import { CallTimeline } from './CallTimeline';
import { CallJourney } from './CallJourney';
import { AISummaryDisplay } from './ContactDetailView';
import { SentimentArc, SentimentSegment } from './SentimentArc';
import { WrapUpPanel } from './WrapUpPanel';
import {
  Chip,
  ContextBox,
  type RestraintStatus,
} from '../restraint';

interface CallDetailTabProps {
  interaction: Interaction;
  /** The contact's name for the caller's turns ("Caller" without one). */
  callerName?: string;
  formatDate: (date?: string) => string;
  formatDuration: (seconds?: number) => string;
  /** Optional: parent passes a callback so wrap-up edits propagate to the
   *  surrounding interaction list without a full refetch. */
  onInteractionPatch?: (patch: Partial<Interaction>) => void;
}

/** Why a human-transfer tool resolved to the assistant instead of a queue. */
function fallThroughReason(evidence?: string | null): string {
  switch (evidence) {
    case 'CONFIRM_DECLINED':
      return 'asked to confirm; caller chose the assistant';
    case 'CONFIRM_UNRESOLVED':
      return 'asked twice, answer unclear; assistant by default';
    case 'ABSENT':
      return 'no option named; assistant by default';
    default:
      return 'resolved to the assistant';
  }
}

export function CallDetailTab({
  interaction,
  callerName,
  formatDate,
  formatDuration,
  onInteractionPatch,
}: CallDetailTabProps) {
  const [transcriptions, setTranscriptions] = useState<{
    speaker: string; text: string; timestamp: string; sentiment?: string | null; by?: string; byUserId?: number | null;
  }[]>([]);
  const [legs, setLegs] = useState<CallLeg[]>([]);
  const [isLoadingTranscriptions, setIsLoadingTranscriptions] = useState(true);
  const [timeline, setTimeline] = useState<CallTimelineResponse | null>(null);
  const [isLoadingTimeline, setIsLoadingTimeline] = useState(true);
  const [timelineError, setTimelineError] = useState<string | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);

  // Fetch transcriptions and legs for this call
  useEffect(() => {
    const fetchCallDetails = async () => {
      setIsLoadingTranscriptions(true);
      setIsLoadingTimeline(true);
      setTimelineError(null);
      try {
        const response = await api.get(`/api/calls/${interaction.signalwireCallSid}`);
        const data = response.data.transcriptions || [];
        setTranscriptions(data.map((t: any) => ({
          speaker: t.speaker || 'caller',
          text: t.transcript || t.text,
          timestamp: t.createdAt || t.created_at,
          sentiment: t.sentiment ?? null,
          by: t.keywords?.by,
          byUserId: t.keywords?.by_user_id,
        })));

        try {
          const legsResponse = await api.get(`/api/calls/${interaction.signalwireCallSid}/legs`);
          setLegs(legsResponse.data.legs || []);
        } catch (legsError) {
          logger.debug('No legs data available for this call');
          setLegs([]);
        }

        try {
          const timelineResponse = await callsApi.getTimeline(interaction.signalwireCallSid);
          setTimeline(timelineResponse.data);
        } catch (timelineLoadError) {
          logger.debug('No measured journey data available for this call');
          setTimeline(null);
          setTimelineError('unavailable');
        }
      } catch (error) {
        logger.error('Failed to load call details:', error);
        setTranscriptions([]);
        setLegs([]);
      } finally {
        setIsLoadingTranscriptions(false);
        setIsLoadingTimeline(false);
      }
    };

    fetchCallDetails();
  }, [interaction.signalwireCallSid]);

  // Sentiment score as a Restraint status dot + label (color only signals deviation).
  const sentimentStatus: RestraintStatus | null =
    interaction.sentimentScore == null ? null :
    interaction.sentimentScore > 0.3 ? 'success' :
    interaction.sentimentScore < -0.3 ? 'error' :
    'neutral';

  const directionLabel = interaction.direction === 'inbound' ? 'Inbound call' : 'Outbound call';
  const hasMeasuredJourney = !!timeline && (
    timeline.queueAttempts.length > 0 || timeline.handlingSegments.length > 0
  );
  // Optional on the response: an older backend, or a call that predates the
  // persistence, simply has none.
  const aiToolCalls = timeline?.aiToolCalls ?? [];

  // Transcript names and hand-offs from the measured journey: who the AI or
  // agent was at each moment, and a divider where the call entered a queue.
  const currentUser = useAuthStore((state) => state.user);
  const segments = timeline?.handlingSegments ?? [];
  const legAiName = legs.find((leg) => leg.legType === 'ai_agent' && leg.aiAgentName)?.aiAgentName;
  const aiSessionsByTime = (timeline?.aiSessions ?? [])
    .map((session) => ({ agentName: session.agentName, at: parseServerTime(session.at) }))
    .sort((a, b) => (a.at ?? 0) - (b.at ?? 0));
  const legAgentName = legs.find((leg) => leg.legType === 'human_agent' && leg.userName)?.userName;
  const transcriptNameFor = (role: 'ai' | 'agent', at: number | null): SpeakerName | undefined => {
    const ofRole = segments.filter((segment) => segment.type === (role === 'ai' ? 'ai' : 'human'));
    const during = at == null ? undefined : ofRole.find((segment) => {
      const start = parseServerTime(segment.startedAt);
      const end = parseServerTime(segment.endedAt);
      return start != null && start <= at + 2000 && (end == null || at <= end + 5000);
    });
    const segment = during || ofRole[0];
    if (role === 'ai') {
      const session = at == null ? undefined : [...aiSessionsByTime].reverse()
        .find((entry) => entry.at != null && entry.at <= at + 2000);
      return {
        name: shortAgentName(
          session?.agentName || segment?.aiAgentName || legAiName || interaction.aiAgentName || 'AI',
        ),
      };
    }
    const name = segment?.agentName || legAgentName || 'Agent';
    const you = !!currentUser && (name === currentUser.name || name === currentUser.email);
    return { name, you };
  };
  const queueAttempts = timeline?.queueAttempts ?? [];
  const transcriptMarkers: TranscriptMarker[] = queueAttempts.map((attempt) => {
    const parts = [`Transferred to ${attempt.queueDisplayName || attempt.queueSlug}`];
    if (attempt.waitSeconds != null) parts.push(`waited ${formatDuration(attempt.waitSeconds)}`);
    if (attempt.acceptedAgentName) parts.push(`${attempt.acceptedAgentName} answered`);
    else if (attempt.exitReason === 'abandoned') parts.push('caller hung up');
    return { at: parseServerTime(attempt.enteredAt), label: parts.join(' · ') };
  });
  // The "took over" marker repeats what an answered transfer already says.
  const transcriptLines = queueAttempts.some((attempt) => attempt.acceptedAgentName)
    ? transcriptions.filter((entry) => entry.speaker !== 'system')
    : transcriptions;
  const aiTransfers = timeline?.aiTransfers ?? [];
  const aiSessions = timeline?.aiSessions ?? [];
  const extraClips = (interaction.recordingClips ?? [])
    .filter((clip) => clip.url && clip.url !== interaction.recordingUrl);

  return (
    /* Flows naturally; the parent tab pane (overflow-y-auto) does the scrolling,
       like the History/Notes tabs, so the telemetry and the Wrap-up panel are
       never squeezed into an internal-scroll window or clipped. */
    <div className="flex flex-col bg-canvas min-h-full">
      {/* Header: handler progression chip flow */}
      <div className="px-5 py-4 border-b border-rule">
        <div className="flex items-center gap-3 flex-wrap">
          {/* Direction glyph */}
          <div className="w-9 h-9 rounded-md border border-rule-strong bg-canvas-raised flex items-center justify-center text-ink-muted flex-shrink-0">
            {interaction.direction === 'inbound'
              ? <PhoneIncoming className="w-4 h-4" />
              : <PhoneOutgoing className="w-4 h-4" />}
          </div>

          <div className="min-w-0">
            <div className="text-[15px] font-semibold text-ink leading-none">{directionLabel}</div>
            <div className="mono text-[11.5px] text-ink-dim mt-1">
              {formatDate(interaction.createdAt)} · {formatDuration(interaction.duration)}
            </div>
          </div>

          {/* Handler chain: AI agent, then human; status + sentiment */}
          <div className="flex items-center gap-2 flex-wrap ml-auto">
            {interaction.handlerType === 'ai' && (
              <Chip ai>{interaction.aiAgentName || 'AI Agent'}</Chip>
            )}
            {legs.length > 1 && <span className="text-ink-dim text-xs">→</span>}
            {interaction.handlerType !== 'ai' && (
              <Chip>
                <User className="w-3 h-3" />
                Human agent
              </Chip>
            )}
            {interaction.status && (
              <Chip
                dot={
                  interaction.status === 'completed' ? 'success'
                  : interaction.status === 'failed' || interaction.status === 'abandoned' ? 'error'
                  : 'neutral'
                }
                className="capitalize"
              >
                {interaction.status.replace(/_/g, ' ')}
              </Chip>
            )}
            {sentimentStatus && (
              <Chip dot={sentimentStatus}>
                {interaction.sentimentScore! > 0 ? '+' : ''}{interaction.sentimentScore!.toFixed(1)}
              </Chip>
            )}
          </div>
        </div>

        {/* AI Summary */}
        {interaction.summary && (
          <div className="mt-3 border border-rule rounded-lg bg-canvas-raised p-3">
            <div className="text-[11px] font-medium text-ink-dim mb-1">AI summary</div>
            <div className="text-sm text-ink-muted leading-relaxed">
              <AISummaryDisplay summary={interaction.summary} />
            </div>
          </div>
        )}
      </div>

      {/* Two-column body: transcript (left) + telemetry (right). The transcript
          is just a chat log, so it's a comfortable reading column, not the
          dominant surface. Telemetry (recording, timeline, sentiment, wrap-up)
          gets the larger share rather than being squeezed into a 320px margin. */}
      <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,1.15fr)] gap-4 p-5 items-stretch">
        {/* Left: transcript feed (caps at a readable height; scrolls internally
            for long transcripts, the page scrolls for everything else). */}
        <div className="border border-rule rounded-lg bg-canvas-raised flex flex-col overflow-hidden">
          <div className="flex items-center justify-between px-4 h-10 border-b border-rule flex-shrink-0">
            <span className="text-[13px] font-semibold text-ink">Transcript</span>
            {transcriptions.length > 0 && (
              <span className="text-[11px] font-medium text-ink-dim">{transcriptions.length} utterances</span>
            )}
          </div>
          <div className="flex-1 overflow-y-auto px-4 py-2 min-h-0">
            {isLoadingTranscriptions ? (
              <div className="flex items-center justify-center h-32 text-ink-dim text-sm gap-2">
                <div className="animate-spin w-4 h-4 border-2 border-ink-dim border-t-transparent rounded-full" />
                Loading transcription…
              </div>
            ) : transcriptions.length > 0 ? (
              <div>
                <TranscriptTurns
                  lines={transcriptLines}
                  currentUserId={currentUser?.id}
                  markers={transcriptMarkers}
                  callerName={callerName}
                  nameFor={transcriptNameFor}
                />
                <div ref={scrollRef} />
              </div>
            ) : (
              <div className="flex flex-col items-center justify-center h-32 text-center text-ink-dim">
                <Mic className="w-6 h-6 mb-2 opacity-50" />
                <p className="text-sm">No transcription available for this call</p>
              </div>
            )}
          </div>
        </div>

        {/* Right: telemetry (recording, timeline, sentiment, wrap-up). Flows
            fully (no internal scroll/clip); the page scrolls to reveal all of it. */}
        <div className="flex flex-col gap-3">
          {/* Recording */}
          {interaction.recordingUrl && (
            <div className="border border-rule rounded-lg bg-canvas-raised p-3">
              <div className="flex items-center justify-between mb-2">
                <span className="inline-flex items-center gap-1.5 text-[12.5px] font-semibold text-ink">
                  <Play className="w-3.5 h-3.5 text-ink-muted" />
                  Recording
                </span>
                <a
                  href={interaction.recordingUrl}
                  download
                  className="inline-flex items-center gap-1.5 text-xs text-ink-dim hover:text-ink transition-colors"
                  title="Download recording"
                >
                  <Download className="w-3.5 h-3.5" />
                  Download
                </a>
              </div>
              <audio
                controls
                preload="metadata"
                className="w-full h-9"
              >
                <source src={interaction.recordingUrl} type="audio/mpeg" />
                <source src={interaction.recordingUrl} type="audio/wav" />
                Your browser doesn&apos;t support audio playback.
              </audio>
              <div className="mt-2 mono text-xs text-ink-dim">
                Duration: {formatDuration(interaction.duration)}
              </div>
            </div>
          )}

          {/* Clips the agent made with Record, besides the call's recording */}
          {extraClips.length > 0 && (
            <div className="border border-rule rounded-lg bg-canvas-raised p-3">
              <span className="inline-flex items-center gap-1.5 mb-2 text-[12.5px] font-semibold text-ink">
                <Mic className="w-3.5 h-3.5 text-ink-muted" />
                {extraClips.length === 1 ? 'Clip recorded on the call' : 'Clips recorded on the call'}
              </span>
              <div className="flex flex-col gap-2">
                {extraClips.map((clip) => (
                  <div key={clip.url} className="flex items-center gap-2">
                    <audio controls preload="metadata" className="w-full h-9">
                      <source src={clip.url} type="audio/mpeg" />
                      <source src={clip.url} type="audio/wav" />
                      Your browser doesn&apos;t support audio playback.
                    </audio>
                    <a
                      href={clip.url}
                      download
                      className="shrink-0 text-ink-dim hover:text-ink transition-colors"
                      title="Download clip"
                    >
                      <Download className="w-3.5 h-3.5" />
                    </a>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Call metadata grid */}
          <ContextBox
            title="Details"
            items={[
              { key: 'From', value: <span className="mono">{interaction.fromNumber || '—'}</span> },
              { key: 'To', value: <span className="mono">{interaction.destination || '—'}</span> },
              { key: 'Status', value: <span className="capitalize">{interaction.status || '—'}</span> },
              { key: 'Handler', value: <span className="capitalize">{interaction.handlerType || '—'}</span> },
            ]}
          />

          {/* Measured journey; a call without one falls back to its handler legs. */}
          {(isLoadingTimeline || hasMeasuredJourney || legs.length === 0) && (
            <CallJourney
              timeline={timeline}
              isLoading={isLoadingTimeline}
              error={timelineError}
            />
          )}
          {!isLoadingTimeline && !hasMeasuredJourney && legs.length > 0 && (
            <div className="border border-rule rounded-lg bg-canvas-raised p-3">
              <div className="text-[12.5px] font-semibold text-ink mb-2">Handler journey</div>
              <CallTimeline
                legs={legs}
                showHeading={false}
                callEnded={!!interaction.endedAt || ['completed', 'ended', 'failed', 'abandoned', 'no_answer', 'missed', 'canceled'].includes(interaction.status || '')}
              />
            </div>
          )}

          {/* AI tool calls. The Event Stream renders these live, but only
              while the call is open: and the always-on producer emits them
              as the AI session ends, which for an AI-only call is when that
              panel goes away. This is where they are actually readable. */}
          {aiToolCalls.length > 0 && (
            <div className="border border-rule rounded-lg bg-canvas-raised p-3">
              <div className="flex items-center gap-1.5 mb-2">
                <Bot className="w-3.5 h-3.5 text-purple-400" />
                <span className="text-[12.5px] font-semibold text-ink">AI tool calls</span>
                <span className="text-[11px] text-ink-subtle">({aiToolCalls.length})</span>
              </div>
              <ul className="space-y-1.5">
                {aiToolCalls.map(tool => {
                  const args = Object.entries(tool.arguments || {});
                  return (
                    <li key={tool.id} className="text-[12px]">
                      <span className="mono text-ink">{tool.functionName || 'unknown'}</span>
                      {args.length > 0 && (
                        <span className="text-ink-subtle">
                          {' '}
                          {args
                            .map(([key, value]) => `${key}: ${typeof value === 'string' ? value : JSON.stringify(value)}`)
                            .join(', ')}
                        </span>
                      )}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          {/* Where each transfer actually sent the caller. Distinct from the
              tool list above: that says which tool the model called, this
              says where the caller went (transfer_to_human can resolve to
              the assistant when nobody was named). */}
          {aiTransfers.length > 0 && (
            <div className="border border-rule rounded-lg bg-canvas-raised p-3">
              <div className="flex items-center gap-1.5 mb-2">
                <Bot className="w-3.5 h-3.5 text-purple-400" />
                <span className="text-[12.5px] font-semibold text-ink">Transfers</span>
                <span className="text-[11px] text-ink-subtle">({aiTransfers.length})</span>
              </div>
              <ol className="space-y-1.5">
                {aiTransfers.map((hop, index) => (
                  <li key={hop.id} className="text-[12px] flex items-baseline gap-2">
                    <span className="mono text-ink-subtle">{index + 1}.</span>
                    <span className="text-ink">
                      {hop.target === 'ai_specialist' ? 'AI specialist' : 'Human queue'}
                      {hop.department ? ` · ${hop.department}` : ''}
                    </span>
                    <span className="mono text-ink-subtle">
                      via {hop.tool || 'unknown'}
                      {hop.fellThrough ? ` (${fallThroughReason(hop.evidence)})` : ''}
                    </span>
                  </li>
                ))}
              </ol>
            </div>
          )}

          {/* Which AI agents took the call, in order; each one registered
              itself when it rendered. The receiving side's record; Transfers
              above is the sending side's. */}
          {aiSessions.length > 0 && (
            <div className="border border-rule rounded-lg bg-canvas-raised p-3">
              <div className="flex items-center gap-1.5 mb-2">
                <Bot className="w-3.5 h-3.5 text-purple-400" />
                <span className="text-[12.5px] font-semibold text-ink">AI sessions</span>
                <span className="text-[11px] text-ink-subtle">({aiSessions.length})</span>
              </div>
              <div className="text-[12px] text-ink flex flex-wrap items-baseline gap-x-2 gap-y-1">
                {aiSessions.map((session, index) => (
                  <span key={session.id} className="inline-flex items-baseline gap-2">
                    {index > 0 && <span className="text-ink-subtle">→</span>}
                    <span className="mono">{friendlyAgentName(session.agentName)}</span>
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Sentiment arc */}
          {!isLoadingTranscriptions && (
            <div className="border border-rule rounded-lg bg-canvas-raised p-3">
              <SentimentArc
                segments={transcriptions as SentimentSegment[]}
                overallScore={interaction.sentimentScore}
              />
            </div>
          )}

          {/* Wrap-up panel: only renders for ended/wrapping calls */}
          <WrapUpPanel interaction={interaction} onUpdate={onInteractionPatch} />
        </div>
      </div>
    </div>
  );
}

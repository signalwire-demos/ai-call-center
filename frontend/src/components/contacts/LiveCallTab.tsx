import { useState, useEffect, useRef } from 'react';
import { DemoTip, HowItWorks, useDemoTip } from '@private';
import { usePageTourStore } from '../../stores/pageTourStore';
import { PhoneOutgoing, Bot, Mic, Send, AlertCircle, TrendingUp, TrendingDown, Minus, Languages } from 'lucide-react';
import { TranscriptionMessage } from '../../types/callcenter';
import api from '../../services/api';
import { logger } from '../../lib/logger';
import { AgentContextCard, hasContext } from '../shared/AgentContextCard';
import CallEventStream from './CallEventStream';
import { TranscriptTurns } from './TranscriptTurns';
import { shortAgentName } from '../../lib/agentNames';
import { useAuthStore } from '../../stores/authStore';
import {
  Chip,
  TemplatePill,
  AI_GLYPH,
  type RestraintStatus,
} from '../restraint';

export interface AIContext {
  customer_name?: string;
  account_number?: string;
  reason?: string;
  issue?: string;
  issue_description?: string;
  urgency?: string;
  priority?: number;
  department?: string;
  interest?: string;
  company?: string;
  budget?: string;
  error_message?: string;
  additional_info?: string;
  ai_summary?: string;
  source_agent?: string;
  preferred_handling?: 'ai' | 'human';
  queue?: string;
  global_data?: Record<string, any>;
}

export interface SentimentData {
  score: number;       // -1.0 to 1.0
  reason?: string;     // What triggered the change
  timestamp?: string;  // ISO timestamp
}

interface LiveCallTabProps {
  transcription: TranscriptionMessage[];
  isAICall: boolean;
  callSid?: string;
  callDuration?: number;
  callState?: 'idle' | 'ringing' | 'active' | 'ending';
  isOutboundCallInProgress?: boolean;
  aiContext?: AIContext;
  sentiment?: SentimentData | null;
  /** Whether this user may send the AI an instruction mid-call. */
  canSteerAI?: boolean;
  /** A hint on the page above (Listen) is showing first: this tab's wait. */
  holdHints?: boolean;
  /** Set when routing could not find an agent who speaks the caller's
   *  language and started live translation instead. The agent needs to know:
   *  translated turns arrive with a delay, and an agent who does not expect
   *  it talks over the caller. */
  needsTranslation?: boolean;
  callerLanguage?: string;
  /** The contact's name for the caller's turns. */
  callerName?: string;
  /** The AI agent on the call, for its turns. */
  aiAgentName?: string;
  /** When the viewer's own leg started, if they are the call's assigned
   *  agent. Agent lines from then on are theirs; earlier ones (another agent
   *  before a transfer) and any when unset read "Agent". */
  selfSince?: number | null;
}

function SentimentIndicator({ sentiment }: { sentiment: SentimentData }) {
  const score = sentiment.score;
  const label = score > 0.3 ? 'Positive' : score < -0.3 ? 'Negative' : 'Neutral';
  const Icon = score > 0.3 ? TrendingUp : score < -0.3 ? TrendingDown : Minus;
  // Restraint: one neutral chip; meaning carried by the status dot, not a hue wash.
  const dot: RestraintStatus = score > 0.3 ? 'success' : score < -0.3 ? 'error' : 'neutral';

  return (
    <Chip dot={dot} title={sentiment.reason || label}>
      <Icon className="w-2.5 h-2.5" />
      <span>{label}</span>
      <span className="text-ink-dim">({score > 0 ? '+' : ''}{score.toFixed(1)})</span>
    </Chip>
  );
}

/** How long a first-visit hint stays before the next one takes over. */
const TOUR_STEP_MS = 6000;

export function LiveCallTab({
  needsTranslation,
  callerLanguage,
  transcription,
  isAICall,
  callSid,
  callState,
  isOutboundCallInProgress,
  aiContext,
  sentiment,
  canSteerAI = true,
  holdHints = false,
  callerName,
  aiAgentName,
  selfSince,
}: LiveCallTabProps) {
  const currentUser = useAuthStore((state) => state.user);
  const [systemMessage, setSystemMessage] = useState('');
  const [isSending, setIsSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState(false);
  const transcriptionContainerRef = useRef<HTMLDivElement>(null);

  // New lines keep the transcript at its end, unless the agent has scrolled
  // up to read something earlier: then it stays where they put it.
  const followingRef = useRef(true);
  useEffect(() => {
    const container = transcriptionContainerRef.current;
    if (container && followingRef.current) {
      container.scrollTop = container.scrollHeight;
    }
  }, [transcription]);

  const quickTemplates = [
    { label: 'Offer Discount', message: 'The customer qualifies for a 20% discount. Offer this to help close the sale.' },
    { label: 'Transfer to Human', message: 'This customer needs specialized help. Transfer them to a human agent now.' },
    { label: 'Apologize', message: 'Acknowledge the customer\'s frustration with empathy and apologize for any inconvenience.' },
    { label: 'Gather Details', message: 'Ask more specific questions to better understand the customer\'s needs.' },
  ];

  const sendSystemMessage = async () => {
    if (!systemMessage.trim()) return;
    if (!callSid) {
      setError('No active call SID available');
      return;
    }

    setIsSending(true);
    setError(null);
    setSuccess(false);

    try {
      await api.post('/api/ai/inject-message', {
        call_id: callSid,
        message: systemMessage,
        role: 'system'
      });

      setSuccess(true);
      setSystemMessage('');
      setTimeout(() => setSuccess(false), 3000);
    } catch (err: any) {
      logger.error('[AI Message] Failed:', err.response?.data || err);
      setError(err.response?.data?.error || 'Failed to send message to AI agent');
    } finally {
      setIsSending(false);
    }
  };

  const getStatusDisplay = (): { text: string; dot: RestraintStatus } => {
    if (isOutboundCallInProgress) {
      if (callState === 'ringing') return { text: 'Calling', dot: 'warning' };
      if (callState === 'ending') return { text: 'Ending', dot: 'neutral' };
    }
    if (callState === 'active') return { text: 'Connected', dot: 'success' };
    return { text: 'Recording', dot: 'success' };
  };

  const status = getStatusDisplay();

  // Hosted first visit: a hint on each box of this page in turn, in the
  // order the boxes come to mean something on a call that has just started:
  // the conversation first, the AI's steps and what it learned last, since
  // those are empty until the call has gone somewhere. Each moves on when
  // closed or after TOUR_STEP_MS.
  const summaryTip = useDemoTip('demo-page-summary');
  const eventsTip = useDemoTip('demo-page-events');
  const transcriptTip = useDemoTip('demo-page-transcript');
  const whisperTip = useDemoTip('demo-page-whisper');
  // The Assist rail's hint is drawn by the rail, but its turn is decided
  // here: second, while the call is new, since it is the part of the screen
  // working for the person who just answered.
  const assistTip = useDemoTip('demo-assist');
  const assistOnScreen = usePageTourStore((s) => s.assistOnScreen);
  // The hints the page shows once these are done. A summary that arrives
  // after the hand-off waits for them: it does not cut in on one of them.
  const takeOverTip = useDemoTip('demo-take-over');
  const tabsTip = useDemoTip('demo-page-tabs');
  const handedOff = useRef(false);
  const summaryMayShow = !handedOff.current || (!takeOverTip.shouldShow && !tabsTip.shouldShow);
  // Only ever forwards: a summary that arrives once the receptionist has
  // finished does not pull the tour back from a later box, or reopen it.
  const tourOrder = [
    { step: 'transcript', ready: transcriptTip.shouldShow },
    { step: 'assist', ready: assistOnScreen && !isAICall && assistTip.shouldShow },
    // Only for someone who can send one: the endpoint refuses the rest.
    { step: 'whisper', ready: isAICall && Boolean(callSid) && canSteerAI && whisperTip.shouldShow },
    { step: 'events', ready: Boolean(callSid) && eventsTip.shouldShow },
    { step: 'summary', ready: hasContext(aiContext) && summaryTip.shouldShow && summaryMayShow },
  ] as const;
  const tourReached = useRef(0);
  const tourIndex = holdHints ? -1
    : tourOrder.findIndex((s, i) => i >= tourReached.current && s.ready);
  if (tourIndex >= 0) tourReached.current = tourIndex;
  // The sequence only goes forwards, but the Assist rail can open after its
  // turn has passed (the visitor takes over a call the AI had): its hint
  // then follows the others, once, without replaying any of them.
  const assistIsLate = tourIndex < 0 && !holdHints && tourOrder[1].ready;
  const tourStep = tourIndex >= 0 ? tourOrder[tourIndex].step : assistIsLate ? 'assist' : null;
  if (tourStep === null && !holdHints) handedOff.current = true;
  // The box being pointed at is brought into view: its hint is on a timer,
  // and one below the fold would run out unseen.
  const tourAnchors = useRef<Record<string, HTMLSpanElement | null>>({});
  useEffect(() => {
    const anchor = tourStep ? tourAnchors.current[tourStep] : null;
    if (!anchor) return;
    // Only the pane this tab scrolls in. scrollIntoView also shifts every
    // clipped ancestor up to the page, which would leave a blank block on
    // screen where the desk was pushed out of its frame.
    let pane = anchor.parentElement;
    while (pane && !/(auto|scroll)/.test(getComputedStyle(pane).overflowY)) pane = pane.parentElement;
    if (!pane) return;
    const paneBox = pane.getBoundingClientRect();
    // The page is zoomed: rects are in screen pixels, scrollTop is not.
    const zoom = pane.offsetHeight ? paneBox.height / pane.offsetHeight : 1;
    const offset = (anchor.getBoundingClientRect().top - paneBox.top) / (zoom || 1);
    pane.scrollTo({ top: Math.max(0, pane.scrollTop + offset - pane.clientHeight / 3), behavior: 'smooth' });
  }, [tourStep]);
  // The page's own hint (Take over) waits for these, including a summary
  // that only arrives once the receptionist has finished.
  const setPointing = usePageTourStore((s) => s.setPointing);
  const setPointingAtAssist = usePageTourStore((s) => s.setPointingAtAssist);
  useEffect(() => {
    setPointing(tourStep !== null);
    setPointingAtAssist(tourStep === 'assist');
    return () => {
      setPointing(false);
      setPointingAtAssist(false);
    };
  }, [tourStep, setPointing, setPointingAtAssist]);

  return (
    <div className="flex flex-col min-h-full">
      {/* AI Message Controls. First on the page, right under the call's own
          controls, which it belongs with. */}
      {isAICall && (
        <div className="relative mx-5 mt-4 border border-rule rounded-lg bg-canvas-raised px-3.5 py-3">
          <span ref={(el) => { tourAnchors.current.whisper = el; }} className="absolute left-4 bottom-0 h-0 w-0">
            <DemoTip
              id="demo-page-whisper"
              show={tourStep === 'whisper'}
              title="Steer the AI mid-call"
              body="Type an instruction here and the AI follows it on its next turn. The caller never hears you. Try one of the ready-made ones."
              placement="bottom-start"
              autoAdvanceMs={TOUR_STEP_MS}
            />
          </span>
          <div className="flex items-center gap-2 mb-3">
            <span aria-hidden className="text-ai">{AI_GLYPH}</span>
            <span className="text-[12.5px] font-semibold text-ink">Whisper to AI</span>
            <span className="text-[11.5px] text-ink-dim ml-1">
              Inject a system instruction mid-call.
            </span>
            <HowItWorks feature="steer-ai" name="Whisper to AI" className="ml-auto" />
          </div>

          <div className="flex flex-wrap gap-1.5 mb-3">
            {quickTemplates.map((template, idx) => (
              <TemplatePill
                key={idx}
                onClick={() => setSystemMessage(template.message)}
                disabled={isSending}
                className="disabled:opacity-50"
              >
                {template.label}
              </TemplatePill>
            ))}
          </div>

          <div className="flex gap-2">
            <input
              type="text"
              value={systemMessage}
              onChange={(e) => setSystemMessage(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') sendSystemMessage(); }}
              placeholder="Tell the AI what to do next…"
              className="input flex-1"
              disabled={isSending}
            />
            <button
              onClick={sendSystemMessage}
              disabled={!systemMessage.trim() || isSending}
              className="btn-primary disabled:opacity-50"
            >
              {isSending ? (
                <div className="animate-spin rounded-full h-3.5 w-3.5 border-2 border-white border-t-transparent" />
              ) : (
                <Send className="w-3.5 h-3.5" />
              )}
              Send
            </button>
          </div>

          {error && (
            <div className="mt-2 p-2 bg-canvas-raised border border-urgent rounded text-[11.5px] text-urgent-soft flex items-center gap-2">
              <AlertCircle className="w-3 h-3 flex-shrink-0" />
              {error}
            </div>
          )}
          {success && (
            <div className="mt-2 p-2 bg-canvas-raised border border-live rounded text-[11.5px] text-live-soft flex items-center gap-2">
              <Bot className="w-3 h-3 flex-shrink-0" />
              Whisper delivered to the AI.
            </div>
          )}
        </div>
      )}

      {/* AI Context Panel. Its hint, and the event stream's below, hang from
          the right of the panel: from the left they sat on the very rows
          they were describing. */}
      {hasContext(aiContext) && (
        <div className="relative px-5 pt-4">
          <AgentContextCard
            context={aiContext!}
            variant="full"
            collapsible
            headerExtra={<HowItWorks feature="handoff-context" name="the triage summary" />}
            // While the AI still has the call nothing has been handed off:
            // the line is what it has gathered so far. Once a person has the
            // call it is the hand-off, and the AI's part is the top of this
            // transcript.
            inProgress={isAICall}
            onReadConversation={
              !isAICall && transcription.some((line) => line.speaker === 'ai')
                ? () => { followingRef.current = false; transcriptionContainerRef.current?.scrollTo({ top: 0 }); }
                : undefined
            }
          />
          <span ref={(el) => { tourAnchors.current.summary = el; }} className="absolute right-24 top-14 h-0 w-0">
            <DemoTip
              id="demo-page-summary"
              show={tourStep === 'summary'}
              title="What the AI learned"
              body="Who is calling and why, gathered by the receptionist before it handed the call on."
              placement="bottom-end"
              autoAdvanceMs={TOUR_STEP_MS}
            />
          </span>
        </div>
      )}

      {/* Call Event Stream */}
      {callSid && (
        <div className="relative px-5 pt-3">
          {/* Keyed by call: one call's events never show under another. */}
          <CallEventStream key={callSid} callId={callSid} callSid={callSid} />
          <HowItWorks feature="ai-events" name="the event list" className="absolute right-5 top-3.5" />
          <span ref={(el) => { tourAnchors.current.events = el; }} className="absolute right-24 top-11 h-0 w-0">
            <DemoTip
              id="demo-page-events"
              show={tourStep === 'events'}
              title="What the AI did"
              body="Each step the AI took on this call: routing, lookups, the hand-off. They arrive as the AI hands the call over."
              placement="bottom-end"
              autoAdvanceMs={TOUR_STEP_MS}
            />
          </span>
        </div>
      )}

      {/* Live Transcription. Its hint sits to the left, over the list rail,
          pointing at the box: under the heading it covered the first lines
          of the conversation it was about. */}
      <div className="relative flex flex-col">
        <span ref={(el) => { tourAnchors.current.transcript = el; }} className="absolute left-5 top-[72px] z-20 h-0 w-0">
          <DemoTip
            id="demo-page-transcript"
            show={tourStep === 'transcript'}
            title="The conversation, live"
            body="Both sides of the call, written out as they speak. You can follow a call without listening to it."
            placement="left"
            tone="live"
            autoAdvanceMs={TOUR_STEP_MS}
          />
        </span>
        <div className="flex items-center justify-between px-5 h-11 border-b border-rule bg-canvas sticky top-0 z-10">
          <div>
            <div className="text-[11px] font-medium text-ink-dim mb-0.5">
              {isOutboundCallInProgress && callState === 'ringing' ? 'Outbound call' : 'Live feed'}
            </div>
            <h3 className="text-[13.5px] font-semibold text-ink leading-none">
              {isAICall ? 'The AI is speaking with the caller' : 'Transcription'}
            </h3>
          </div>
          <div className="flex items-center gap-2">
            {needsTranslation && (
              <Chip
                dot="warning"
                title={
                  `This caller speaks ${callerLanguage || 'another language'} and no agent ` +
                  'who speaks it was available. The call is being translated in ' +
                  'both directions, so expect a short delay before each reply. ' +
                  'Let the caller finish before you respond.'
                }
              >
                <Languages className="w-3 h-3" />
                <span>Translated{callerLanguage ? ` · ${callerLanguage}` : ''}</span>
              </Chip>
            )}
            <HowItWorks feature="transcript" name="the live transcript" />
            {sentiment && <SentimentIndicator sentiment={sentiment} />}
            <Chip dot={status.dot}>{status.text}</Chip>
            {status.text === 'Recording' && (
              <HowItWorks feature="record-script" name="the recording" />
            )}
          </div>
        </div>
        <div className="px-5 pt-4 pb-5">
          <div
            ref={transcriptionContainerRef}
            onScroll={(e) => {
              const el = e.currentTarget;
              followingRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
            }}
            className="relative bg-canvas-sunken border border-rule rounded-md min-h-[320px] max-h-[440px] overflow-y-auto p-5"
          >
            {isOutboundCallInProgress && callState === 'ringing' && transcription.length === 0 ? (
              <div className="flex items-center justify-center h-64">
                <div className="text-center">
                  <PhoneOutgoing className="w-6 h-6 mx-auto mb-3 text-wait-soft animate-pulse" />
                  <p className="font-display text-[22px] text-wait-soft leading-none">Calling…</p>
                  <p className="text-[12px] text-ink-dim mt-2 mono uppercase tracking-wider">Waiting for answer</p>
                </div>
              </div>
            ) : transcription.length > 0 ? (
              <TranscriptTurns
                live
                lines={transcription.map((entry, idx) => ({
                  key: entry.id || idx,
                  speaker: entry.speaker,
                  text: entry.text,
                  timestamp: entry.timestamp,
                  by: entry.by,
                  byUserId: entry.byUserId,
                }))}
                currentUserId={currentUser?.id}
                callerName={callerName}
                nameFor={(role, at) => (
                  role === 'ai'
                    ? { name: shortAgentName(aiAgentName || 'AI') }
                    : selfSince != null && at != null && at >= selfSince - 2000
                      ? { name: currentUser?.name || currentUser?.email || 'You', you: true }
                      : { name: 'Agent' }
                )}
              />
            ) : (
              <div className="flex items-center justify-center h-64">
                <div className="text-center">
                  <Mic className="w-5 h-5 mx-auto mb-3 text-ink-faint" />
                  <p className="font-display text-[20px] text-ink-muted leading-none">Listening…</p>
                  <p className="text-[12px] text-ink-dim mt-2 mono uppercase tracking-wider">
                    Transcript will stream here
                  </p>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

import { useEffect, useMemo, useRef, useState } from 'react';
import { AlertCircle, ChevronDown, ChevronRight, Copy, MessageSquare, PanelRightClose, Search, Send } from 'lucide-react';
import api, { AssistRailSettings, CoachMode } from '../../services/api';
import websocket from '../../services/websocket';
import { logger } from '../../lib/logger';
import { isAdminSurface } from '../../lib/roles';
import { useAuthStore } from '../../stores/authStore';
import { SegmentedModeControl, AI_GLYPH } from '../restraint';
import { useAssistAvailability } from './useAssistAvailability';
import { PanelBody, PanelTabs, confirmLabel, panelWaits, type AssistPanel, type AssistPanels } from './AssistWidget';
import { usePageTourStore } from '../../stores/pageTourStore';
import { DemoTip } from '@private';

// Agent Assist rail: the AI coach (SignalWire ai_sidecar) and the knowledge
// base search, in one column beside the live call. The coach listens to both
// sides of the call; what it says arrives as `coaching_suggestion` socket
// events (backend/app/api/webhooks.py:sidecar_events) and is kept here as a
// log, oldest first. What its tools open (an order, a return to confirm) is
// in the widget beside the rail (AssistWidget.tsx); the log has a line for
// each that brings its tab forward.

interface AssistEvent {
  id: string;
  /** The server's id for it, which a revision names to replace it. */
  serverId?: string;
  kind: 'insight' | 'ask_answer' | 'tool_result' | 'error';
  text: string;
  receivedAt: number;           // ms epoch, when this browser received it
  question?: string;            // ask_answer: the question it answers
  toolLabel?: string;           // tool_result: e.g. 'Knowledge base'
  toolQuery?: string;           // tool_result: what was searched
  toolFacts?: { source: string; text: string }[];
}

interface FactbookResult {
  content: string;
  filename: string;
  section: string;
  score: number;
}

// Requests go to /coach/suggest: the coach is poked with the question and
// its prompt says an agent request is always answered, so the next
// suggestion is the answer, in either mode. If nothing arrives in time the
// rail stops waiting and says so.
const SUGGEST_NEXT = 'What should I say or do next?';
const ANSWER_TIMEOUT_MS = 25000;
const QUICK_ASKS = [
  { label: 'Suggest next', question: SUGGEST_NEXT },
  { label: 'Summarize so far', question: 'Summarize the call so far in two sentences.' },
  { label: 'Handle the objection', question: "How should I handle the customer's latest objection?" },
];

const KINDS = new Set(['insight', 'ask_answer', 'tool_result', 'error']);
const COLLAPSED_KEY = 'assist-rail-collapsed';
const MODE_LABELS: Record<CoachMode, string> = { off: 'Off', on_request: 'On request', auto: 'Auto' };
// How long the rail waits for another request's coach change to finish.
const START_POLL_MS = 1000;
const START_POLL_TRIES = 15;

/** The agent's own collapsed/expanded choice in this browser, or null if
 *  they never made one. */
function readCollapsedChoice(): boolean | null {
  try {
    const stored = localStorage.getItem(COLLAPSED_KEY);
    return stored === '1' ? true : stored === '0' ? false : null;
  } catch {
    return null;
  }
}

function timeOf(ms: number) {
  return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

interface AssistRailProps {
  callSid: string;
  /** What Assist's tools have opened on this call, for the log's lines. */
  panels?: AssistPanels;
  /** Tells the page when the rail folds away, so the widget folds with it. */
  onCollapsedChange?: (collapsed: boolean) => void;
  /** Tells the page whether Assist is on for the call, so the widget has
   *  its place from the start and not only once a tool has run. */
  onAttachedChange?: (attached: boolean) => void;
  /** One pane instead of two: Assist's conversation is the first tab, what
   *  it opens are the tabs after it, and its latest suggestion stays in
   *  view beside whichever of those is open. */
  unified?: boolean;
}

export function AssistRail({ callSid, panels, onCollapsedChange, onAttachedChange, unified = true }: AssistRailProps) {
  const [modeOpen, setModeOpen] = useState(false);
  const [latestOpen, setLatestOpen] = useState(false);
  useEffect(() => {
    if (!modeOpen) return;
    const close = () => setModeOpen(false);
    window.addEventListener('pointerdown', close);
    return () => window.removeEventListener('pointerdown', close);
  }, [modeOpen]);
  // In the one-pane layout: whether the conversation tab is in front.
  const [onHome, setOnHome] = useState(true);
  const activePanelId = panels?.active ?? null;
  useEffect(() => { if (activePanelId) setOnHome(false); }, [activePanelId]);
  const { coachPermitted, coachEnabled, coachAllowed, factbookMode, factbookEnabled } =
    useAssistAvailability();

  const [mode, setMode] = useState<CoachMode>('off');
  const [switching, setSwitching] = useState(false);
  // The workspace default is being attached by another request.
  const [starting, setStarting] = useState(false);
  // Until the rail knows what the coach is doing on this call, a mode click
  // would race the automatic start.
  const [initializing, setInitializing] = useState(false);
  const [modeError, setModeError] = useState<string | null>(null);
  const [events, setEvents] = useState<AssistEvent[]>([]);
  const [pendingQuestion, setPendingQuestion] = useState<string | null>(null);
  const [askInput, setAskInput] = useState('');
  const [askError, setAskError] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  // The workspace's settings (Settings > Agent Assist); null until loaded.
  const [railSettings, setRailSettings] = useState<AssistRailSettings | null>(null);
  const role = useAuthStore((s) => s.user?.role);

  // Collapsed or not is the agent's choice, remembered in this browser. Until
  // they make one, the workspace setting decides, except that a rail with no
  // assistant in it (only the knowledge base search) starts collapsed: open,
  // it would take a third of the call page to say the assistant is off.
  const [initialChoice] = useState(readCollapsedChoice);
  const choiceRef = useRef<boolean | null>(initialChoice);
  const [collapsed, setCollapsedState] = useState<boolean>(initialChoice ?? !coachAllowed);
  // Hosted first visit: the call page's sequence of hints has one for this
  // rail, when it is open with its assistant in it. The page decides when.
  const setAssistOnScreen = usePageTourStore((s) => s.setAssistOnScreen);
  const pointedAt = usePageTourStore((s) => s.pointingAtAssist);
  useEffect(() => {
    setAssistOnScreen(coachAllowed && !collapsed);
    return () => setAssistOnScreen(false);
  }, [coachAllowed, collapsed, setAssistOnScreen]);
  const setCollapsed = (value: boolean) => {
    choiceRef.current = value;
    setCollapsedState(value);
    if (!value) setUnseen(0);
    try {
      localStorage.setItem(COLLAPSED_KEY, value ? '1' : '0');
    } catch {
      // Storage refused: the choice lasts for this page only.
    }
  };
  // Advice that arrived while collapsed, shown as a dot on the strip.
  const [unseen, setUnseen] = useState(0);
  const collapsedRef = useRef(collapsed);
  collapsedRef.current = collapsed;
  useEffect(() => { onCollapsedChange?.(collapsed); }, [collapsed, onCollapsedChange]);

  // Lookup cards the agent opened; the rest stay one line.
  const [openLookups, setOpenLookups] = useState<Set<string>>(() => new Set());
  const toggleLookup = (id: string) => setOpenLookups((prev) => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });
  const [kbQuery, setKbQuery] = useState('');
  const [kbResults, setKbResults] = useState<FactbookResult[]>([]);
  const [kbLoading, setKbLoading] = useState(false);
  const [kbError, setKbError] = useState<string | null>(null);
  const [kbNote, setKbNote] = useState<string | null>(null);
  const [kbSearched, setKbSearched] = useState(false);

  const scrollRef = useRef<HTMLDivElement>(null);
  // The open request, read by the socket handler without re-subscribing. Its
  // id is the tag the coach puts on the answer (backend coach rule 7), which
  // the webhook passes on as request_id; advice without it isn't the answer.
  const pendingRef = useRef<{ id: string; question: string } | null>(null);
  const answerTimerRef = useRef<number | null>(null);
  const attached = mode !== 'off';
  useEffect(() => {
    onAttachedChange?.(coachAllowed && attached);
    return () => onAttachedChange?.(false);
  }, [coachAllowed, attached, onAttachedChange]);

  const settleRequest = () => {
    pendingRef.current = null;
    setPendingQuestion(null);
    if (answerTimerRef.current !== null) {
      window.clearTimeout(answerTimerRef.current);
      answerTimerRef.current = null;
    }
  };

  useEffect(() => () => {
    if (answerTimerRef.current !== null) window.clearTimeout(answerTimerRef.current);
  }, []);

  // New call: clear the rail, then load the workspace settings and the coach
  // mode. With the coach available, /coach/auto starts the workspace's
  // default mode the first time the agent's rail opens on a call, and
  // otherwise reports what is attached (a sidecar keeps running across
  // reloads and call switches).
  useEffect(() => {
    setEvents([]);
    settleRequest();
    setAskInput('');
    setAskError(null);
    setModeError(null);
    setMode('off');
    setKbQuery('');
    setKbResults([]);
    setKbError(null);
    setKbNote(null);
    setKbSearched(false);
    setStarting(false);
    setInitializing(coachAllowed);
    let cancelled = false;
    let waitTimer: number | null = null;
    const applySettings = (settings?: AssistRailSettings) => {
      if (cancelled || !settings) return;
      setRailSettings(settings);
      if (choiceRef.current === null) {
        // What the admin chose wins; left at its default, a rail with no
        // assistant in it stays collapsed.
        setCollapsedState(
          settings.rail_display === 'collapsed' || (!coachAllowed && !settings.rail_display_saved),
        );
      }
    };
    const settle = () => {
      setStarting(false);
      setInitializing(false);
    };
    // Another coach change holds the call (a second tab, or React mounting
    // the rail twice): read the mode until that change is done.
    const waitForChange = (triesLeft: number) => {
      waitTimer = window.setTimeout(() => {
        api
          .get<{ mode?: CoachMode; changing?: boolean }>(`/api/calls/${callSid}/coach`)
          .then((res) => {
            if (cancelled) return;
            if (!res.data?.changing) {
              setMode(res.data?.mode || 'off');
              settle();
            } else if (triesLeft > 1) {
              waitForChange(triesLeft - 1);
            } else {
              settle();
            }
          })
          .catch(() => {
            if (!cancelled) settle();
          });
      }, START_POLL_MS);
    };
    if (coachAllowed) {
      api
        .post<{ mode?: CoachMode; settings?: AssistRailSettings; error?: string; starting?: boolean }>(
          `/api/calls/${callSid}/coach/auto`,
        )
        .then((res) => {
          if (cancelled) return;
          applySettings(res.data?.settings);
          const current = res.data?.mode;
          if (current && current !== 'off') setMode(current);
          if (res.data?.error) setModeError(res.data.error);
          if (res.data?.starting) {
            setStarting(true);
            waitForChange(START_POLL_TRIES);
          } else {
            settle();
          }
        })
        .catch((err) => {
          if (cancelled) return;
          logger.warn('[Assist] could not start or read the coach:', err?.response?.data || err);
          settle();
        });
    } else {
      api
        .get<{ settings?: AssistRailSettings }>('/api/calls/assist-settings')
        .then((res) => applySettings(res.data?.settings))
        .catch((err) => {
          logger.warn('[Assist] could not read the Agent Assist settings:', err?.response?.data || err);
        });
    }
    return () => {
      cancelled = true;
      if (waitTimer !== null) window.clearTimeout(waitTimer);
    };
  }, [callSid, coachAllowed]);

  // What the coach says.
  useEffect(() => {
    if (!coachAllowed) return;
    // Each event is sent to the call's room and to the agent's own room, and
    // the agent on the call is in both: keep the first copy.
    const seenIds = new Set<string>();
    const replaced = new Set<string>();
    const handler = (data: any) => {
      if (data?.call_sid && data.call_sid !== callSid) return;
      if (!KINDS.has(data?.kind)) return;
      if (data.event_id) {
        if (seenIds.has(data.event_id)) return;
        seenIds.add(data.event_id);
      }
      const facts = Array.isArray(data.tool_facts) ? data.tool_facts : undefined;
      if (!data.text && !facts?.length) return;
      const isAdvice = data.kind === 'insight' || data.kind === 'ask_answer';
      const pending = pendingRef.current;
      const answers =
        isAdvice && pending && data.request_id && data.request_id === pending.id
          ? pending.question
          : null;
      const event: AssistEvent = {
        serverId: data.event_id || undefined,
        id: `${data.kind}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        kind: data.kind,
        text: data.text || '',
        receivedAt: Date.now(),
        question: answers || data.matched_question || undefined,
        toolLabel: data.tool_label || undefined,
        toolQuery: data.tool_query || undefined,
        toolFacts: facts,
      };
      if (answers) settleRequest();
      if (isAdvice && collapsedRef.current) setUnseen((n) => n + 1);
      // A suggestion with nothing said since the last one is that one,
      // revised (the backend says which): shown in its place, not after it.
      // The two can arrive out of order: a revision first, then the one it
      // replaces. That one is remembered as replaced and not shown.
      if (data.replaces) replaced.add(data.replaces);
      if (event.serverId && replaced.has(event.serverId)) return;
      setEvents((prev) => [
        ...(data.replaces ? prev.filter((e) => e.serverId !== data.replaces) : prev),
        event,
      ]);
    };
    websocket.on('coaching_suggestion', handler);
    return () => websocket.off('coaching_suggestion', handler);
  }, [coachAllowed, callSid]);

  // Knowledge base auto mode: the backend pushes facts on each caller turn.
  useEffect(() => {
    if (factbookMode !== 'auto') return;
    const handler = (data: { query?: string; results?: FactbookResult[] }) => {
      if (!Array.isArray(data?.results)) return;
      setKbResults(data.results);
      setKbQuery(data.query || '');
      setKbSearched(true);
      setKbError(null);
      setKbNote(null);
    };
    websocket.on('kb_fact', handler);
    return () => websocket.off('kb_fact', handler);
  }, [factbookMode, callSid]);

  // The log runs oldest to newest; keep the newest in view.
  const panelCount = panels?.panels.length ?? 0;
  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight });
  }, [events.length, panelCount, pendingQuestion]);

  const advice = useMemo(
    () => events.filter((e) => e.kind === 'insight' || e.kind === 'ask_answer'),
    [events],
  );
  const latest = advice[advice.length - 1];
  // Everything Assist did on this call, in the order it happened: what it
  // said, what it looked up in the knowledge base, and what its tools opened
  // in the widget.
  const log = useMemo(() => {
    const items: Array<{ at: number; key: string; event?: AssistEvent; panel?: AssistPanels['panels'][number] }> = [
      ...events.map((event) => ({ at: event.receivedAt, key: event.id, event })),
      ...(panels?.panels || []).map((panel) => ({ at: panel.at, key: `panel-${panel.id}`, panel })),
    ];
    return items.sort((a, b) => a.at - b.at);
  }, [events, panels?.panels]);
  const lastLogKey = log[log.length - 1]?.key;
  // Before the settings load, assume the defaults (search on, mode open).
  const kbSearchOn = factbookEnabled && (railSettings?.kb_search ?? true);
  const modeLocked = !!railSettings && !railSettings.agents_can_change_mode && !isAdminSurface(role);

  const changeMode = async (next: CoachMode) => {
    if (switching || initializing || next === mode) return;
    setSwitching(true);
    setModeError(null);
    try {
      if (next === 'off') {
        await api.post(`/api/calls/${callSid}/coach/detach`);
      } else {
        // The backend handles a switch between modes itself.
        await api.post(`/api/calls/${callSid}/coach/attach`, { mode: next });
      }
      setMode(next);
    } catch (err: any) {
      logger.error('[Assist] mode change failed:', err.response?.data || err);
      setModeError(err.response?.data?.error || "Couldn't change the Assist mode. Try again.");
    } finally {
      setSwitching(false);
    }
  };

  const ask = async (question: string) => {
    const q = question.trim();
    if (!q || pendingRef.current) return;
    // Chosen here, not by the server, so the answer can't arrive before we
    // know which tag to look for.
    const id = 'r' + Math.random().toString(36).slice(2, 10).padEnd(6, '0');
    pendingRef.current = { id, question: q };
    setPendingQuestion(q);
    setAskError(null);
    answerTimerRef.current = window.setTimeout(() => {
      if (pendingRef.current?.id !== id) return;
      settleRequest();
      setAskError('No answer from Assist. Try again.');
    }, ANSWER_TIMEOUT_MS);
    try {
      await api.post(`/api/calls/${callSid}/coach/suggest`, { question: q, request_id: id });
      setAskInput('');
    } catch (err: any) {
      logger.error('[Assist] suggestion request failed:', err.response?.data || err);
      settleRequest();
      setAskError(err.response?.data?.error || "Assist couldn't take that request. Try again.");
    }
  };

  const copy = async (event: AssistEvent) => {
    try {
      await navigator.clipboard.writeText(event.text);
      setCopiedId(event.id);
      setTimeout(() => setCopiedId((id) => (id === event.id ? null : id)), 1500);
    } catch {
      // Clipboard refused (permissions); the text is still on screen.
    }
  };

  const searchKb = async (fromTranscript: boolean) => {
    if (!fromTranscript && !kbQuery.trim()) return;
    setKbLoading(true);
    setKbError(null);
    setKbNote(null);
    setKbSearched(true);
    try {
      // The collection comes from the call's queue, server-side.
      const resp = fromTranscript
        ? await api.post(`/api/calls/${callSid}/kb-search-from-transcript`, { n_utterances: 3, top_k: 5 })
        : await api.post(`/api/calls/${callSid}/kb-search`, { query: kbQuery.trim(), top_k: 5 });
      if (fromTranscript) setKbQuery(resp.data.query || '');
      setKbResults(resp.data.results || []);
      if (resp.data.note) setKbNote(resp.data.note);
    } catch (err: any) {
      logger.error('[Assist] knowledge base search failed:', err.response?.data || err);
      setKbError(err.response?.data?.error || 'Search failed');
      setKbResults([]);
    } finally {
      setKbLoading(false);
    }
  };

  // Nothing to offer: no coach here and the workspace turned search off.
  if (!coachAllowed && !kbSearchOn) return null;

  const openPanels: AssistPanel[] = unified && panels
    ? panels.tabs.map((id) => panels.panels.find((p) => p.id === id)).filter((p): p is AssistPanel => !!p)
    : [];
  const frontPanel = openPanels.find((p) => p.id === panels?.active) || openPanels[openPanels.length - 1];
  const showHome = !unified || onHome || !frontPanel;

  const modeControls = (
    <>
            {coachAllowed && modeLocked && (
              <span
                className="px-2.5 py-0.5 text-xs font-medium text-ink-muted border border-rule-strong rounded-lg"
                title="Your admin sets the Assist mode for every call."
              >
                {MODE_LABELS[mode]}
              </span>
            )}
            {coachAllowed && !modeLocked && (
              <SegmentedModeControl
                value={mode}
                onChange={(m) => changeMode(m as CoachMode)}
                className={initializing ? 'opacity-60' : undefined}
                options={[
                  { value: 'off', label: switching && mode !== 'off' ? '…' : MODE_LABELS.off },
                  { value: 'on_request', label: MODE_LABELS.on_request },
                  { value: 'auto', label: MODE_LABELS.auto },
                ]}
              />
            )}
    </>
  );
  const statusText = (
    <>
          {coachAllowed
            ? attached
              ? mode === 'auto'
                ? 'Listening to both sides. Suggestions appear as the call goes.'
                : 'Listening to both sides. Ask when you want help.'
              : starting
              ? 'Starting Assist…'
              : modeLocked
              ? 'Assist is off for calls in this workspace.'
              : 'Turn Assist on to get suggestions during this call.'
            : coachPermitted && !coachEnabled
            ? 'The AI assistant is off in this deployment. Knowledge base search still works.'
            : 'Knowledge base search for this call.'}
    </>
  );

  if (collapsed) {
    // Slim strip. The coach keeps running and events keep collecting; a dot
    // marks advice that arrived while the rail was out of view.
    return (
      <aside aria-label="Agent Assist (collapsed)" className="w-10 shrink-0 h-full border-l border-rule bg-canvas-raised">
        <button
          type="button"
          onClick={() => setCollapsed(false)}
          className="w-full h-full flex flex-col items-center gap-2 pt-3.5 text-ink-muted hover:text-ink"
          title={coachAllowed ? 'Show Assist' : 'Search the knowledge base'}
          aria-label={coachAllowed ? 'Show Assist' : 'Search the knowledge base'}
        >
          <span className="relative">
            <span aria-hidden className={attached ? 'text-ai' : 'text-ink-dim'}>{AI_GLYPH}</span>
            {unseen > 0 && (
              <span className="absolute -top-1 -right-1.5 w-1.5 h-1.5 rounded-full bg-ai" aria-label={`${unseen} new`} />
            )}
          </span>
          <span className="text-[12px] font-medium [writing-mode:vertical-rl] rotate-180">{coachAllowed ? 'Assist' : 'Knowledge base'}</span>
        </button>
      </aside>
    );
  }

  return (
    <aside
      aria-label="Agent Assist"
      className={`${unified ? 'w-[620px] max-xl:w-[520px]' : 'w-[360px]'} shrink-0 h-full flex flex-col border-l border-rule ${unified ? 'bg-canvas' : 'bg-canvas-raised'}`}
    >
      {unified ? (
        // One pane: the row of tabs is the header. "Assist" is said once, by
        // the first tab, with the mode at the row's end.
        <div className="relative border-b border-rule">
          <span className="absolute left-0 top-[60px] h-0 w-0">
            <DemoTip
              id="demo-assist"
              show={pointedAt}
              title="An AI assistant on your side of the call"
              body="Assist hears the call and never speaks on it. It suggests what to say next and looks up answers in your knowledge base: your own documents, such as policies or a sales playbook. Leave it on Auto, switch to On request so it only answers when you ask, or search the knowledge base yourself."
              placement="left"
              autoAdvanceMs={12000}
            />
          </span>
          <div className="flex items-stretch gap-1 pl-2 pr-3">
            <button
              type="button"
              onClick={() => setCollapsed(true)}
              className="self-center p-1 rounded text-ink-dim hover:text-ink"
              title="Hide Assist"
              aria-label="Hide Assist"
            >
              <PanelRightClose className="w-4 h-4" />
            </button>
            <div className="flex-1 min-w-0">
              {panels && (
                <PanelTabs
                  bare
                  open={openPanels}
                  currentId={showHome ? null : frontPanel?.id ?? null}
                  panels={panels}
                  home={{ label: 'Assist', onSelect: () => setOnHome(true), lit: attached }}
                  onShow={(id) => { setOnHome(false); panels.show(id); }}
                />
              )}
            </div>
            {/* The mode as one small chip with a menu: three buttons side
                by side took a third of the row from the tabs. */}
            <div className="self-center shrink-0 pl-2">
              {coachAllowed && modeLocked && (
                <span className="px-2 py-1 text-[12px] font-medium text-ink-muted border border-rule-strong rounded-lg"
                  title="Your admin sets the Assist mode for every call.">
                  {MODE_LABELS[mode]}
                </span>
              )}
              {coachAllowed && !modeLocked && (
                <div className="relative" onPointerDown={(e) => e.stopPropagation()}>
                  <button
                    type="button"
                    aria-haspopup="menu"
                    aria-expanded={modeOpen}
                    aria-label={`Assist mode: ${MODE_LABELS[mode]}`}
                    onClick={() => setModeOpen((open) => !open)}
                    className={`inline-flex items-center gap-1 px-2 py-1 rounded-lg border border-rule-strong text-[12px] font-medium text-ink ${initializing ? 'opacity-60' : ''}`}
                  >
                    {switching ? '…' : MODE_LABELS[mode]}
                    <ChevronDown className="w-3 h-3 text-ink-dim" aria-hidden />
                  </button>
                  {modeOpen && (
                    <div role="menu" className="absolute right-0 top-full mt-1 z-30 min-w-[150px] py-1 rounded-lg border border-rule-strong bg-canvas-elevated shadow-lg">
                      {(['off', 'on_request', 'auto'] as CoachMode[]).map((m) => (
                        <button
                          key={m}
                          type="button"
                          role="menuitemradio"
                          aria-checked={m === mode}
                          onClick={() => { setModeOpen(false); if (m !== mode) changeMode(m); }}
                          className="w-full flex items-center gap-2 px-3 py-1.5 text-left text-[13px] text-ink hover:bg-canvas-hover"
                        >
                          <span className={`w-1.5 h-1.5 rounded-full ${m === mode ? 'bg-ai' : 'bg-transparent'}`} aria-hidden />
                          {MODE_LABELS[m]}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </div>
          {modeError && (
            <p className="px-4 pb-2 text-[11.5px] text-urgent-soft flex items-center gap-1.5">
              <AlertCircle className="w-3 h-3 shrink-0" />
              {modeError}
            </p>
          )}
        </div>
      ) : (
        // Two panes: the rail's own header, saying what Assist is doing on this call.
        <div className="relative px-4 pt-3.5 pb-3 border-b border-rule">
          {/* Below the header's line: level with it, the hint covered the
              call's own Mute and End call buttons next door. */}
          <span className="absolute left-0 top-[104px] h-0 w-0">
            <DemoTip
              id="demo-assist"
              show={pointedAt}
              title="An AI assistant on your side of the call"
              body="Assist hears the call and never speaks on it. It suggests what to say next and looks up answers in your knowledge base: your own documents, such as policies or a sales playbook. Leave it on Auto, switch to On request so it only answers when you ask, or search the knowledge base yourself."
              placement="left"
              autoAdvanceMs={12000}
            />
          </span>
          <div className="flex items-center gap-2">
            {/* On the left: the rail folds away to the right, so this is the
                edge that moves. */}
            <button
              type="button"
              onClick={() => setCollapsed(true)}
              className="-ml-2 p-1 rounded text-ink-dim hover:text-ink"
              title="Hide Assist"
              aria-label="Hide Assist"
            >
              <PanelRightClose className="w-4 h-4" />
            </button>
            <span aria-hidden className={attached ? 'text-ai' : 'text-ink-dim'}>{AI_GLYPH}</span>
            <span className="text-[13.5px] font-semibold text-ink">Assist</span>
            <div className="ml-auto flex items-center gap-1.5">
              {modeControls}
            </div>
          </div>
          <p className="mt-1.5 text-[11.5px] text-ink-dim">
            {statusText}
          </p>
          {modeError && (
            <p className="mt-2 text-[11.5px] text-urgent-soft flex items-center gap-1.5">
              <AlertCircle className="w-3 h-3 shrink-0" />
              {modeError}
            </p>
          )}
        </div>
      )}

      {!showHome && frontPanel && panels && (
        <div className="flex-1 min-h-0 flex">
          {/* Always in view beside an open tab: the last thing Assist said. */}
          <div className="w-[220px] max-xl:w-[190px] shrink-0 border-r border-rule px-4 py-4 overflow-y-auto">
            <div className="text-[11.5px] text-ink-muted mb-1.5">Latest from Assist</div>
            {latest ? (
              <>
                {/* A long one would fill the column: its opening lines, and the rest on request. */}
                <p
                  className="text-[13.5px] text-ink leading-snug"
                  style={latestOpen ? undefined : { display: '-webkit-box', WebkitLineClamp: 6, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}
                >
                  {latest.text}
                </p>
                {latest.text.length > 170 && (
                  <button type="button" onClick={() => setLatestOpen((open) => !open)} className="mt-1 text-[12px] text-ink-muted hover:text-ink underline underline-offset-2">
                    {latestOpen ? 'Less' : 'More'}
                  </button>
                )}
                <div className="mono text-[10px] text-ink-faint mt-1.5">{timeOf(latest.receivedAt)}</div>
              </>
            ) : (
              <p className="text-[12.5px] text-ink-dim">Nothing yet.</p>
            )}
            <button type="button" onClick={() => setOnHome(true)} className="mt-3 text-[12.5px] text-ink-muted hover:text-ink underline underline-offset-2">
              Everything Assist said
            </button>
            {/* Something else is waiting while this tab is open. */}
            {openPanels.filter((p) => panelWaits(p) && p.id !== frontPanel.id).map((p) => (
              <button key={p.id} type="button" onClick={() => panels.show(p.id)}
                className="mt-4 w-full text-left rounded-lg border border-rule-strong px-2.5 py-2 hover:bg-canvas-hover">
                <span className="flex items-center gap-1.5 text-[11.5px] text-ink-muted">
                  <span className="w-1.5 h-1.5 rounded-full bg-sw-fuchsia" aria-hidden />Waiting for you
                </span>
                <span className="block mt-0.5 text-[13px] font-medium text-ink">{p.title}</span>
              </button>
            ))}
          </div>
          <div className="flex-1 min-w-0 overflow-y-auto px-5 py-5 bg-canvas" role="tabpanel" onPointerDown={panels.touch} onKeyDown={panels.touch}>
            <PanelBody panel={frontPanel} panels={panels} />
          </div>
        </div>
      )}
      {showHome && (<>
      {unified && <p className="px-4 pt-2.5 pb-2 text-[11.5px] text-ink-dim border-b border-rule">{statusText}</p>}
      {/* Knowledge base search: no AI, just the call's knowledge base.
          Pinned under the header so the advice piling up below never pushes
          it out of reach. */}
      {/* With Assist on, asking it is the search: it looks in the knowledge
          base itself. With Assist off, this is what the pane is for. */}
      {kbSearchOn && !(coachAllowed && attached) && (
          <section className="flex-1 min-h-0 flex flex-col">
            <div className="px-4 pt-3 pb-2">
              <div className="text-[13.5px] font-medium text-ink">Search your knowledge base</div>
              <p className="mt-0.5 text-[12px] text-ink-dim">
                Your own documents, searched directly. Turn Assist on to have it look things up for you as the call goes.
              </p>
            </div>
            {(
              <div className="px-4 pb-3 space-y-2 flex-1 min-h-0 overflow-y-auto">
                <div className="flex gap-1.5">
                  <input
                    id="assist-kb-query"
                    type="text"
                    value={kbQuery}
                    onChange={(e) => setKbQuery(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter') searchKb(false); }}
                    placeholder="e.g. return policy"
                    className="input flex-1 min-w-0"
                    disabled={kbLoading}
                  />
                  <button
                    type="button"
                    onClick={() => searchKb(false)}
                    disabled={!kbQuery.trim() || kbLoading}
                    className="btn-secondary !px-2 disabled:opacity-50"
                    aria-label="Search"
                  >
                    {kbLoading ? (
                      <div className="animate-spin rounded-full h-3.5 w-3.5 border-2 border-ink-dim border-t-transparent" />
                    ) : (
                      <Search className="w-3.5 h-3.5" />
                    )}
                  </button>
                </div>
                <button
                  type="button"
                  onClick={() => searchKb(true)}
                  disabled={kbLoading}
                  className="text-[11.5px] text-ink-muted hover:text-ink inline-flex items-center gap-1.5 disabled:opacity-50"
                  title="Search using what the caller just said"
                >
                  <MessageSquare className="w-3 h-3" />
                  Search what the caller just said
                </button>
                {kbError && <p className="text-[11.5px] text-urgent-soft">{kbError}</p>}
                {kbNote && !kbError && <p className="text-[11.5px] text-ink-dim">{kbNote}</p>}
                {kbResults.map((r, i) => (
                  <div key={i} className="border-t border-rule pt-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[11.5px] font-medium text-ink truncate">{r.filename || r.section || 'Untitled'}</span>
                      <span className="mono text-[10px] text-ink-faint shrink-0">{Math.round(r.score * 100)}% match</span>
                    </div>
                    <p className="mt-0.5 text-[12px] leading-snug text-ink-muted">{r.content}</p>
                  </div>
                ))}
                {kbSearched && kbResults.length === 0 && !kbLoading && !kbError && (
                  <p className="text-[11.5px] text-ink-dim">Nothing in the knowledge base matches that.</p>
                )}
              </div>
            )}
          </section>
        )}
      <div ref={scrollRef} className="flex-1 min-h-0 overflow-y-auto px-4 py-3.5 space-y-3.5">
        {coachAllowed && attached && (
          <>
            {log.length === 0 && !pendingQuestion && (
              <div className="rounded-lg border border-dashed border-rule-strong p-3 text-[12.5px] text-ink-dim">
                {mode === 'auto'
                  ? 'Nothing yet. Assist speaks up when the customer asks something, objects, or mentions a deadline.'
                  : 'Ask below, or press Suggest next.'}
              </div>
            )}

            {log.map(({ key, at, event, panel }) => {
              // Something a tool opened in the widget: one line that brings
              // its tab forward.
              // One pane: something waiting for the agent can be done
              // right here in the conversation, without opening its tab.
              if (panel && unified && panels && panelWaits(panel)) {
                const busy = panels.busy === panel.id;
                return (
                  <div key={key} className="rounded-lg border border-rule-strong bg-canvas px-3 py-2.5">
                    <div className="flex items-center gap-2 text-[12.5px] text-ink-muted">
                      <span className="w-1.5 h-1.5 rounded-full bg-sw-fuchsia shrink-0" aria-hidden />
                      Waiting for you
                      <span className="mono text-[10px] text-ink-faint ml-auto">{timeOf(at)}</span>
                    </div>
                    <div className="mt-1 text-[14px] font-medium text-ink">{panel.title}</div>
                    {typeof panel.args?.reason === 'string' && (
                      <p className="mt-0.5 text-[12.5px] text-ink-muted leading-snug">{panel.args.reason}</p>
                    )}
                    <div className="mt-2.5 flex items-center gap-2">
                      <button type="button" disabled={busy} onClick={() => panels.confirm(panel.id)}
                        className="px-3 py-1.5 rounded-lg bg-sw-fuchsia hover:bg-sw-fuchsia/90 text-white text-[13px] font-semibold disabled:opacity-60">
                        {busy ? 'Working…' : confirmLabel(panel)}
                      </button>
                      <button type="button" disabled={busy} onClick={() => panels.dismiss(panel.id)}
                        className="px-3 py-1.5 rounded-lg border border-rule-strong text-ink text-[13px] font-medium disabled:opacity-60">
                        Not now
                      </button>
                      <button type="button" onClick={() => { setOnHome(false); panels.show(panel.id); }}
                        className="ml-auto text-[12.5px] text-ink-muted hover:text-ink underline underline-offset-2">
                        See what it sends
                      </button>
                    </div>
                  </div>
                );
              }
              if (panel) {
                return (
                  <button
                    key={key}
                    type="button"
                    onClick={() => { setOnHome(false); panels?.show(panel.id); }}
                    className="w-full flex items-center gap-2 text-left text-[12.5px] text-ink-muted hover:text-ink"
                  >
                    <span className="mono text-[10px] text-ink-faint shrink-0">{timeOf(at)}</span>
                    <span className="shrink-0">
                      {panel.kind === 'control'
                        ? (panel.status === 'confirmed' ? 'Did' : panel.status === 'waiting' || panel.status === 'dismissed' ? 'Suggested' : 'Doing')
                        : panel.kind === 'action' ? 'Prepared' : 'Looked up'}
                    </span>
                    {panelWaits(panel) && (
                      <span className="w-1.5 h-1.5 rounded-full bg-sw-fuchsia shrink-0" role="img" aria-label="Waiting for you" />
                    )}
                    <span className="ml-auto inline-flex items-center min-w-0 text-ink">
                      <span className="truncate">{panel.title}</span>
                      <ChevronRight className="w-3.5 h-3.5 shrink-0" aria-hidden />
                    </span>
                  </button>
                );
              }
              const e = event!;

              if (e.kind === 'error') {
                // Why Assist went quiet, until it speaks again.
                if (key !== lastLogKey) return null;
                return (
                  <p key={key} className="text-[11.5px] text-wait-soft flex items-start gap-1.5">
                    <AlertCircle className="w-3 h-3 mt-0.5 shrink-0" />
                    {e.text}
                  </p>
                );
              }

              if (e.kind === 'tool_result') {
                const open = openLookups.has(e.id);
                // A search often returns several chunks of one article:
                // one heading per article, every distinct chunk kept.
                const facts: Array<{ source: string; texts: string[] }> = [];
                for (const fact of e.toolFacts || []) {
                  const group = facts.find((g) => g.source === fact.source);
                  if (!group) facts.push({ source: fact.source, texts: [fact.text] });
                  else if (!group.texts.includes(fact.text)) group.texts.push(fact.text);
                }
                return (
                  <div key={key} className="rounded-md border border-rule bg-canvas">
                    <button
                      type="button"
                      onClick={() => toggleLookup(e.id)}
                      aria-expanded={open}
                      className="w-full flex items-center gap-2 px-2.5 py-2 text-left"
                    >
                      <span className="text-[12px] font-medium text-ink shrink-0">{e.toolLabel || 'Lookup'}</span>
                      <span className="text-[11.5px] text-ink-muted truncate min-w-0">
                        {e.toolQuery ? `“${e.toolQuery}”` : e.text}
                      </span>
                      <span className="ml-auto flex items-center gap-1.5 shrink-0">
                        {facts.length > 0 && <span className="text-[11px] text-ink-dim">{facts.length}</span>}
                        <ChevronDown className={`w-3.5 h-3.5 text-ink-dim transition-transform ${open ? 'rotate-180' : ''}`} />
                      </span>
                    </button>
                    {open && (
                      <div className="px-2.5 pb-2.5">
                        <span className="mono text-[10px] text-ink-faint">{timeOf(e.receivedAt)}</span>
                        {facts.length ? (
                          <ul className="mt-1 space-y-1.5">
                            {facts.map((group, i) => (
                              <li key={i} className="text-[12px] leading-snug text-ink-muted">
                                <span className="block text-[11px] text-ink-dim">{group.source}</span>
                                {group.texts.map((text, j) => (
                                  <span key={j} className="block mt-0.5">{text}</span>
                                ))}
                              </li>
                            ))}
                          </ul>
                        ) : (
                          <p className="mt-1 text-[12px] text-ink-muted">{e.text}</p>
                        )}
                      </div>
                    )}
                  </div>
                );
              }

              // What Assist said. The newest is the one to read now; the
              // rest are the record of the call.
              const newest = e === latest;
              return (
                <div key={key} className={newest ? 'animate-fade-up' : undefined}>
                  {e.question && e.question !== SUGGEST_NEXT && (
                    <p className="mb-1 text-[12px] text-ink-muted text-right">You asked: {e.question}</p>
                  )}
                  <div className={`pl-2.5 border-l-2 ${newest ? 'border-ai' : 'border-rule-strong'}`}>
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-[11.5px] text-ink-muted">{e.question ? 'Answer' : 'Say next'}</span>
                      <span className="mono text-[10px] text-ink-faint">{timeOf(e.receivedAt)}</span>
                    </div>
                    <p className={`mt-0.5 leading-snug ${newest ? 'text-[14.5px] text-ink' : 'text-[12.5px] text-ink-muted'}`}>
                      {e.text}
                    </p>
                    {newest && (
                      <button
                        type="button"
                        onClick={() => copy(e)}
                        className="mt-2 btn-secondary !py-1 !px-2 !text-[11.5px]"
                      >
                        <Copy className="w-3 h-3" />
                        {copiedId === e.id ? 'Copied' : 'Copy'}
                      </button>
                    )}
                  </div>
                </div>
              );
            })}

            {pendingQuestion && (
              <div>
                {pendingQuestion !== SUGGEST_NEXT && (
                  <p className="mb-1 text-[12px] text-ink-muted text-right">You asked: {pendingQuestion}</p>
                )}
                <p className="pl-2.5 border-l-2 border-rule-strong text-[12.5px] text-ink-dim">Thinking…</p>
              </div>
            )}
          </>
        )}

      </div>

      {/* Ask: works in both modes, and always gets an answer */}
      {coachAllowed && attached && (
        <div className="px-4 py-3 border-t border-rule space-y-2">
          <div className="flex flex-wrap gap-1.5">
            {QUICK_ASKS.map((q) => (
              <button
                key={q.label}
                type="button"
                onClick={() => ask(q.question)}
                disabled={!!pendingQuestion}
                className="text-[11.5px] px-2.5 py-1 rounded-full border border-rule-strong text-ink-muted hover:text-ink hover:border-ai/60 disabled:opacity-50"
              >
                {q.label}
              </button>
            ))}
          </div>
          <div className="flex gap-1.5">
            <input
              id="assist-ask"
              type="text"
              value={askInput}
              onChange={(e) => setAskInput(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') ask(askInput); }}
              placeholder="Ask Assist about this call…"
              className="input flex-1 min-w-0"
              disabled={!!pendingQuestion}
            />
            <button
              type="button"
              onClick={() => ask(askInput)}
              disabled={!askInput.trim() || !!pendingQuestion}
              className="btn-secondary !px-2 disabled:opacity-50"
              aria-label="Ask"
            >
              <Send className="w-3.5 h-3.5" />
            </button>
          </div>
          {askError && <p className="text-[11.5px] text-urgent-soft">{askError}</p>}
        </div>
      )}
      </>)}
    </aside>
  );
}

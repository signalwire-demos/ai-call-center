import { AI_GLYPH, TranscriptDivider, cx } from '../restraint';
import { parseServerTime } from '../../lib/serverTime';

// A call transcript as a conversation: consecutive lines from one speaker
// read as one turn under their name, the AI is marked by its glyph, the
// agent's own lines are in full ink, and hand-offs (transfers, the AI
// handing to a person) sit between turns as dividers. Typed actions
// (backend transcript_notes.py) appear as what they were: a Say message as
// the agent's line marked "typed", a message to the AI and keypad digits as
// notes, hold and resume as dividers. Used by Call Detail and the live call
// tab.

export interface TranscriptLine {
  key?: string | number;
  /** 'caller' | 'customer' | 'ai' | 'agent' | 'system', or a typed action:
   *  'say' | 'ai_instruction' | 'dtmf' | 'hold' | 'unhold'. */
  speaker: string;
  text: string;
  /** Server (UTC, no marker) or client timestamp. */
  timestamp?: string | Date | null;
  /** Who did a typed action. */
  by?: string;
  byUserId?: number | null;
}

export interface TranscriptMarker {
  at: number | null;
  label: string;
}

export interface SpeakerName {
  name: string;
  /** The agent viewing this is the one speaking. */
  you?: boolean;
}

interface TranscriptTurnsProps {
  lines: TranscriptLine[];
  /** Dividers placed by time between turns (transfers, queue waits). */
  markers?: TranscriptMarker[];
  callerName?: string;
  /** Who the AI or agent was at that moment; plain "AI" / "Agent" when unknown. */
  nameFor?: (role: 'ai' | 'agent', at: number | null) => SpeakerName | undefined;
  /** The viewer, to mark their own typed actions "you" (the auth store
   *  keeps it as a string). */
  currentUserId?: number | string | null;
  /** Live tab: seconds on the clock and a fade on new turns. */
  live?: boolean;
}

type Role = 'caller' | 'ai' | 'agent';

type Item =
  | { kind: 'divider'; key: string; label: string }
  | { kind: 'note'; key: string; label: string; text: string; mono: boolean; at: number | null }
  | {
    kind: 'turn'; key: string; role: Role; speaker: SpeakerName; at: number | null; texts: string[];
    typed?: boolean;
  };

const NOTE_SPEAKERS = ['system', 'say', 'ai_instruction', 'dtmf', 'hold', 'unhold'] as const;
type NoteSpeaker = typeof NOTE_SPEAKERS[number];

const roleOf = (speaker: string): Role | NoteSpeaker => {
  if ((NOTE_SPEAKERS as readonly string[]).includes(speaker)) return speaker as NoteSpeaker;
  return speaker === 'ai' ? 'ai' : speaker === 'agent' ? 'agent' : 'caller';
};

// The transcriber hears a Say message's audio as an agent line: the same
// words, punctuated its own way, a moment after it was typed.
const SAY_ECHO_WINDOW_MS = 30_000;
const normalized = (text: string) => text.toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
// Only the typed words or part of them: a line with more in it (the agent
// went on speaking) is real speech and stays.
const isEchoOf = (spoken: string, typed: string) => {
  const a = normalized(spoken);
  const b = normalized(typed);
  if (!a || !b) return false;
  return a === b || (a.length >= 8 && b.includes(a));
};

function buildItems(
  lines: TranscriptLine[],
  markers: TranscriptMarker[],
  callerName: string | undefined,
  nameFor: TranscriptTurnsProps['nameFor'],
  currentUserId: number | string | null | undefined,
): Item[] {
  const pending = [...markers].sort((a, b) => (a.at ?? Infinity) - (b.at ?? Infinity));
  const items: Item[] = [];
  const says: Array<{ text: string; at: number | null; echoed: boolean }> = [];
  // On hold the caller's leg repeats an announcement, which the transcriber
  // hears as the agent: the hold row carries its words.
  let holdPrompt: string | null = null;
  const flushMarkersBefore = (at: number | null) => {
    while (pending.length && (at == null ? false : (pending[0].at ?? Infinity) <= at)) {
      const marker = pending.shift()!;
      items.push({ kind: 'divider', key: `m-${items.length}`, label: marker.label });
    }
  };

  lines.forEach((line, index) => {
    const at = parseServerTime(line.timestamp instanceof Date ? line.timestamp.getTime() : line.timestamp);
    flushMarkersBefore(at);
    const role = roleOf(line.speaker);
    const key = `${line.key ?? index}`;
    if (role === 'system') {
      items.push({ kind: 'divider', key: `s-${key}`, label: line.text });
      return;
    }
    if (role === 'hold' || role === 'unhold') {
      holdPrompt = role === 'hold' ? line.text : null;
      items.push({
        kind: 'divider',
        key: `h-${key}`,
        label: role === 'hold' ? `On hold${line.by ? ` · ${line.by}` : ''}` : 'Back from hold',
      });
      return;
    }
    if (role === 'ai_instruction' || role === 'dtmf') {
      items.push({
        kind: 'note',
        key: `n-${key}`,
        label: role === 'dtmf'
          ? `Keypad digits sent${line.by ? ` by ${line.by}` : ''}`
          : `Message to the AI${line.by ? ` from ${line.by}` : ''}`,
        text: line.text,
        mono: role === 'dtmf',
        at,
      });
      return;
    }
    if (role === 'say') {
      says.push({ text: line.text, at, echoed: false });
      items.push({
        kind: 'turn', key: `t-${key}`, role: 'agent', at, texts: [line.text], typed: true,
        speaker: {
          name: line.by || 'Agent',
          you: currentUserId != null && line.byUserId != null && String(line.byUserId) === String(currentUserId),
        },
      });
      return;
    }
    if (role === 'agent' && holdPrompt && isEchoOf(line.text, holdPrompt)) return;
    if (role === 'agent' && at != null) {
      const echo = says.find((say) => !say.echoed && say.at != null
        && at >= say.at - 5_000 && at - say.at <= SAY_ECHO_WINDOW_MS && isEchoOf(line.text, say.text));
      if (echo) {
        echo.echoed = true;
        return;
      }
    }
    const speaker: SpeakerName =
      role === 'caller'
        ? { name: callerName || 'Caller' }
        : nameFor?.(role, at) || { name: role === 'ai' ? 'AI' : 'Agent' };
    const last = items[items.length - 1];
    if (last && last.kind === 'turn' && !last.typed && last.role === role && last.speaker.name === speaker.name) {
      last.texts.push(line.text);
    } else {
      items.push({ kind: 'turn', key: `t-${key}`, role, speaker, at, texts: [line.text] });
    }
  });
  // Markers after the last line (a transfer the transcript has not reached).
  for (const marker of pending) items.push({ kind: 'divider', key: `m-${items.length}`, label: marker.label });
  return items;
}

export function TranscriptTurns({
  lines, markers = [], callerName, nameFor, currentUserId, live = false,
}: TranscriptTurnsProps) {
  const items = buildItems(lines, markers, callerName, nameFor, currentUserId);
  const clock: Intl.DateTimeFormatOptions = live
    ? { hour: 'numeric', minute: '2-digit', second: '2-digit' }
    : { hour: 'numeric', minute: '2-digit' };

  return (
    <div className="flex flex-col gap-3.5 py-2">
      {items.map((item) => {
        if (item.kind === 'divider') {
          return <TranscriptDivider key={item.key} label={item.label} className={live ? 'animate-fade-up' : undefined} />;
        }
        if (item.kind === 'note') {
          return (
            <div key={item.key} className={cx('ml-[30px] flex items-baseline gap-2 text-[12.5px] text-ink-muted', live && 'animate-fade-up')}>
              <span aria-hidden className={item.mono ? 'text-ink-dim' : 'text-ai'}>{item.mono ? '#' : AI_GLYPH}</span>
              <span className="min-w-0">
                {item.label}: <span className={cx('text-fg-secondary', item.mono && 'mono')}>{item.text}</span>
              </span>
              {item.at != null && (
                <span className="ml-auto mono text-[11px] text-ink-muted shrink-0">
                  {new Date(item.at).toLocaleTimeString([], clock)}
                </span>
              )}
            </div>
          );
        }
        const { role, speaker } = item;
        return (
          <div key={item.key} className={cx('flex flex-col gap-1', live && 'animate-fade-up')}>
            <div className="flex items-center gap-2">
              <span
                aria-hidden
                className={cx(
                  'w-[22px] h-[22px] rounded-full bg-canvas-elevated flex items-center justify-center flex-shrink-0',
                  role === 'ai' ? 'text-[11px] text-ai' : 'text-[10px] font-semibold',
                  role === 'agent' ? 'text-ink' : role === 'caller' ? 'text-ink-muted' : undefined,
                )}
              >
                {role === 'ai' ? AI_GLYPH : (speaker.name.trim().charAt(0) || '?').toUpperCase()}
              </span>
              <span className={cx('text-[12.5px]', role === 'agent' ? 'font-semibold text-ink' : 'font-medium text-ink-muted')}>
                {speaker.name}
              </span>
              {speaker.you && <span className="text-[12px] text-ink-muted">you</span>}
              {item.typed && (
                <span
                  className="text-[11px] text-ink-muted border border-rule-strong rounded px-1.5 leading-[18px]"
                  title="Typed with Say; the caller heard it spoken"
                >
                  typed
                </span>
              )}
              {item.at != null && (
                <span className="mono text-[11px] text-ink-muted">
                  {new Date(item.at).toLocaleTimeString([], clock)}
                </span>
              )}
            </div>
            <p className={cx('m-0 ml-[30px] text-[14px] leading-relaxed', role === 'ai' ? 'text-fg-secondary' : 'text-ink')}>
              {item.texts.join(' ')}
            </p>
          </div>
        );
      })}
    </div>
  );
}

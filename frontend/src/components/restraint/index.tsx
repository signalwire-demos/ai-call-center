/**
 * ============================================================================
 * Restraint design system: React primitives
 * ============================================================================
 *
 * A typed set of presentational primitives for the "Restraint"
 * visual direction. Each component takes props and returns markup: no data
 * fetching, no app state, no hooks beyond trivial local UI state.
 *
 * Token mapping (mockup CSS var -> our Tailwind/CSS token, never raw hex):
 *   --pop    -> text-sw-fuchsia / bg-sw-fuchsia  (solid; primary action + active markers only)
 *   --ok     -> status-success  / .dot-success
 *   --warn   -> status-warning  / .dot-warning
 *   --bad    -> status-error    / .dot-error
 *   --t1     -> text-ink
 *   --t2     -> text-ink-muted
 *   --t3     -> text-ink-dim
 *   --line   -> border-rule
 *   --line2  -> border-rule-strong  (also bg-rule-strong for silent dots)
 *   --panel  -> bg-canvas-raised
 *   --raised -> bg-canvas-elevated
 *   --selbg  -> bg-canvas-hover
 *   --page   -> bg-canvas (the app page color)
 *   mono     -> .mono / font-mono (Geist Mono)
 *   AI       -> "✦" (U+2726) glyph + text-ai (turquoise): a deliberate signal
 *
 * Color budget: green / amber / red status dots only; fuchsia only on the
 * primary action button and active/selected markers; turquoise only for AI.
 * Healthy / normal state stays visually silent (neutral gray, no hue wash).
 *
 * @module restraint
 */

import React from 'react';
import { cx, AI_GLYPH, STATUS_DOT_BG } from './_util';
import type { RestraintStatus } from './_util';

export type { RestraintStatus } from './_util';
export { AI_GLYPH, cx } from './_util';

/* ===========================================================================
 * 1. CHIP: neutral status badge
 * ======================================================================== */

export interface ChipProps {
  /** Chip contents (text, glyph, etc.). */
  children: React.ReactNode;
  /**
   * Optional leading status dot. Color comes from this dot only: the chip
   * text always stays neutral. Omit for a plain neutral tag.
   */
  dot?: RestraintStatus;
  /**
   * Marks this chip as referencing an AI handler. Prefixes the deliberate
   * `✦` (U+2726) glyph and tints the chip text turquoise (`text-ai`).
   * Mutually meaningful with `dot` (you can have both, but rarely should).
   */
  ai?: boolean;
  className?: string;
  title?: string;
}

/**
 * The one neutral chip style: transparent surface, hairline border, muted
 * text. Meaning is carried by an optional 5px status `dot`, never a hue wash.
 */
export function Chip({ children, dot, ai = false, className, title }: ChipProps) {
  return (
    <span
      title={title}
      className={cx(
        'inline-flex items-center gap-1.5 px-2 py-1 rounded-sm border border-rule-strong',
        'text-xs font-medium bg-transparent whitespace-nowrap',
        ai ? 'text-ai' : 'text-ink-muted',
        className,
      )}
    >
      {dot && <span className={cx('w-1 h-1 rounded-full flex-shrink-0', STATUS_DOT_BG[dot])} />}
      {ai && <span aria-hidden className="text-ai">{AI_GLYPH}</span>}
      {children}
    </span>
  );
}

/* ===========================================================================
 * 2. STATUS DOT: minimal status indicator
 * ======================================================================== */

export interface StatusDotProps {
  /** Status drives the color. `neutral` (default) is the silent healthy state. */
  status?: RestraintStatus;
  /** `row` is 6px (list/row context); `chip` is 5px (inside a chip). */
  size?: 'row' | 'chip';
  className?: string;
  title?: string;
}

/**
 * Bare status circle. Color signals deviation only: the healthy/normal state
 * is visually silent (neutral gray via `bg-rule-strong`).
 */
export function StatusDot({ status = 'neutral', size = 'row', className, title }: StatusDotProps) {
  return (
    <span
      title={title}
      role={title ? 'img' : undefined}
      aria-label={title}
      className={cx(
        'rounded-full flex-shrink-0',
        size === 'chip' ? 'w-1 h-1' : 'w-1.5 h-1.5',
        STATUS_DOT_BG[status],
        className,
      )}
    />
  );
}

/* ===========================================================================
 * 3. KPI STRIP: bordered multi-cell container
 * 4. KPI CELL: single stat
 * ======================================================================== */

export interface KpiCellProps {
  label: string;
  /** Rendered in mono. Accepts node so callers can compose (e.g. a unit). */
  value: React.ReactNode;
  /** When true, value renders in `text-status-error` (e.g. negative sentiment). */
  negative?: boolean;
  className?: string;
}

/** A single label-over-value stat. Usable standalone or inside `KpiStrip`. */
export function KpiCell({ label, value, negative = false, className }: KpiCellProps) {
  return (
    <div className={cx('flex flex-col justify-center', className)}>
      <span className="text-[11px] font-medium text-ink-dim">{label}</span>
      <div className={cx('mono text-base font-semibold mt-0.5', negative ? 'text-status-error' : 'text-ink')}>
        {value}
      </div>
    </div>
  );
}

export interface KpiStripProps {
  /** Cells to render; each becomes an equal-width divider-separated column. */
  cells: KpiCellProps[];
  className?: string;
}

/**
 * Bordered horizontal strip of 4 or 5 equal KPI cells, separated by vertical
 * hairline dividers (last cell has no trailing rule).
 */
export function KpiStrip({ cells, className }: KpiStripProps) {
  return (
    <div className={cx('flex border border-rule rounded-lg bg-canvas-raised', className)}>
      {cells.map((cell, i) => (
        <div
          key={i}
          className={cx('flex-1 px-4 py-3 border-r border-rule', i === cells.length - 1 && 'border-r-0')}
        >
          <span className="text-[11px] font-medium text-ink-dim">{cell.label}</span>
          <div className={cx('mono text-base font-semibold mt-1', cell.negative ? 'text-status-error' : 'text-ink')}>
            {cell.value}
          </div>
        </div>
      ))}
    </div>
  );
}

/* ===========================================================================
 * 5. CALL HISTORY ROW
 * ======================================================================== */

/** A handler label that may be flagged as an AI handler. */
export interface HandlerRef {
  label: string;
  ai?: boolean;
}

/** One hand-off in a call's route: an AI agent, a queue or a person. */
export interface RouteStep {
  kind: 'ai' | 'queue' | 'agent';
  name: string;
}

export interface CallHistoryRowProps {
  direction: 'inbound' | 'outbound';
  /** Missed, abandoned or failed: the phone icon turns red. */
  missed?: boolean;
  /** What the call was about. Falls back to "Inbound call" / "Outbound call". */
  headline?: string;
  /** Who handled it, in order. AI steps carry the turquoise glyph. */
  route?: RouteStep[];
  /** Only what deviates from a normal call (abandoned, a negative caller, a
   *  call still live); a healthy call shows none. */
  signals?: Array<{ label: React.ReactNode; status: RestraintStatus }>;
  time?: string;
  duration?: string;
  cost?: string;
  detail?: React.ReactNode;
  onClick?: () => void;
  className?: string;
}

function PhoneGlyph({ direction, missed }: { direction: 'inbound' | 'outbound'; missed?: boolean }) {
  const phone = 'M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.8.7 2.7a2 2 0 0 1-.5 2.1L8 9.8a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.7.7a2 2 0 0 1 1.7 2z';
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {missed ? (
        <>
          <line x1="22" y1="2" x2="16" y2="8" />
          <line x1="16" y1="2" x2="22" y2="8" />
        </>
      ) : direction === 'outbound' ? (
        <>
          <polyline points="22 8 22 2 16 2" />
          <line x1="16" y1="8" x2="22" y2="2" />
        </>
      ) : (
        <>
          <polyline points="16 2 16 8 22 8" />
          <line x1="22" y1="2" x2="16" y2="8" />
        </>
      )}
      <path d={phone} />
    </svg>
  );
}

/**
 * One call in a contact's history: what it was about first, then who
 * handled it, then only the signals that deviate from a normal call.
 */
export function CallHistoryRow({
  direction,
  missed,
  headline,
  route,
  signals,
  time,
  duration,
  cost,
  detail,
  onClick,
  className,
}: CallHistoryRowProps) {
  const title = headline || (direction === 'outbound' ? 'Outbound call' : 'Inbound call');
  const meta = [time, duration].filter(Boolean).join(' · ');
  return (
    <button
      type="button"
      onClick={onClick}
      className={cx(
        'group w-full text-left flex gap-3 px-3 py-2.5 -mx-3 rounded-lg hover:bg-canvas-raised transition-colors',
        className,
      )}
    >
      <span
        className={cx(
          'w-8 h-8 rounded-lg bg-canvas-raised group-hover:bg-canvas-hover flex items-center justify-center flex-shrink-0',
          missed ? 'text-status-error' : 'text-ink-muted',
        )}
      >
        <PhoneGlyph direction={direction} missed={missed} />
      </span>
      <span className="flex-1 min-w-0 flex flex-col gap-1">
        <span className="flex items-baseline gap-3">
          <span className="text-[14px] font-medium text-ink truncate">{title}</span>
          {meta && <span className="ml-auto mono text-[12px] text-ink-muted flex-shrink-0">{meta}</span>}
        </span>
        {(route?.length || signals?.length || cost) && (
          <span className="flex items-center gap-x-3 gap-y-1 flex-wrap text-[12.5px] text-ink-muted">
            {route && route.length > 0 && (
              <span className="min-w-0">
                {route.map((step, i) => (
                  <React.Fragment key={i}>
                    {i > 0 && <span className="text-ink-dim"> → </span>}
                    {step.kind === 'ai' && <span aria-hidden className="text-ai">{AI_GLYPH} </span>}
                    {step.name}
                  </React.Fragment>
                ))}
              </span>
            )}
            {signals?.map((signal, i) => (
              <span key={i} className="inline-flex items-center gap-1.5">
                <span className={cx('w-1.5 h-1.5 rounded-full flex-shrink-0', STATUS_DOT_BG[signal.status])} />
                {signal.label}
              </span>
            ))}
            {cost && <span className="ml-auto mono text-[12px]">{cost}</span>}
          </span>
        )}
        {detail && <span className="text-[13px] leading-relaxed text-ink-muted line-clamp-2">{detail}</span>}
      </span>
    </button>
  );
}

/* ===========================================================================
 * 6. RAIL CONTACT ROW: sidebar recent-contact entry
 * ======================================================================== */

export interface RailContactRowProps {
  name: string;
  phone?: string;
  /** Initials/avatar glyph shown in the avatar box. */
  avatar?: React.ReactNode;
  /** Right-aligned mono call count. Ignored if `trailing` is provided. */
  callCount?: number | string;
  /** Sentiment score in [-1, 1]; a red dot shows when < -0.2. */
  sentiment?: number;
  /** Inline marker rendered right after the name (e.g. a VIP star). */
  badge?: React.ReactNode;
  /** Right-aligned cluster (e.g. Live chip / tier): replaces callCount position. */
  trailing?: React.ReactNode;
  selected?: boolean;
  onClick?: () => void;
  className?: string;
}

/** Contact in the left sidebar: avatar + name/phone + call count. */
export function RailContactRow({
  name,
  phone,
  avatar,
  callCount,
  sentiment,
  badge,
  trailing,
  selected = false,
  onClick,
  className,
}: RailContactRowProps) {
  const showSentiment = typeof sentiment === 'number' && sentiment < -0.2;
  return (
    <div
      onClick={onClick}
      className={cx(
        'relative flex items-center gap-2.5 p-2 rounded-lg cursor-pointer transition-colors',
        // Selected = rounded raised container + inset hairline (no layout shift),
        // mirroring the mockup's `inset 0 0 0 1px`; the fuchsia stripe is short.
        selected ? 'bg-canvas-hover shadow-[inset_0_0_0_1px_var(--border-strong)]' : 'hover:bg-canvas-hover/50',
        className,
      )}
    >
      {selected && <span className="absolute left-0 top-2 bottom-2 w-0.5 rounded-sm bg-sw-fuchsia" />}
      {/* Monogram chip at the top of the elevation ramp (canvas-elevated) +
          strong border, so it always reads lighter than the rail / hover /
          selected row beneath it: never inverts into a dark hole. */}
      <span className="w-7 h-7 rounded-md bg-canvas-elevated border border-rule-strong flex items-center justify-center text-xs font-semibold text-ink-muted flex-shrink-0">
        {avatar ?? name.slice(0, 2).toUpperCase()}
      </span>
      <div className="flex-1 min-w-0">
        <div className="flex items-center text-sm font-medium text-ink">
          <span className="truncate">{name}</span>
          {badge && <span className="ml-1 flex-shrink-0">{badge}</span>}
          {showSentiment && <span className="w-1.5 h-1.5 rounded-full bg-status-error ml-1 flex-shrink-0" />}
        </div>
        {phone && <div className="mono text-xs text-ink-dim truncate">{phone}</div>}
      </div>
      {trailing
        ? <span className="ml-auto flex-shrink-0 flex items-center gap-1.5">{trailing}</span>
        : callCount != null && <span className="mono text-xs text-ink-dim ml-auto flex-shrink-0">{callCount}</span>}
    </div>
  );
}

/* ===========================================================================
 * 7. RAIL LIVE-CALL ROW: supervisor active-call entry
 * ======================================================================== */

export interface RailLiveCallRowProps {
  name: string;
  /** A marker beside the name: the contact's first tag. */
  tag?: string;
  queue?: string;
  handler?: HandlerRef;
  /** Sentiment status drives the leading dot; `neutral` stays silent. */
  sentiment?: RestraintStatus;
  /** Right-aligned mono call duration, e.g. "4:12". */
  duration?: string;
  /** Attention state: amber left rail + raised background. */
  attention?: boolean;
  /** Selected (open in the detail pane): raised bg + inset ring + short fuchsia stripe. */
  selected?: boolean;
  /** Trailing controls (e.g. Listen / inject) rendered after the duration. */
  trailing?: React.ReactNode;
  onClick?: () => void;
  className?: string;
}

/** Active call in the supervisor sidebar: sentiment dot + name/queue + timer. */
export function RailLiveCallRow({
  name,
  tag,
  queue,
  handler,
  sentiment = 'neutral',
  duration,
  attention = false,
  selected = false,
  trailing,
  onClick,
  className,
}: RailLiveCallRowProps) {
  return (
    <div
      onClick={onClick}
      className={cx(
        'relative flex items-center gap-2.5 p-2 rounded-lg',
        (attention || selected) && 'bg-canvas-hover',
        selected && 'shadow-[inset_0_0_0_1px_var(--border-strong)]',
        onClick && 'cursor-pointer',
        className,
      )}
    >
      {/* Selected (fuchsia) takes the stripe over attention (amber) when both. */}
      {selected
        ? <span className="absolute left-0 top-2 bottom-2 w-0.5 rounded-sm bg-sw-fuchsia" />
        : attention && <span className="absolute left-0 top-2 bottom-2 w-0.5 rounded-sm bg-status-warning" />}
      <StatusDot status={sentiment} />
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-1.5 min-w-0">
          <span className="text-sm font-medium text-ink truncate">{name}</span>
          {tag && (
            <span className="shrink-0 max-w-[92px] truncate text-[10.5px] text-ink-muted border border-rule-strong rounded px-1 leading-[15px]" title={tag}>
              {tag}
            </span>
          )}
        </div>
        {(queue || handler) && (
          <div className="flex items-center gap-1.5 text-xs text-ink-dim mt-0.5">
            {/* The queue is what an agent scans this list for: a chip, not
                one more run of dim text beside the handler. */}
            {queue && (
              <span className="px-1.5 py-px rounded border border-rule-strong text-[10.5px] font-medium text-ink-muted">
                {queue}
              </span>
            )}
            {handler && (
              <span className={cx(handler.ai && 'text-ai')}>
                {handler.ai && <span aria-hidden>{AI_GLYPH} </span>}
                {handler.label}
              </span>
            )}
          </div>
        )}
      </div>
      {duration && <span className={cx('mono text-xs text-ink-muted flex-shrink-0', !trailing && 'ml-auto')}>{duration}</span>}
      {trailing && <span className={cx('flex items-center gap-1 flex-shrink-0', !duration && 'ml-auto')}>{trailing}</span>}
    </div>
  );
}

/* ===========================================================================
 * 8. SEGMENTED CONTROL: filter tabs
 * ======================================================================== */

export interface SegmentedControlProps<T extends string = string> {
  /** Option list; each `{ value, label }`. */
  options: Array<{ value: T; label: React.ReactNode }>;
  value: T;
  onChange: (value: T) => void;
  className?: string;
}

/** Background-contrast toggle between filter categories (no color, no fade). */
export function SegmentedControl<T extends string = string>({
  options,
  value,
  onChange,
  className,
}: SegmentedControlProps<T>) {
  return (
    <div className={cx('flex gap-0.5 border border-rule rounded-lg p-0.5 bg-canvas', className)}>
      {options.map((opt) => {
        const on = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            onClick={() => onChange(opt.value)}
            className={cx(
              'flex-1 text-center px-3 py-1 text-xs font-medium rounded-md',
              on
                ? 'bg-canvas-raised text-ink border border-rule-strong'
                : 'bg-transparent text-ink-muted',
            )}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}

/* ===========================================================================
 * 9. FLOOR STAT TILES: 4-column metric grid
 * ======================================================================== */

export interface FloorStatTileProps {
  label: string;
  /** Big mono value. */
  value: React.ReactNode;
  subtitle?: React.ReactNode;
  /** Optional attention dot shown to the right of the value. */
  attention?: RestraintStatus;
  className?: string;
}

/** A single floor metric card. Compose 4 inside `FloorStatGrid`. */
export function FloorStatTile({ label, value, subtitle, attention, className }: FloorStatTileProps) {
  return (
    <div className={cx('border border-rule rounded-lg bg-canvas-raised px-4 py-3.5', className)}>
      <span className="text-[11px] font-medium text-ink-dim">{label}</span>
      <div className="flex items-center gap-2 mt-2">
        <span className="mono text-2xl font-semibold text-ink">{value}</span>
        {attention && <StatusDot status={attention} />}
      </div>
      {subtitle && <div className="text-xs text-ink-dim mt-1.5">{subtitle}</div>}
    </div>
  );
}

export interface FloorStatGridProps {
  tiles: FloorStatTileProps[];
  /** Columns in the grid (default 4). */
  columns?: 2 | 3 | 4 | 5;
  className?: string;
}

/** Responsive grid wrapper for `FloorStatTile`s (high-level floor metrics). */
export function FloorStatGrid({ tiles, columns = 4, className }: FloorStatGridProps) {
  const cols =
    columns === 2 ? 'grid-cols-2' :
    columns === 3 ? 'grid-cols-3' :
    columns === 5 ? 'grid-cols-5' :
    'grid-cols-4';
  return (
    <div className={cx('grid gap-2.5', cols, className)}>
      {tiles.map((tile, i) => (
        <FloorStatTile key={i} {...tile} />
      ))}
    </div>
  );
}

/* ===========================================================================
 * 10. QUEUE DEPTH BAR ROW
 * ======================================================================== */

export interface QueueDepthRowProps {
  name: string;
  /** Current depth. */
  depth: number;
  /** Max depth used to scale the fill width. */
  max: number;
  /** Right-aligned SLA / wait label, e.g. "0:45". */
  sla?: string;
  /** Depth above which the fill turns amber (default 1). */
  warnThreshold?: number;
  className?: string;
}

/** One queue's depth as an SLA progress bar: name + track/fill + SLA time. */
export function QueueDepthRow({ name, depth, max, sla, warnThreshold = 1, className }: QueueDepthRowProps) {
  const pct = max > 0 ? Math.min(100, Math.max(0, (depth / max) * 100)) : 0;
  const warn = depth > warnThreshold;
  return (
    <div className={cx('flex items-center gap-2.5 py-3', className)}>
      <span className="w-14 text-xs font-medium text-ink whitespace-nowrap">{name}</span>
      <span className="flex-1 h-1.5 rounded-full bg-rule overflow-hidden">
        <span
          className={cx('block h-full rounded-full', warn ? 'bg-status-warning' : 'bg-ink-muted')}
          style={{ width: `${pct}%` }}
        />
      </span>
      {sla && <span className="mono text-xs text-ink-dim w-10 text-right whitespace-nowrap">{sla}</span>}
    </div>
  );
}

/* ===========================================================================
 * 11. TRANSCRIPT UTTERANCE ROW
 * ======================================================================== */

export interface TranscriptUtteranceProps {
  /** Speaker label, e.g. "Caller", "Agent", "Sofia". */
  speaker: string;
  /** `caller` text is bright (text-ink); `agent` text is muted (text-ink-muted). */
  role?: 'caller' | 'agent';
  text: React.ReactNode;
  /** Right-aligned mono timestamp, e.g. "14:09". */
  timestamp?: string;
  className?: string;
}

/** A single line of conversation: speaker + bordered message + timestamp. */
export function TranscriptUtterance({ speaker, role = 'caller', text, timestamp, className }: TranscriptUtteranceProps) {
  return (
    <div className={cx('flex gap-2.5 py-2', className)}>
      <span className="mono text-xs font-semibold text-ink-dim w-12 flex-shrink-0 pt-0.5">{speaker}</span>
      <span
        className={cx(
          'text-sm leading-relaxed border-l-2 border-rule pl-2.5 flex-1 min-w-0',
          role === 'agent' ? 'text-ink-muted' : 'text-ink',
        )}
      >
        {text}
      </span>
      {timestamp && <span className="mono text-xs text-ink-dim ml-auto flex-shrink-0 pt-0.5">{timestamp}</span>}
    </div>
  );
}

export interface TranscriptDividerProps {
  /** Divider label, e.g. "Human agent took over the call". */
  label: React.ReactNode;
  className?: string;
}

/** In-transcript boundary marker (speaker='system' rows, e.g. the AI-to-human
 *  handoff): hairline, label, hairline. Nothing was said; it's a seam. */
export function TranscriptDivider({ label, className }: TranscriptDividerProps) {
  return (
    <div role="separator" className={cx('flex items-center gap-2.5 py-2.5', className)}>
      <span aria-hidden className="h-px flex-1 bg-rule" />
      <span className="text-[12px] text-ink-muted text-center">
        {label}
      </span>
      <span aria-hidden className="h-px flex-1 bg-rule" />
    </div>
  );
}

/* ===========================================================================
 * 12. CALL-TIMELINE NODE
 * ======================================================================== */

export interface CallTimelineNodeProps {
  /** Mono time label, e.g. "14:02". */
  time: string;
  /** Event title. Pass `ai` to prefix the turquoise ✦ AI signal. */
  event: React.ReactNode;
  description?: React.ReactNode;
  ai?: boolean;
  /** When true, omits the trailing vertical connector (last node in list). */
  last?: boolean;
  className?: string;
}

/** Single event in a vertical call timeline: time + rail dot/line + content. */
export function CallTimelineNode({ time, event, description, ai = false, last = false, className }: CallTimelineNodeProps) {
  return (
    <div className={cx('flex gap-2.5 py-1.5', className)}>
      <span className="mono text-xs text-ink-dim w-10 flex-shrink-0 pt-0.5">{time}</span>
      <div className="flex flex-col items-center flex-shrink-0">
        <span
          className="w-1.5 h-1.5 rounded-full border border-ink-dim bg-canvas-raised flex-shrink-0 mt-1"
          style={{ borderWidth: '1.5px' }}
        />
        {!last && <span className="w-0.5 flex-1 min-h-12 bg-rule mx-auto" />}
      </div>
      <div className="pb-1">
        <div className="text-sm font-semibold text-ink">
          {ai && <span aria-hidden className="text-ai">{AI_GLYPH} </span>}
          {event}
        </div>
        {description && <div className="text-xs text-ink-dim mt-0.5">{description}</div>}
      </div>
    </div>
  );
}

/* ===========================================================================
 * 13. BUTTON: primary / secondary / danger / icon
 * ======================================================================== */

export type ButtonVariant = 'primary' | 'secondary' | 'danger';

export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  /** Optional leading icon node. */
  icon?: React.ReactNode;
  /** Renders a square 32px icon-only button (children become aria-label content). */
  iconOnly?: boolean;
}

const BUTTON_BASE = 'inline-flex items-center gap-1.5 rounded-lg text-sm disabled:opacity-50 disabled:cursor-not-allowed transition-colors';
const BUTTON_VARIANTS: Record<ButtonVariant, string> = {
  // Fuchsia is solid and only here (and on active markers), never faded or ghosted.
  primary: 'px-5 py-1.5 bg-sw-fuchsia text-white font-semibold border border-sw-fuchsia',
  secondary: 'px-4 py-1.5 border border-rule-strong text-ink font-medium bg-canvas-raised hover:bg-canvas-hover',
  danger: 'px-4 py-1.5 bg-status-error text-white font-semibold border border-status-error',
};

/**
 * Call-to-action button. Fuchsia is reserved for `primary`. Secondary is the
 * default neutral surface; danger is the solid-red destructive action.
 */
export function Button({ variant = 'secondary', icon, iconOnly = false, className, children, ...rest }: ButtonProps) {
  if (iconOnly) {
    return (
      <button
        {...rest}
        className={cx(
          BUTTON_BASE,
          'w-8 h-8 justify-center p-0',
          variant === 'primary'
            ? 'bg-sw-fuchsia text-white border border-sw-fuchsia'
            : variant === 'danger'
            ? 'bg-status-error text-white border border-status-error'
            : 'border border-rule-strong text-ink bg-canvas-raised hover:bg-canvas-hover',
          className,
        )}
      >
        {icon ?? children}
      </button>
    );
  }
  return (
    <button {...rest} className={cx(BUTTON_BASE, BUTTON_VARIANTS[variant], className)}>
      {icon}
      {children}
    </button>
  );
}

/* ===========================================================================
 * 14. FORM INPUT + LABEL + CHECKBOX
 * ======================================================================== */

export interface FieldLabelProps {
  children: React.ReactNode;
  htmlFor?: string;
  className?: string;
}

/** Tiny uppercase field label. */
export function FieldLabel({ children, htmlFor, className }: FieldLabelProps) {
  return (
    <label htmlFor={htmlFor} className={cx('block text-[11px] font-medium text-ink-dim mb-1.5', className)}>
      {children}
    </label>
  );
}

export interface TextInputProps extends React.InputHTMLAttributes<HTMLInputElement> {
  /** Optional trailing adornment (e.g. a dropdown caret) rendered inside a flex wrapper. */
  adornment?: React.ReactNode;
}

/** Restraint text input. Quiet surface, strong hairline, no glow. */
export const TextInput = React.forwardRef<HTMLInputElement, TextInputProps>(function TextInput(
  { adornment, className, ...rest },
  ref,
) {
  const input = (
    <input
      ref={ref}
      {...rest}
      className={cx(
        'w-full px-3 py-2 rounded-lg border border-rule-strong bg-canvas text-ink text-sm font-medium',
        'placeholder:text-ink-dim focus:outline-none focus:border-sw-fuchsia',
        !adornment && className,
      )}
    />
  );
  if (!adornment) return input;
  return (
    <div className={cx('flex items-center gap-2 rounded-lg border border-rule-strong bg-canvas px-3', className)}>
      <input
        ref={ref}
        {...rest}
        className="w-full py-2 bg-transparent text-ink text-sm font-medium placeholder:text-ink-dim focus:outline-none"
      />
      <span className="text-ink-dim text-xs flex-shrink-0">{adornment}</span>
    </div>
  );
});

export interface CheckboxProps {
  checked: boolean;
  onChange?: (checked: boolean) => void;
  label?: React.ReactNode;
  /** Accessible name when there is no visible `label` (the text beside it is elsewhere). */
  'aria-label'?: string;
  disabled?: boolean;
  className?: string;
}

/** Square checkbox; checked state fills fuchsia (an "active marker", per spec).
 *  A visually hidden native input does the work, so the label text toggles
 *  it, Space toggles it, and it reads as a checkbox; the box only draws it. */
export function Checkbox({ checked, onChange, label, 'aria-label': ariaLabel, disabled = false, className }: CheckboxProps) {
  return (
    <label className={cx('relative inline-flex items-center gap-2', disabled ? 'opacity-50' : 'cursor-pointer', className)}>
      <input
        type="checkbox"
        className="peer sr-only"
        checked={checked}
        disabled={disabled}
        aria-label={ariaLabel}
        onChange={(e) => onChange?.(e.target.checked)}
      />
      <span
        aria-hidden
        className={cx(
          'w-4 h-4 rounded flex items-center justify-center text-white text-xs flex-shrink-0',
          'peer-focus-visible:[box-shadow:var(--input-focus-ring)]',
          checked ? 'bg-sw-fuchsia' : 'border border-rule-strong bg-canvas',
        )}
      >
        {checked && '✓'}
      </span>
      {label && <span className="text-sm text-ink">{label}</span>}
    </label>
  );
}

/* ===========================================================================
 * 15. PILL BADGE: duration + cost
 * ======================================================================== */

export interface PillBadgeProps {
  /** Primary mono text, e.g. "2:08". */
  time: React.ReactNode;
  /** Smaller muted suffix, e.g. "~$0.42". */
  cost?: React.ReactNode;
  /** Leading status dot (e.g. green for active/recording). */
  dot?: RestraintStatus;
  /** Replaces the dot with the turquoise ✦ AI signal. */
  ai?: boolean;
  className?: string;
}

/** Inline duration/cost pill. Green dot = active/recording; ✦ = AI-handled. */
export function PillBadge({ time, cost, dot, ai = false, className }: PillBadgeProps) {
  return (
    <span
      className={cx(
        'inline-flex items-center gap-2 px-3 py-1.5 rounded-lg border border-rule-strong text-sm font-semibold mono bg-transparent',
        className,
      )}
    >
      {ai ? (
        <span aria-hidden className="text-ai">{AI_GLYPH}</span>
      ) : (
        dot && <StatusDot status={dot} />
      )}
      <span className={cx('text-sm font-semibold mono', ai ? 'text-ai' : 'text-ink')}>{time}</span>
      {cost && <span className="text-xs font-normal text-ink-dim">{cost}</span>}
    </span>
  );
}

/* ===========================================================================
 * 16. TAB BAR: content subtabs
 * ======================================================================== */

export interface TabItem<T extends string = string> {
  value: T;
  label: React.ReactNode;
  /** When set, shows a close "×" and calls back when clicked. */
  onClose?: () => void;
}

export interface TabsProps<T extends string = string> {
  tabs: Array<TabItem<T>>;
  value: T;
  onChange: (value: T) => void;
  className?: string;
}

/** Underline subtabs; the active tab gets a fuchsia underline (active marker). */
export function Tabs<T extends string = string>({ tabs, value, onChange, className }: TabsProps<T>) {
  return (
    <div className={cx('flex gap-4 border-b border-rule', className)}>
      {tabs.map((tab) => {
        const on = tab.value === value;
        return (
          <button
            key={tab.value}
            type="button"
            onClick={() => onChange(tab.value)}
            className={cx(
              'px-0.5 py-2 text-sm font-medium border-b-2 -mb-px inline-flex items-center',
              on ? 'border-sw-fuchsia text-ink' : 'border-transparent text-ink-muted',
            )}
          >
            {tab.label}
            {tab.onClose && (
              <span
                role="button"
                aria-label="Close tab"
                onClick={(e) => {
                  e.stopPropagation();
                  tab.onClose?.();
                }}
                className="ml-0.5 text-xs text-ink-dim"
              >
                ×
              </span>
            )}
          </button>
        );
      })}
    </div>
  );
}

/* ===========================================================================
 * 17. INLINE ATTENTION BAR
 * ======================================================================== */

export interface AttentionBarProps {
  /** Severity drives the left bar + label color (default `warning`). */
  status?: Exclude<RestraintStatus, 'neutral'>;
  /** Bold short label, e.g. "Needs attention". */
  label: React.ReactNode;
  /** Muted meta on the label row, e.g. "sentiment −0.6 and falling". */
  meta?: React.ReactNode;
  /** Mono phone number in the details row. */
  phone?: React.ReactNode;
  /** Neutral chips for the details row. */
  chips?: Array<{ label: string; dot?: RestraintStatus; ai?: boolean }>;
  /** Mono timestamp in the details row. */
  timestamp?: React.ReactNode;
  /** Optional context line(s) below the details: e.g. a transcript/summary preview. */
  preview?: React.ReactNode;
  /** Action buttons stacked on the right. */
  actions?: React.ReactNode;
  className?: string;
}

const ATTENTION_BAR_BG: Record<Exclude<RestraintStatus, 'neutral'>, string> = {
  success: 'bg-status-success',
  warning: 'bg-status-warning',
  error: 'bg-status-error',
};
const ATTENTION_TEXT: Record<Exclude<RestraintStatus, 'neutral'>, string> = {
  success: 'text-status-success',
  warning: 'text-status-warning',
  error: 'text-status-error',
};

/** Highlights a call needing attention: colored left bar + content + actions. */
export function AttentionBar({
  status = 'warning',
  label,
  meta,
  phone,
  chips,
  timestamp,
  preview,
  actions,
  className,
}: AttentionBarProps) {
  return (
    <div className={cx('relative overflow-hidden border border-rule rounded-lg bg-canvas-raised p-3.5 flex gap-5', className)}>
      <span className={cx('absolute left-0 top-0 bottom-0 w-0.5', ATTENTION_BAR_BG[status])} />
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2 flex-wrap">
          <span className={cx('inline-flex items-center gap-1.5 text-xs font-semibold', ATTENTION_TEXT[status])}>
            <StatusDot status={status} />
            {label}
          </span>
          {meta && <span className="text-xs text-ink-dim">{meta}</span>}
        </div>
        {(phone || chips || timestamp) && (
          <div className="flex items-center gap-2.5 mt-2 flex-wrap">
            {phone && <span className="mono text-sm font-semibold text-ink">{phone}</span>}
            {chips?.map((c, i) => (
              <Chip key={i} dot={c.dot} ai={c.ai}>
                {c.label}
              </Chip>
            ))}
            {timestamp && <span className="mono text-xs text-ink-dim">{timestamp}</span>}
          </div>
        )}
        {preview && <div className="text-xs text-ink-muted mt-2 leading-relaxed">{preview}</div>}
      </div>
      {actions && <div className="flex flex-col gap-2 flex-shrink-0 justify-center">{actions}</div>}
    </div>
  );
}

/* ===========================================================================
 * 18. CONTEXT BOX: call metadata grid
 * ======================================================================== */

export interface ContextBoxItem {
  key: string;
  /** Value; pass a node to compose a dot or badge alongside the text. */
  value: React.ReactNode;
}

export interface ContextBoxProps {
  /** Optional tiny uppercase section title. */
  title?: string;
  items: ContextBoxItem[];
  className?: string;
}

/** Bordered box of collected call context as a wrapping 2-column key/value grid. */
export function ContextBox({ title, items, className }: ContextBoxProps) {
  return (
    <div className={cx('border border-rule rounded-lg bg-canvas-raised p-3', className)}>
      {title && <div className="text-[11px] font-medium text-ink-dim">{title}</div>}
      <div className={cx('flex gap-6 flex-wrap', title && 'mt-2')}>
        {items.map((item, i) => (
          <div key={i} className="flex flex-col">
            <span className="text-xs text-ink-dim font-medium">{item.key}</span>
            <span className="text-xs font-semibold text-ink mt-0.5 flex items-center gap-1.5">{item.value}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

/* ===========================================================================
 * 19. SEGMENTED MODE CONTROL: On/Off/Auto inline toggle
 * ======================================================================== */

export interface SegmentedModeControlProps<T extends string = string> {
  options: Array<{ value: T; label: React.ReactNode }>;
  value: T;
  onChange: (value: T) => void;
  className?: string;
}

/**
 * Compact inline toggle between discrete modes (Off / On request / Auto).
 * Active segment lifts to `bg-canvas-hover`: contrast, not color.
 */
export function SegmentedModeControl<T extends string = string>({
  options,
  value,
  onChange,
  className,
}: SegmentedModeControlProps<T>) {
  return (
    <div className={cx('inline-flex border border-rule-strong rounded-lg p-0.5 gap-0', className)}>
      {options.map((opt) => {
        const on = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            onClick={() => onChange(opt.value)}
            className={cx(
              'px-2.5 py-0.5 text-xs font-medium rounded-md',
              on ? 'bg-canvas-hover text-ink' : 'text-ink-muted',
            )}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}

/* ===========================================================================
 * 20. TEMPLATE PILL: whisper / quick-action button
 * ======================================================================== */

export interface TemplatePillProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  children: React.ReactNode;
}

/** Rounded quick-fill button for common instructions (Offer discount, etc.). */
export function TemplatePill({ children, className, ...rest }: TemplatePillProps) {
  return (
    <button
      type="button"
      {...rest}
      className={cx(
        'inline-flex px-3 py-1 rounded-full border border-rule-strong text-ink text-xs font-medium',
        'bg-transparent hover:bg-canvas-hover cursor-pointer',
        className,
      )}
    >
      {children}
    </button>
  );
}

import { useCallback, useEffect, useRef, useState } from 'react';
import { AlertCircle, CheckCircle2, ClipboardCheck, FileText, Languages, Mic, Pause, PhoneCall, X } from 'lucide-react';
import api from '../../services/api';
import websocket from '../../services/websocket';
import { logger } from '../../lib/logger';
import { Button, cx } from '../restraint';

// Agent Assist's widget: what its tools have looked up or prepared on this
// call, one tab each, beside the Assist rail. Assist says things in the
// rail's log; a tool that returns a thing (an order, a shipment, a return
// to confirm) opens it here, and the log points at its tab.
//
// The tools are whatever the MCP gateways bound to Assist offer (backend
// app/services/assist_tools.py), so nothing here knows a tool by name: a
// result is drawn from its shape. A tool that changes something arrives
// waiting, and runs only when the agent confirms.

export interface AssistPanel {
  id: string;
  tool: string;
  title: string;
  /** 'control': something the agent's own desktop does to the call (hold,
   *  record, translate), offered by Assist as one click or done at once. */
  kind: 'result' | 'action' | 'control';
  control?: 'hold' | 'record' | 'translate' | 'callback';
  /** 'auto': a control the workspace lets Assist do without asking. */
  status: 'done' | 'waiting' | 'auto' | 'running' | 'confirmed' | 'failed' | 'dismissed';
  args: Record<string, unknown>;
  result: unknown;
  error?: string | null;
  /** The line spoken just before Assist did this. */
  heard?: { role: 'customer' | 'agent'; text: string } | null;
  /** Which preparation this is: sent back with a confirm, so a click can
   *  only run the one that was on screen. */
  prep?: string;
  created_at: number;
  updated_at: number;
  /** When this browser first had it (ms), to place it in the rail's log. */
  at: number;
}

export interface AssistPanels {
  panels: AssistPanel[];
  /** Ids with a tab in the widget, in the order they opened. */
  tabs: string[];
  active: string | null;
  /** Opened or changed since the agent last looked at them. */
  unseen: Set<string>;
  busy: string | null;
  show: (id: string) => void;
  close: (id: string) => void;
  confirm: (id: string) => Promise<void>;
  dismiss: (id: string) => Promise<void>;
  /** The agent is working in the widget: do not move them off their tab. */
  touch: () => void;
}

/** A new or changed panel comes to the front only when the agent has not
 *  touched the widget for this long. */
const QUIET_MS = 6000;

export const panelWaits = (panel: AssistPanel) => panel.kind !== 'result' && panel.status === 'waiting';

/** Ask the call controls on this page to do one of their own actions, the
 *  way their button would (CallControlPanel listens). Rejects when they are
 *  not on screen or the action fails. */
export const ASSIST_CONTROL_EVENT = 'assist-control';
/** How long an unclaimed "do it at once" stays worth doing. Said seconds
 *  ago, a hold is wanted; found minutes later, it is a surprise. */
const AUTO_FRESH_S = 20;
export interface AssistControlRequest {
  /** The call the offer was made on. Controls for any other call (the
   *  agent moved on while this was in flight) leave it alone. */
  callSid: string;
  control: NonNullable<AssistPanel['control']>;
  args: Record<string, unknown>;
  /** Set by whoever takes the request on. */
  result?: Promise<void>;
}
function runControl(callSid: string, panel: Pick<AssistPanel, 'control' | 'args'>): Promise<void> {
  if (!panel.control) return Promise.reject(new Error('Not a call control.'));
  const detail: AssistControlRequest = { callSid, control: panel.control, args: panel.args || {} };
  window.dispatchEvent(new CustomEvent(ASSIST_CONTROL_EVENT, { detail }));
  return detail.result ?? Promise.reject(new Error('The call controls are not on screen.'));
}

export function useAssistPanels(callSid: string | null | undefined, enabled: boolean): AssistPanels {
  const [panels, setPanels] = useState<AssistPanel[]>([]);
  const [tabs, setTabs] = useState<string[]>([]);
  const [active, setActive] = useState<string | null>(null);
  const [unseen, setUnseen] = useState<Set<string>>(() => new Set());
  const [busy, setBusy] = useState<string | null>(null);
  const touchedAt = useRef(0);
  const activeRef = useRef<string | null>(null);
  activeRef.current = active;
  const panelsRef = useRef<AssistPanel[]>([]);
  panelsRef.current = panels;
  const actRef = useRef<((id: string, what: 'confirm' | 'dismiss', given?: Omit<AssistPanel, 'at'>) => Promise<void>) | null>(null);
  // Bumped when Assist is turned off: a list that was requested before
  // that is out of date and is not applied.
  const clearedCount = useRef(0);

  const reset = useCallback(() => {
    setPanels([]);
    setTabs([]);
    setActive(null);
    setUnseen(new Set());
    setBusy(null);
  }, []);

  const upsert = useCallback((incoming: Omit<AssistPanel, 'at'>, at: number) => {
    setPanels((prev) => {
      const index = prev.findIndex((p) => p.id === incoming.id);
      if (index === -1) return [...prev, { ...incoming, at }];
      const next = [...prev];
      next[index] = { ...incoming, at: prev[index].at };
      return next;
    });
  }, []);

  // What is already open on the call: read on a reload or on coming back
  // to it, and again when the socket reconnects (a push sent while it was
  // down is not sent again).
  const loadSeq = useRef(0);
  const load = useCallback(() => {
    if (!callSid || !enabled) return;
    const mine = ++loadSeq.current;
    const requestedAt = clearedCount.current;
    api
      .get<{ panels?: Omit<AssistPanel, 'at'>[] }>(`/api/calls/${callSid}/assist/panels`)
      .then((res) => {
        if (loadSeq.current !== mine || clearedCount.current !== requestedAt) return;
        const loaded = (res.data?.panels || []).map((p) => ({ ...p, at: Math.round((p.created_at || 0) * 1000) }));
        if (!loaded.length) return;
        // Pushes that arrived while this was loading are newer than it:
        // for a panel both have, the later update wins.
        setPanels((prev) => {
          const byId = new Map(prev.map((p) => [p.id, p]));
          for (const panel of loaded) {
            const live = byId.get(panel.id);
            if (!live || (panel.updated_at || 0) > (live.updated_at || 0)) {
              byId.set(panel.id, live ? { ...panel, at: live.at } : panel);
            }
          }
          return [...byId.values()].sort((a, b) => a.at - b.at);
        });
        setTabs((prev) => [...loaded.map((p) => p.id).filter((id) => !prev.includes(id)), ...prev]);
        // One that was to be done at once and arrived while this page was
        // away (a reload, a dropped socket) is done now, if it is still fresh.
        for (const panel of loaded) {
          if (panel.kind === 'control' && panel.status === 'auto'
              && Date.now() / 1000 - (panel.updated_at || 0) < AUTO_FRESH_S) {
            void actRef.current?.(panel.id, 'confirm', panel);
          }
        }
        const waiting = [...loaded].reverse().find(panelWaits);
        setActive((current) => current ?? (waiting || loaded[loaded.length - 1]).id);
      })
      .catch((err) => logger.warn('[Assist] could not read the open panels:', err?.response?.data || err));
  }, [callSid, enabled]);

  useEffect(() => {
    reset();
    load();
    // Another call, or Assist off: an answer still on its way is not this one's.
    return () => { loadSeq.current += 1; };
  }, [reset, load]);

  useEffect(() => {
    if (!callSid || !enabled) return;
    // The socket is up by the time a call is on screen, so a connect seen
    // from here on is a reconnect.
    const onConnect = () => load();
    websocket.on('connect', onConnect);
    return () => websocket.off('connect', onConnect);
  }, [callSid, enabled, load]);

  useEffect(() => {
    if (!callSid || !enabled) return;
    // The same update can arrive twice (a retried push, two listeners):
    // only the first moves anything.
    const handled = new Map<string, number>();
    const onPanel = (data: any) => {
      const panel = data?.panel as Omit<AssistPanel, 'at'> | undefined;
      if (!panel?.id || (data.call_sid && data.call_sid !== callSid)) return;
      if (handled.get(panel.id) === panel.updated_at) return;
      handled.set(panel.id, panel.updated_at);
      upsert(panel, Date.now());
      // The workspace lets Assist do this one without asking: do it now.
      if (panel.kind === 'control' && panel.status === 'auto') void actRef.current?.(panel.id, 'confirm', panel);
      setTabs((prev) => (prev.includes(panel.id) ? prev : [...prev, panel.id]));
      const quiet = Date.now() - touchedAt.current > QUIET_MS;
      if (activeRef.current === null || activeRef.current === panel.id || quiet) {
        setActive(panel.id);
      } else {
        setUnseen((prev) => new Set(prev).add(panel.id));
      }
    };
    const onCleared = (data: any) => {
      if (data?.call_sid && data.call_sid !== callSid) return;
      handled.clear();
      clearedCount.current += 1;
      reset();
    };
    websocket.on('assist_panel', onPanel);
    websocket.on('assist_panels_cleared', onCleared);
    return () => {
      websocket.off('assist_panel', onPanel);
      websocket.off('assist_panels_cleared', onCleared);
    };
  }, [callSid, enabled, upsert, reset]);

  // Looking at a tab is seeing it.
  useEffect(() => {
    if (!active) return;
    setUnseen((prev) => {
      if (!prev.has(active)) return prev;
      const next = new Set(prev);
      next.delete(active);
      return next;
    });
  }, [active]);

  const touch = useCallback(() => { touchedAt.current = Date.now(); }, []);

  const show = useCallback((id: string) => {
    touchedAt.current = Date.now();
    setTabs((prev) => (prev.includes(id) ? prev : [...prev, id]));
    setActive(id);
  }, []);

  const close = useCallback((id: string) => {
    setTabs((prev) => {
      const rest = prev.filter((t) => t !== id);
      if (activeRef.current === id) setActive(rest[rest.length - 1] ?? null);
      return rest;
    });
  }, []);

  // `given`: a control the workspace lets Assist do without asking, taken
  // on by this desktop and not by a click. The server is told which, and
  // refuses if the offer has since become one that needs a click.
  const act = useCallback(async (id: string, what: 'confirm' | 'dismiss', given?: Omit<AssistPanel, 'at'>) => {
    if (!callSid) return;
    setBusy(id);
    try {
      const prep = (given ?? panelsRef.current.find((p) => p.id === id))?.prep;
      const res = await api.post<{ panel?: Omit<AssistPanel, 'at'> }>(
        `/api/calls/${callSid}/assist/panels/${id}/${what}`,
        what === 'confirm' ? { prep, automatic: !!given } : undefined);
      const taken = res.data?.panel;
      if (taken) upsert(taken, Date.now());
      // A call control is this desktop's to do. The server has just given
      // it to this tab alone; do it, then say what became of it.
      if (what === 'confirm' && taken?.kind === 'control' && taken.status === 'running') {
        let error: string | undefined;
        try {
          await runControl(callSid, taken);
        } catch (e: any) {
          error = e?.response?.data?.error || e?.message || 'It did not go through.';
        }
        const done = await api.post<{ panel?: Omit<AssistPanel, 'at'> }>(
          `/api/calls/${callSid}/assist/panels/${id}/done`, { prep: taken.prep, ok: !error, error });
        if (done.data?.panel) upsert(done.data.panel, Date.now());
      }
    } catch (err: any) {
      // 409 carries the panel as it stands (already handled, or running).
      const panel = err?.response?.data?.panel;
      if (panel) upsert(panel, Date.now());
      else logger.error(`[Assist] could not ${what} the action:`, err?.response?.data || err);
    } finally {
      setBusy(null);
    }
  }, [callSid, upsert]);

  actRef.current = act;
  const confirm = useCallback((id: string) => act(id, 'confirm'), [act]);
  const dismiss = useCallback((id: string) => act(id, 'dismiss'), [act]);

  return { panels, tabs, active, unseen, busy, show, close, confirm, dismiss, touch };
}

// ---------------------------------------------------------------------------
// Drawing a result from its shape
// ---------------------------------------------------------------------------

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const isScalar = (value: unknown) => value === null || ['string', 'number', 'boolean'].includes(typeof value);

/** "order_id" reads "Order ID", "placed_at" reads "Placed". */
export function labelOf(key: string): string {
  const words = key.replace(/[_-]+/g, ' ').replace(/([a-z])([A-Z])/g, '$1 $2').trim().split(/\s+/);
  if (words.length > 1 && words[words.length - 1].toLowerCase() === 'at') words.pop();
  const text = words.map((w) => (/^(id|sku|url|rma|eta)$/i.test(w) ? w.toUpperCase() : w.toLowerCase())).join(' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

const ISO_DATE = /^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$/;

export function textOf(value: unknown): string {
  if (value === null || value === undefined || value === '') return '';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'string' && ISO_DATE.test(value)) {
    const date = new Date(value);
    if (!Number.isNaN(date.getTime())) {
      const day = date.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
      // A date-only value, or one stamped at the start of the day, is a day.
      const hasTime = value.includes('T') && !/T00:00(:0[0-9])?(\.\d+)?(Z|[+-]00:?00)?$/.test(value);
      return hasTime ? `${day}, ${date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })}` : day;
    }
  }
  if (typeof value === 'string') {
    // A North American number as people write it.
    const phone = /^\+1(\d{3})(\d{3})(\d{4})$/.exec(value);
    if (phone) return `(${phone[1]}) ${phone[2]}-${phone[3]}`;
    // A one-word state from a system ("delivered", "gold") as a word.
    if (/^[a-z]{3,}$/.test(value)) return value.charAt(0).toUpperCase() + value.slice(1);
  }
  return String(value);
}

/** Keys that say whether the lookup worked, not something about the thing. */
const PLUMBING = new Set(['found', 'ok', 'success']);

/** `whole`: every plain field, including ones a result view leaves out (a
 *  "success" flag, an empty value). For what a confirm will send. */
function Rows({ record, whole = false }: { record: Record<string, unknown>; whole?: boolean }) {
  const rows = Object.entries(record).filter(([key, value]) =>
    isScalar(value) && (whole || (!PLUMBING.has(key) && key !== 'id' && textOf(value) !== '')));
  if (!rows.length) return null;
  return (
    <dl className="grid grid-cols-[112px_1fr] gap-x-3 gap-y-2 text-[13.5px]">
      {rows.map(([key, value]) => (
        <div key={key} className="contents">
          <dt className="text-ink-muted">{labelOf(key)}</dt>
          <dd className="text-ink break-words min-w-0">
            {textOf(value) || <span className="text-ink-dim">{value === null ? 'none' : 'empty'}</span>}
          </dd>
        </div>
      ))}
    </dl>
  );
}

const PRICE_KEY = /price|amount|cost|subtotal/i;
const TIME_KEY = /(^|_)(time|date|timestamp|at|when)$/i;
const NAME_KEY = /name|title|label|summary|description|event|status/i;
const money = (value: unknown) => {
  const text = String(value ?? '');
  const number = parseFloat(text.replace(/[^0-9.-]/g, ''));
  return { number, symbol: (/^[^0-9.-]+/.exec(text) || ['$'])[0] };
};

/** Things with a price: a name, how many, what it costs, and what they
 *  come to. */
function PricedList({ items }: { items: Record<string, unknown>[] }) {
  let total = 0;
  let symbol = '$';
  const rows = items.map((item) => {
    const entries = Object.entries(item).filter(([, v]) => isScalar(v) && textOf(v) !== '');
    const price = entries.find(([k]) => PRICE_KEY.test(k));
    const qty = entries.find(([k]) => /^(qty|quantity|count)$/i.test(k));
    const lead = entries.find(([k]) => NAME_KEY.test(k) && !PRICE_KEY.test(k)) || entries[0];
    const each = money(price?.[1]);
    const count = qty ? Number(qty[1]) || 1 : 1;
    total += (Number.isFinite(each.number) ? each.number : 0) * count;
    symbol = each.symbol;
    const rest = entries.filter((e) => e !== price && e !== qty && e !== lead && e[0] !== 'id');
    return { lead, count, each, rest };
  });
  return (
    <table className="w-full text-[13.5px] border-t border-rule">
      <tbody>
        {rows.map((row, index) => (
          <tr key={index} className="border-b border-rule align-top">
            <td className="py-2 pr-3">
              <div className="text-ink">{row.lead ? textOf(row.lead[1]) : ''}</div>
              {row.rest.length > 0 && (
                <div className="text-[12px] text-ink-muted">
                  {row.rest.map(([k, v]) => `${labelOf(k)} ${textOf(v)}`).join(' · ')}
                </div>
              )}
            </td>
            <td className="py-2 pr-3 text-ink-muted whitespace-nowrap">{row.count > 1 ? `${row.count} ×` : ''}</td>
            <td className="py-2 text-right text-ink whitespace-nowrap tabular-nums">
              {Number.isFinite(row.each.number) ? `${row.each.symbol}${row.each.number.toFixed(2)}` : ''}
            </td>
          </tr>
        ))}
        {rows.length > 1 && (
          <tr>
            <td className="py-2 font-semibold text-ink" colSpan={2}>Total</td>
            <td className="py-2 text-right font-semibold text-ink tabular-nums">{symbol}{total.toFixed(2)}</td>
          </tr>
        )}
      </tbody>
    </table>
  );
}

/** Things that happened, each at a time: a short timeline. */
function Timeline({ items }: { items: Record<string, unknown>[] }) {
  return (
    <ol className="relative ml-1.5 border-l border-rule-strong">
      {items.map((item, index) => {
        const entries = Object.entries(item).filter(([, v]) => isScalar(v) && textOf(v) !== '');
        const when = entries.find(([k]) => TIME_KEY.test(k));
        const lead = entries.find(([k]) => NAME_KEY.test(k)) || entries.find((e) => e !== when);
        const rest = entries.filter((e) => e !== when && e !== lead && e[0] !== 'id');
        return (
          <li key={index} className="relative pl-4 pb-3 last:pb-0">
            <span className="absolute -left-[4.5px] top-1.5 w-2 h-2 rounded-full bg-rule-strong" aria-hidden="true" />
            <div className="text-[13.5px] text-ink">{lead ? textOf(lead[1]) : ''}</div>
            <div className="text-[12px] text-ink-muted">
              {[when && textOf(when[1]), ...rest.map(([, v]) => textOf(v))].filter(Boolean).join(' · ')}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

/** A list of things: each a line led by what names it, the rest after. */
function List({ items }: { items: unknown[] }) {
  if (!items.length) return <p className="text-[13px] text-ink-muted">None.</p>;
  if (items.every(isRecord)) {
    const records = items as Record<string, unknown>[];
    const has = (pattern: RegExp) => records.every((r) => Object.keys(r).some((k) => pattern.test(k) && isScalar(r[k])));
    if (has(PRICE_KEY)) return <PricedList items={records} />;
    if (records.length > 1 && has(TIME_KEY)) return <Timeline items={records} />;
  }
  return (
    <ul className="border-t border-rule">
      {items.map((item, index) => {
        if (!isRecord(item)) {
          return <li key={index} className="py-2 border-b border-rule text-[13.5px] text-ink">{textOf(item)}</li>;
        }
        const fields = Object.entries(item).filter(([key, value]) => isScalar(value) && !PLUMBING.has(key) && textOf(value) !== '');
        const lead = fields.find(([key]) => /name|title|label|summary|description|event|status/i.test(key)) || fields[0];
        const rest = fields.filter((field) => field !== lead);
        return (
          <li key={index} className="py-2 border-b border-rule">
            {lead && <div className="text-[13.5px] text-ink">{textOf(lead[1])}</div>}
            {rest.length > 0 && (
              <div className="mt-0.5 flex flex-wrap gap-x-3 gap-y-0.5 text-[12px] text-ink-muted">
                {rest.map(([key, value]) => (
                  <span key={key}>{labelOf(key)} <span className="text-ink">{textOf(value)}</span></span>
                ))}
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

function Shape({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === '') {
    return <p className="text-[13px] text-ink-muted">Nothing came back.</p>;
  }
  if (isScalar(value)) return <p className="text-[13.5px] text-ink leading-relaxed whitespace-pre-wrap">{textOf(value)}</p>;
  if (Array.isArray(value)) return <List items={value} />;
  if (!isRecord(value)) return null;
  // A tool that wraps its list: {"result": [...]} or {"orders": [...]} alone.
  const keys = Object.keys(value).filter((key) => !PLUMBING.has(key));
  if (keys.length === 1 && Array.isArray(value[keys[0]])) return <List items={value[keys[0]] as unknown[]} />;
  if (value.found === false) return <p className="text-[13px] text-ink-muted">Nothing found for that.</p>;
  const nested = Object.entries(value).filter(([, v]) => !isScalar(v));
  return (
    <div className="space-y-4">
      <Rows record={value} />
      {nested.map(([key, inner]) => (
        <section key={key}>
          <h4 className="text-[12.5px] text-ink-muted mb-1.5">{labelOf(key)}</h4>
          {Array.isArray(inner) ? <List items={inner} /> : isRecord(inner) ? <Rows record={inner} /> : null}
        </section>
      ))}
    </div>
  );
}

/** All of a record: its plain fields, then whatever is nested in it. Used
 *  for what a prepared action will send, where nothing may be left out:
 *  the agent is about to confirm exactly this. */
function Tree({ record }: { record: Record<string, unknown> }) {
  const nested = Object.entries(record).filter(([, value]) => !isScalar(value));
  return (
    <div className="space-y-3">
      <Rows record={record} whole />
      {nested.map(([key, inner]) => (
        <section key={key}>
          <h4 className="text-[12.5px] text-ink-muted mb-1.5">{labelOf(key)}</h4>
          <div className="pl-3 border-l border-rule-strong">
            {Array.isArray(inner)
              ? inner.every(isScalar)
                ? (inner.length
                  ? <ul>{inner.map((item, index) => <li key={index} className="text-[13.5px] text-ink">{textOf(item) || (item === null ? 'none' : 'empty')}</li>)}</ul>
                  : <p className="text-[13px] text-ink-dim">empty list</p>)
                : (
                  <div className="space-y-3">
                    {inner.map((item, index) => (isRecord(item)
                      ? <Tree key={index} record={item} />
                      : <p key={index} className="text-[13.5px] text-ink">{isScalar(item) ? textOf(item) : JSON.stringify(item)}</p>))}
                  </div>
                )
              : isRecord(inner) ? <Tree record={inner} /> : null}
          </div>
        </section>
      ))}
    </div>
  );
}

/** What a prepared action will do, in the agent's words: the tool's name. */
const actionName = (panel: AssistPanel) => labelOf(panel.tool);

/** The words on the button that does what a waiting panel offers. */
export function confirmLabel(panel: AssistPanel): string {
  if (panel.kind === 'control') {
    return { hold: 'Put on hold', record: 'Start recording', translate: 'Start translating', callback: 'Create callback' }[panel.control || 'hold'];
  }
  return actionName(panel);
}

/** What was said just before Assist did this: why the tab is here. */
function Heard({ panel }: { panel: AssistPanel }) {
  if (!panel.heard?.text) return null;
  return (
    <p className="mb-2 text-[12px] text-ink-muted leading-snug">
      <span className="text-ai" aria-hidden="true">✦ </span>
      {panel.heard.role === 'agent' ? 'You said' : 'Heard'}: “{panel.heard.text}”
    </p>
  );
}

/** A lookup without the fields that only repeat its title ("Order ID 17"
 *  under "Order 17"). */
function tidy(result: unknown, title: string): unknown {
  if (!isRecord(result)) return result;
  return Object.fromEntries(Object.entries(result).filter(([key, value]) =>
    !(/(^|_)id$/i.test(key) && isScalar(value) && title.includes(String(value)))));
}

export function PanelBody({ panel, panels }: { panel: AssistPanel; panels: AssistPanels }) {
  return (
    <>
      <Heard panel={panel} />
      <PanelBodyInner panel={panel} panels={panels} />
    </>
  );
}

function PanelBodyInner({ panel, panels }: { panel: AssistPanel; panels: AssistPanels }) {
  const working = panels.busy === panel.id;
  if (panel.kind === 'result') {
    return (
      <>
        <h3 className="text-[18px] font-semibold text-ink leading-snug mb-3">{panel.title}</h3>
        <Shape value={tidy(panel.result, panel.title)} />
      </>
    );
  }
  if (panel.kind === 'control') {
    const verb = { hold: 'Put on hold', record: 'Start recording', translate: 'Start translating', callback: 'Create callback' }[panel.control || 'hold'];
    const reason = panel.control === 'callback' && typeof panel.args?.reason === 'string' ? panel.args.reason : '';
    const offered = panel.status === 'waiting' || panel.status === 'auto' || panel.status === 'failed';
    return (
      <>
        <h3 className="text-[18px] font-semibold text-ink leading-snug">{panel.title}</h3>
        <p className="text-[13px] text-ink-muted mt-1">
          {panel.status === 'waiting' && 'Assist suggests this. One click does it.'}
          {(panel.status === 'auto' || panel.status === 'running') && 'Doing it now.'}
          {panel.status === 'dismissed' && 'You set this aside. It was not done.'}
          {panel.status === 'failed' && (panel.error || 'This did not go through.')}
        </p>
        {reason && <p className="mt-3 text-[14px] text-ink leading-relaxed">{reason}</p>}
        {panel.status === 'confirmed' && (
          <p className="flex items-center gap-2 mt-3 text-[13.5px] text-ink">
            <CheckCircle2 size={16} className="text-status-success shrink-0" aria-hidden="true" />
            {panel.control === 'callback' ? 'Done. It is on the Callbacks list.' : 'Done. Use the call controls to change it.'}
          </p>
        )}
        {offered && (
          <div className="flex gap-2 mt-4">
            <Button variant="primary" disabled={working} onClick={() => panels.confirm(panel.id)}>
              {working ? 'Working…' : panel.status === 'failed' ? 'Try again' : verb}
            </Button>
            {panel.status === 'waiting' && (
              <Button disabled={working} onClick={() => panels.dismiss(panel.id)}>Not now</Button>
            )}
          </div>
        )}
      </>
    );
  }
  return (
    <>
      <h3 className="text-[18px] font-semibold text-ink leading-snug">{actionName(panel)}</h3>
      <p className="text-[13px] text-ink-muted mt-1 mb-3">
        {panel.status === 'waiting' && 'Assist prepared this. Nothing happens until you confirm.'}
        {panel.status === 'running' && 'Working on it.'}
        {panel.status === 'dismissed' && 'You set this aside. It was not done.'}
        {panel.status === 'confirmed' && 'Done.'}
        {panel.status === 'failed' && 'This did not go through.'}
      </p>
      <Tree record={panel.args} />
      {panel.status === 'failed' && (
        <p className="flex items-start gap-2 mt-3 text-[13px] text-status-error">
          <AlertCircle size={15} className="shrink-0 mt-0.5" aria-hidden="true" />
          {panel.error || 'It did not go through.'}
        </p>
      )}
      {(panel.status === 'waiting' || panel.status === 'failed') && (
        <div className="flex gap-2 mt-4">
          <Button variant="primary" disabled={working} onClick={() => panels.confirm(panel.id)}>
            {working ? 'Working…' : panel.status === 'failed' ? 'Try again' : actionName(panel)}
          </Button>
          {panel.status === 'waiting' && (
            <Button disabled={working} onClick={() => panels.dismiss(panel.id)}>Not now</Button>
          )}
        </div>
      )}
      {panel.status === 'confirmed' && (
        <div className="mt-4 pt-4 border-t border-rule">
          <p className="flex items-center gap-2 mb-3 text-[13.5px] text-ink">
            <CheckCircle2 size={16} className="text-status-success shrink-0" aria-hidden="true" />
            Confirmed
          </p>
          <Shape value={panel.result} />
        </div>
      )}
    </>
  );
}

/** A small picture of what the tab holds. */
function tabIcon(panel: AssistPanel) {
  if (panel.kind === 'control') {
    return { hold: Pause, record: Mic, translate: Languages, callback: PhoneCall }[panel.control || 'hold'];
  }
  return panel.kind === 'action' ? ClipboardCheck : FileText;
}

/** The tabs of what Assist opened. `home`: a first tab that is not a panel
 *  (the conversation with Assist), in front when `currentId` is null. */
export function PanelTabs({ open, currentId, panels, home, onShow, bare = false }: {
  open: AssistPanel[];
  currentId: string | null;
  panels: AssistPanels;
  home?: { label: string; onSelect: () => void; lit?: boolean };
  onShow?: (id: string) => void;
  /** Inside a header row that has its own edge and padding. */
  bare?: boolean;
}) {
  return (
    <>
      {/* Plain tabs: an icon and a name, the one in front underlined. No
          boxes or dividers, so a row of them reads as a line of text. */}
      {/* Scrolls sideways when the tabs outgrow the row, with no bar drawn:
          the tab in front is always brought into view. (A plain
          overflow-x also turned on a vertical bar, for the one pixel the
          underline hangs below the row.) */}
      <div
        className={cx('flex items-stretch gap-4 overflow-x-auto overflow-y-hidden [&::-webkit-scrollbar]:hidden',
          bare ? 'px-1.5' : 'px-5 border-b border-rule')}
        style={{ scrollbarWidth: 'none' }}
        role="tablist"
      >
        {home && (
          <div className={cx('relative flex items-center shrink-0 border-b-2',
            currentId === null ? 'border-ai text-ink' : 'border-transparent text-ink-muted hover:text-ink')}>
            <button
              type="button"
              role="tab"
              aria-selected={currentId === null}
              onClick={home.onSelect}
              className="pt-3 pb-2.5 text-[13px] font-medium inline-flex items-center gap-1.5 whitespace-nowrap"
            >
              <span className={home.lit === false ? 'text-ink-dim' : 'text-ai'} aria-hidden="true">✦</span>
              {home.label}
            </button>
          </div>
        )}
        {open.map((panel) => {
          const on = panel.id === currentId;
          const mark = panelWaits(panel) ? 'Waiting for you' : panels.unseen.has(panel.id) ? 'New' : null;
          const Icon = tabIcon(panel);
          return (
            <div
              key={panel.id}
              // The tab in front is in view, however many are open.
              // Scrolls the strip only: scrollIntoView also moved the page.
              ref={(el) => {
                const strip = el?.parentElement;
                if (on && el && strip) strip.scrollLeft = el.offsetLeft - (strip.clientWidth - el.offsetWidth) / 2;
              }}
              className={cx(
                'group relative flex items-center gap-1 shrink-0 border-b-2',
                on ? 'border-ai text-ink' : 'border-transparent text-ink-muted hover:text-ink',
              )}
            >
              <button
                type="button"
                role="tab"
                aria-selected={on}
                onClick={() => (onShow ? onShow(panel.id) : panels.show(panel.id))}
                className="pt-3 pb-2.5 text-[13px] font-medium inline-flex items-center gap-1.5 whitespace-nowrap"
              >
                <Icon size={14} className={on ? 'text-ink-muted' : 'text-ink-dim'} aria-hidden="true" />
                {panel.title}
                {mark && (
                  <span
                    role="img"
                    aria-label={mark}
                    title={mark}
                    className={cx('w-1.5 h-1.5 rounded-full', mark === 'New' ? 'bg-ai' : 'bg-sw-fuchsia')}
                  />
                )}
              </button>
              {/* Close shows on the tab in front, and on any tab under the pointer or with focus. */}
              <button
                type="button"
                aria-label={`Close ${panel.title}`}
                onClick={() => panels.close(panel.id)}
                className={cx(
                  'p-0.5 rounded text-ink-dim hover:text-ink focus-visible:opacity-100',
                  on ? 'opacity-100' : 'opacity-0 group-hover:opacity-100',
                )}
              >
                <X size={13} />
              </button>
            </div>
          );
        })}
      </div>
    </>
  );
}

/** `waiting`: Assist is on for the call. The widget then has its place from
 *  the start, empty, so the page does not shift when the first tool runs. */
export function AssistWidget({ panels, waiting = false }: { panels: AssistPanels; waiting?: boolean }) {
  const open = panels.tabs
    .map((id) => panels.panels.find((p) => p.id === id))
    .filter((p): p is AssistPanel => !!p);
  if (!open.length) {
    if (!waiting) return null;
    // Not on a narrow screen, where the widget lies over the rail: there it
    // appears only when it has something to show.
    return (
      <aside
        aria-label="Opened by Assist"
        className="w-[400px] shrink-0 h-full flex flex-col border-l border-rule bg-canvas max-lg:hidden"
      >
        <div className="h-[41px] shrink-0 border-b border-rule" />
        <p className="px-5 py-5 text-[13px] text-ink-dim leading-relaxed">
          Nothing open yet. What Assist looks up or prepares during the call opens here.
        </p>
      </aside>
    );
  }
  const current = open.find((p) => p.id === panels.active) || open[open.length - 1];

  return (
    <aside
      aria-label="Opened by Assist"
      // On a narrow screen there is no room for a third column: the widget
      // lies over the rail (closing its tabs brings the rail back).
      className="w-[400px] shrink-0 h-full flex flex-col border-l border-rule bg-canvas max-lg:absolute max-lg:inset-y-0 max-lg:right-0 max-lg:z-20 max-lg:w-[min(400px,100%)]"
      onPointerDown={panels.touch}
      onKeyDown={panels.touch}
    >
      <PanelTabs open={open} currentId={current.id} panels={panels} />
      <div className="flex-1 min-h-0 overflow-y-auto px-5 py-5" role="tabpanel">
        <PanelBody panel={current} panels={panels} />
      </div>
    </aside>
  );
}

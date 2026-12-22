// The backend serializes its UTC datetimes without a timezone designator
// (Python's naive isoformat: "2026-10-22T14:09:31.807545"). Browsers read such
// a string as local time, which shifts it by the viewer's UTC offset: a call
// that started a minute ago "starts" hours in the future for anyone west of
// UTC, and an elapsed-time counter clamped at zero shows 0:00. Read
// designator-less ISO strings as UTC.
const HAS_ZONE = /(Z|[+-]\d{2}:?\d{2})$/i;
const ISO_DATETIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

/** Milliseconds since the epoch for a server timestamp, or null when absent
 *  or unparseable. Numbers pass through as epoch milliseconds. */
export function parseServerTime(raw: unknown): number | null {
  if (raw == null || raw === '') return null;
  if (typeof raw === 'number') return Number.isFinite(raw) ? raw : null;
  const text = String(raw).trim();
  const iso = ISO_DATETIME.test(text) && !HAS_ZONE.test(text) ? `${text}Z` : text;
  const ms = new Date(iso).getTime();
  return Number.isFinite(ms) ? ms : null;
}

/** Whole seconds from a server timestamp until now (never negative). */
export function secondsSince(raw: unknown, now: number = Date.now()): number | null {
  const start = parseServerTime(raw);
  return start == null ? null : Math.max(0, Math.floor((now - start) / 1000));
}

/** How long a queued caller has waited for a person: the clock the backend's
 *  hold cap (the callback offer) runs on. Time with the AI or with an agent
 *  doesn't count. Falls back to the call's age when the backend sent no queue
 *  timeline. */
export function queueWaitSeconds(
  call: { queue_wait_earlier_seconds?: number; queue_wait_since?: string | null; created_at?: string },
  now: number = Date.now(),
): number {
  if (call.queue_wait_earlier_seconds == null && !call.queue_wait_since) {
    return secondsSince(call.created_at, now) ?? 0;
  }
  return (call.queue_wait_earlier_seconds ?? 0)
    + (call.queue_wait_since ? secondsSince(call.queue_wait_since, now) ?? 0 : 0);
}

import { parseServerTime } from './serverTime';

const DAY_MS = 24 * 60 * 60 * 1000;

function startOfDay(ms: number): number {
  const d = new Date(ms);
  d.setHours(0, 0, 0, 0);
  return d.getTime();
}

/** When a callback is due, in the viewer's own time: "Today 3:00 PM",
 *  "Tomorrow 9:30 AM", "Fri 3:00 PM", or with the date a week or more out. */
export function formatDue(raw: string | null, now: number = Date.now(), locale?: string): string {
  const due = parseServerTime(raw);
  if (due == null) return '';
  const date = new Date(due);
  const clock = date.toLocaleTimeString(locale, { hour: 'numeric', minute: '2-digit' });
  // Rounded: a day is 23 or 25 hours long when the clocks change.
  const ahead = Math.round((startOfDay(due) - startOfDay(now)) / DAY_MS);
  if (ahead === 0) return `Today ${clock}`;
  if (ahead === 1) return `Tomorrow ${clock}`;
  const day = ahead > 1 && ahead < 7
    ? date.toLocaleDateString(locale, { weekday: 'short' })
    : date.toLocaleDateString(locale, { month: 'short', day: 'numeric' });
  return `${day} ${clock}`;
}

/** The value a datetime-local input wants ("2026-12-23T15:00"), local time. */
export function toLocalInput(ms: number): string {
  const d = new Date(ms);
  const two = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}T${two(d.getHours())}:${two(d.getMinutes())}`;
}

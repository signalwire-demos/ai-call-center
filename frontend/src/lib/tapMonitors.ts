/**
 * The Listen panels in this tab monitoring each call. The tap room is joined
 * per socket, one per tab, so two panels on one call share it. If each
 * played every frame the audio would double, and if the first to stop left
 * the room it would silence the other while its tap streamed on. So the room
 * is left with the last panel, and one panel per call plays: the first one
 * open that isn't muted, so each panel's Mute does what it shows.
 */
interface Monitor {
  id: string;
  muted: boolean;
}

const monitors = new Map<string, Monitor[]>();

export function addMonitor(callId: string | number, monitorId: string, muted = false): void {
  const key = String(callId);
  const list = monitors.get(key) ?? [];
  if (!list.some((m) => m.id === monitorId)) monitors.set(key, [...list, { id: monitorId, muted }]);
}

export function setMonitorMuted(callId: string | number, monitorId: string, muted: boolean): void {
  const list = monitors.get(String(callId));
  const monitor = list?.find((m) => m.id === monitorId);
  if (monitor) monitor.muted = muted;
}

/** Whether it was the call's last panel, so the tap room can be left. */
export function removeMonitor(callId: string | number, monitorId: string): boolean {
  const key = String(callId);
  const list = (monitors.get(key) ?? []).filter((m) => m.id !== monitorId);
  if (list.length) {
    monitors.set(key, list);
    return false;
  }
  monitors.delete(key);
  return true;
}

export function playsFor(callId: string | number, monitorId: string): boolean {
  return (monitors.get(String(callId)) ?? []).find((m) => !m.muted)?.id === monitorId;
}

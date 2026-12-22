/**
 * Who is being listened to, shared by every Listen control on the page.
 *
 * Clicking a call in the calls list opens its contact, which swaps the list
 * for the contacts list: the row goes, so a Listen owned by the row's control
 * would stop a moment after it started. Here the Listen belongs to the call. Any control for that call shows it and can stop it, and it ends
 * when the last of them has been gone for a moment (HANDOVER_MS), which is
 * long enough for the contact page's control to arrive.
 */
import { create } from 'zustand';
import { callControlApi } from '../services/api';

export interface Listen {
  /** The name the server knows this listening by (monitor start/renew/stop). */
  session: string;
  /** The control that plays the audio; one at a time, or it plays twice. */
  player: string | null;
  /** Muted by the listener: kept when another control takes the playing
   * over, or the audio would come back on by itself. */
  muted: boolean;
}

interface ListenState {
  listens: Record<string, Listen>;
}

export const useListenStore = create<ListenState>(() => ({ listens: {} }));

/** How long a Listen outlives the last control on the page for its call. */
export const HANDOVER_MS = 4000;

// Controls on the page per call (not state: nothing renders from it).
const holders = new Map<string, number>();
// The pending stop of a call nobody holds.
const stops = new Map<string, number>();
// Calls with a Listen on its way: a second control must not start another.
const starting = new Set<string>();

/** Claim the starting of a call's Listen; false when one is on its way. */
export function beginStart(callId: string): boolean {
  if (starting.has(callId)) return false;
  starting.add(callId);
  return true;
}

export function endStart(callId: string): void {
  starting.delete(callId);
}

export function newListenSession(): string {
  return Math.random().toString(36).slice(2) + Date.now().toString(36);
}

export function setListening(callId: string, session: string, player: string | null): void {
  useListenStore.setState((s) => ({
    listens: { ...s.listens, [callId]: { session, player, muted: false } },
  }));
}

export function setMuted(callId: string, muted: boolean): void {
  useListenStore.setState((s) => {
    const current = s.listens[callId];
    if (!current || current.muted === muted) return s;
    return { listens: { ...s.listens, [callId]: { ...current, muted } } };
  });
}

/** Forget a Listen (the server is told separately, or told us). With a
 * session, only that listening: a newer one for the call is left alone. */
export function dropListen(callId: string, session?: string): void {
  useListenStore.setState((s) => {
    const current = s.listens[callId];
    if (!current || (session && current.session !== session)) return s;
    const rest = { ...s.listens };
    delete rest[callId];
    return { listens: rest };
  });
}

/** Take the playing of a Listen nobody is playing. */
export function claimPlayer(callId: string, instance: string): void {
  useListenStore.setState((s) => {
    const current = s.listens[callId];
    if (!current || current.player !== null) return s;
    return { listens: { ...s.listens, [callId]: { ...current, player: instance } } };
  });
}

export function releasePlayer(callId: string, instance: string): void {
  useListenStore.setState((s) => {
    const current = s.listens[callId];
    if (!current || current.player !== instance) return s;
    return { listens: { ...s.listens, [callId]: { ...current, player: null } } };
  });
}

/** Stop a Listen no control on the page has had for HANDOVER_MS, so the
 * call's tap does not stream on for nobody. */
export function stopIfUnheld(callId: string): void {
  // One pending stop per call, counted from the last leaving.
  window.clearTimeout(stops.get(callId));
  stops.set(callId, window.setTimeout(() => {
    stops.delete(callId);
    if ((holders.get(callId) ?? 0) > 0) return;
    const current = useListenStore.getState().listens[callId];
    if (!current) return;
    dropListen(callId, current.session);
    callControlApi.stopMonitor(callId, current.session).catch(() => {});
  }, HANDOVER_MS));
}

/** A control for this call is on the page; returns its leaving. */
export function holdCall(callId: string): () => void {
  holders.set(callId, (holders.get(callId) ?? 0) + 1);
  // Held again: a stop pending from an earlier leaving is off.
  window.clearTimeout(stops.get(callId));
  stops.delete(callId);
  return () => {
    const left = (holders.get(callId) ?? 1) - 1;
    if (left > 0) {
      holders.set(callId, left);
      return;
    }
    holders.delete(callId);
    stopIfUnheld(callId);
  };
}

export function isHeld(callId: string): boolean {
  return (holders.get(callId) ?? 0) > 0;
}

/**
 * ObserverControls: actions a user takes against a call they are not on.
 *
 * Listen (silent monitor), Whisper (coach the agent: supervisor is heard
 * only by the agent's leg), and Barge (full-audio join). Whisper/Barge are
 * conference-based actions so they only render for human calls; AI calls
 * have Takeover instead. Never render these on a call the user is
 * participating in: that's what CallControlPanel (participant) is for.
 *
 * Renders null when the user has no observer permission for this call type,
 * so the caller can embed it unconditionally in a row and let this component
 * decide visibility.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Ear, Megaphone, Mic } from 'lucide-react';
import { callControlApi } from '../../services/api';
import websocket from '../../services/websocket';
import { usePermissions } from '../../hooks/usePermissions';
import { useCallFabricContext } from '../../contexts/CallFabricContext';
import type { PermissionFlag } from '../../types';
import { AudioMonitor } from './AudioMonitor';
import { HowItWorks } from '@private';
import {
  useListenStore, newListenSession, setListening, dropListen, claimPlayer,
  releasePlayer, holdCall, isHeld, stopIfUnheld, beginStart, endStart, setMuted,
} from '../../stores/listenStore';
import toast from 'react-hot-toast';

export interface ObserverControlsProps {
  callId: string | number;
  /** What kind of call this is: selects the permission flag to gate on. */
  callType: 'ai' | 'human';
  /** Compact = icon-only button for dense rows; default shows a label. */
  compact?: boolean;
  /** Listen alone, with no player strip: for a list row, where there is no
   * room for Whisper, Barge or the monitor's own controls. The button is the
   * whole control (lit while listening, click again to stop). */
  listenOnly?: boolean;
  /** Fired after a successful listen-start, with the backend response body. */
  onListenStarted?: (response: unknown) => void;
  /** Fired after listen-stop. */
  onListenStopped?: () => void;
  /** Whether the panel is in use: a request on its way, a Listen, a Whisper
   * or Barge. A parent that re-picks which call it shows (the attention
   * bar) holds the call while it is. */
  onEngagedChange?: (engaged: boolean) => void;
}

type ObserverMode = 'whisper' | 'barge';

// How often a listening panel renews itself (the server's
// LISTENER_RENEW_SECONDS; it drops one silent for three times as long).
const LISTEN_RENEW_MS = 30_000;

export function ObserverControls({
  callId,
  callType,
  compact = false,
  listenOnly = false,
  onListenStarted,
  onListenStopped,
  onEngagedChange,
}: ObserverControlsProps) {
  const { can } = usePermissions();
  const { startObserverCall, stopObserverCall, observerCallState } = useCallFabricContext();
  // A Listen belongs to the call, not to this control (stores/listenStore):
  // every control for the call shows it, and it carries over from the calls
  // list's row to the contact page the row opens.
  const listenKey = String(callId);
  const listen = useListenStore((s) => s.listens[listenKey]);
  const listening = listen !== undefined;
  const listenSession = listen?.session;
  const instance = useRef(newListenSession()).current;
  // One control plays the audio, or two on the page would play it twice.
  const isPlayer = listen?.player === instance;
  const onListenStoppedRef = useRef(onListenStopped);
  onListenStoppedRef.current = onListenStopped;
  const [busy, setBusy] = useState(false);
  // Which observer join (whisper/barge) this instance started, if any.
  const [observerMode, setObserverMode] = useState<ObserverMode | null>(null);
  const observerModeRef = useRef<ObserverMode | null>(null);
  observerModeRef.current = observerMode;
  // Set in the setup too: StrictMode runs setup, cleanup, setup, and a ref
  // left false by that first cleanup would stop every Listen as it started.
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const onEngagedChangeRef = useRef(onEngagedChange);
  onEngagedChangeRef.current = onEngagedChange;
  const engaged = busy || listening || observerMode !== null;
  useEffect(() => { onEngagedChangeRef.current?.(engaged); }, [engaged]);

  // Gate on the right flag for this call type. Agents see nothing by default.
  const listenFlag: PermissionFlag =
    callType === 'human' ? 'can_listen_human_calls' : 'can_listen_ai_calls';
  const canListen = can(listenFlag);
  // Whisper/Barge are conference joins: human-handled calls only.
  const canWhisper = !listenOnly && callType === 'human' && can('can_whisper');
  const canBarge = !listenOnly && callType === 'human' && can('can_barge');

  const toggleListen = useCallback(async () => {
    if (busy) return;
    setBusy(true);
    try {
      if (listening) {
        await callControlApi.stopMonitor(callId, listenSession);
        dropListen(listenKey, listenSession);
        onListenStopped?.();
      } else {
        // Another control for this call is starting one: two would leave a
        // listening on the server that no Stop here knows about.
        if (!beginStart(listenKey)) return;
        try {
          const session = newListenSession();
          const res = await callControlApi.startMonitor(callId, session);
          setListening(listenKey, session, mountedRef.current ? instance : null);
          // Gone while it started, and no other control for the call is
          // here to play it or stop it.
          if (!isHeld(listenKey)) stopIfUnheld(listenKey);
          if (mountedRef.current) onListenStarted?.(res.data);
        } finally {
          endStart(listenKey);
        }
      }
    } catch (e: unknown) {
      const message =
        (e as { response?: { data?: { error?: string } } })?.response?.data?.error ||
        'Listen action failed';
      toast.error(message);
    } finally {
      setBusy(false);
    }
  }, [busy, listening, callId, listenKey, listenSession, instance, onListenStarted, onListenStopped]);

  const toggleObserver = useCallback(async (mode: ObserverMode) => {
    if (busy) return;
    setBusy(true);
    try {
      if (observerMode) {
        // Stop whichever join is active (the buttons are mutually exclusive).
        await stopObserverCall();
        setObserverMode(null);
      } else {
        const res = mode === 'whisper'
          ? await callControlApi.observeWhisper(callId)
          : await callControlApi.observeBarge(callId);
        await startObserverCall(res.data.dial_address);
        setObserverMode(mode);
        // The join carries the call's audio; Listening as well would play
        // it twice.
        if (listening) {
          dropListen(listenKey, listenSession);
          callControlApi.stopMonitor(callId, listenSession).catch(() => {});
          onListenStopped?.();
        }
        toast.success(mode === 'whisper'
          ? 'Whispering: only the agent hears you'
          : 'Barged in: everyone hears you');
      }
    } catch (e: unknown) {
      const message =
        (e as { response?: { data?: { error?: string } } })?.response?.data?.error ||
        `${mode === 'whisper' ? 'Whisper' : 'Barge'} failed`;
      toast.error(message);
    } finally {
      setBusy(false);
    }
  }, [busy, observerMode, listening, callId, listenKey, listenSession, startObserverCall, stopObserverCall, onListenStopped]);

  // A whisper or barge line that ends from the other side (the conference
  // dropped it, the call ended) leaves this panel no longer joined, and
  // Listen available again.
  useEffect(() => {
    if (observerCallState === 'idle' && observerMode !== null) setObserverMode(null);
  }, [observerCallState, observerMode]);

  // If this instance started a whisper/barge and unmounts (row disappears,
  // view changes), hang the observer call up rather than leaving audio live.
  useEffect(() => () => {
    if (observerModeRef.current) {
      stopObserverCall().catch(() => {});
    }
  }, [stopObserverCall]);

  // Listen outlives this control while another for the same call is on the
  // page, or arrives within a moment (the calls list's row giving way to the
  // contact page). With none left it stops, or the call's tap streams on for
  // nobody (holdCall).
  useEffect(() => holdCall(listenKey), [listenKey]);

  // Play it if nobody is, and hand the playing on when this control goes.
  useEffect(() => {
    if (listen && listen.player === null) claimPlayer(listenKey, instance);
  }, [listen, listenKey, instance]);
  useEffect(() => () => releasePlayer(listenKey, instance), [listenKey, instance]);

  // While it plays, the panel says it is still listening. A panel that stops
  // saying so (reloaded, closed) is dropped after a while, and the tap
  // stops once nobody is left (call_listen.LISTENER_STALE_SECONDS). Dropped
  // anyway (silent too long), it shows Listen again.
  useEffect(() => {
    // The control that plays it renews it.
    if (!listenSession || !isPlayer) return;
    // This listening only: a reply that arrives after it ended (a Stop, and
    // maybe a new Listen since) is not about the listening now.
    let current = true;
    const timer = window.setInterval(() => {
      callControlApi.renewMonitor(callId, listenSession)
        .then((res) => {
          if (current && res.data?.listening === false) {
            dropListen(listenKey, listenSession);
            onListenStoppedRef.current?.();
          }
        })
        .catch(() => {});
    }, LISTEN_RENEW_MS);
    return () => {
      current = false;
      window.clearInterval(timer);
    };
  }, [isPlayer, callId, listenKey, listenSession]);

  // Their own line joining a call (answering one, a takeover, a barge) ends
  // every Listen of theirs on the server (call_listen.stop_for_join), and
  // the call they joined plays on that line. Stop playing now rather than
  // at the next renewal.
  useEffect(() => {
    if (!listening) return;
    const handler = (data: { call_id?: number | null; call_sid?: string }) => {
      const id = String(callId);
      if (String(data?.call_id) !== id && data?.call_sid !== id) return;
      dropListen(listenKey);
      onListenStoppedRef.current?.();
    };
    websocket.on('listen_ended', handler);
    return () => websocket.off('listen_ended', handler);
  }, [listening, callId, listenKey]);

  // No gate satisfied: render nothing. Caller doesn't need to branch.
  if (!canListen && !canWhisper && !canBarge) return null;

  const base =
    'inline-flex items-center gap-1.5 rounded-md font-medium transition-colors disabled:opacity-50';
  const size = compact ? 'px-2 py-1 text-[11px]' : 'px-3 py-1.5 text-xs';
  const idleState =
    'bg-canvas-raised text-ink-muted border border-rule hover:text-ink hover:border-rule-strong';
  const activeState = 'bg-canvas-hover text-ink border border-rule-strong';
  const iconSize = compact ? 'w-3 h-3' : 'w-3.5 h-3.5';
  // A hosted deployment's link from each control to how it is built; not in
  // a list row, which has no room.
  const showRecipes = !listenOnly && !compact;

  return (
    <>
      {canListen && (
        <button
          type="button"
          onClick={toggleListen}
          disabled={busy || observerMode !== null}
          className={`${base} ${size} ${listening ? activeState : idleState}`}
          title={
            listening
              ? 'Stop listening to this call'
              : observerMode !== null
                ? 'You already hear this call'
                : `Silently listen to this ${callType === 'ai' ? 'AI' : 'human'} call`
          }
        >
          <Ear className={`${iconSize} ${listenOnly && listening ? 'text-live animate-pulse' : ''}`} />
          {listenOnly
            ? (listening ? 'Stop' : 'Listen')
            : !compact && (busy ? '...' : listening ? 'Stop' : 'Listen')}
        </button>
      )}
      {canListen && showRecipes && <HowItWorks feature="listen" name="Listen" />}
      {canWhisper && (
        <button
          type="button"
          onClick={() => toggleObserver('whisper')}
          disabled={busy || (observerMode !== null && observerMode !== 'whisper')}
          className={`${base} ${size} ${observerMode === 'whisper' ? activeState : idleState}`}
          title={
            observerMode === 'whisper'
              ? 'Stop whispering'
              : 'Whisper to the agent: the caller cannot hear you'
          }
        >
          <Mic className={iconSize} />
          {!compact && (observerMode === 'whisper' ? 'Stop' : 'Whisper')}
        </button>
      )}
      {canWhisper && showRecipes && <HowItWorks feature="whisper-agent" name="Whisper" />}
      {canBarge && (
        <button
          type="button"
          onClick={() => toggleObserver('barge')}
          disabled={busy || (observerMode !== null && observerMode !== 'barge')}
          className={`${base} ${size} ${observerMode === 'barge' ? activeState : idleState}`}
          title={
            observerMode === 'barge'
              ? 'Leave the call'
              : 'Barge into the call: everyone hears you'
          }
        >
          <Megaphone className={iconSize} />
          {!compact && (observerMode === 'barge' ? 'Leave' : 'Barge')}
        </button>
      )}
      {canBarge && showRecipes && <HowItWorks feature="barge" name="Barge" />}
      {listening && isPlayer && (
        // In a list row the audio plays with no strip of its own.
        <span className={listenOnly ? 'hidden' : 'contents'}>
        <AudioMonitor
          callId={String(callId)}
          initialMuted={listen?.muted}
          onMutedChange={(muted) => setMuted(listenKey, muted)}
          onClose={() => {
            dropListen(listenKey, listenSession);
            callControlApi.stopMonitor(callId, listenSession).catch(() => {});
            onListenStopped?.();
          }}
        />
        </span>
      )}
    </>
  );
}

export default ObserverControls;

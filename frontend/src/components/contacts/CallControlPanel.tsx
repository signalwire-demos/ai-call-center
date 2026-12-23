/**
 * CallControlPanel: participant controls for a call the user is currently on.
 *
 * Renders self actions (mute lives on the header) and participant actions
 * (hold, record, say, translate, request-backup, escalate, transfer,
 * return-to-queue).
 * Demonstrates SignalWire's real-time call control: calls are stateful
 * objects you command by UUID.
 *
 * Observer actions (Listen / Whisper / Barge) live in ObserverControls: they
 * apply to calls you are not on.
 */

import { useState, useCallback, useEffect, useRef } from 'react';
import {
  Circle,
  Users,
  ShieldAlert,
  ChevronDown,
  ChevronUp,
  StopCircle,
  Languages,
  Volume2,
  Send,
  Pause,
  Play,
  PhoneForwarded,
} from 'lucide-react';
import api, { callControlApi } from '../../services/api';
import type { TransferTargets } from '../../services/api';
import { returnQueueChoice } from '../../lib/returnQueue';
import { useCallCapabilities } from '../../hooks/useCallCapabilities';
import { useCallFabricContext } from '../../contexts/CallFabricContext';
import { useAuthStore } from '../../stores/authStore';
import { logger } from '../../lib/logger';
import { isSupervisory } from '../../lib/roles';
import { callControlAccess } from '../../lib/callControlAccess';
import type { Call } from '../../types/callcenter';
import { DemoTip, HowItWorks, useDemoTip, useSingleSeat } from '@private';
import { usePageTourStore } from '../../stores/pageTourStore';

// Same BCP-47 menu as the admin user editor so caller/agent vocabularies match.
import { ASSIST_CONTROL_EVENT, type AssistControlRequest } from './AssistWidget';
const TRANSLATE_LANGUAGES: { code: string; label: string }[] = [
  { code: 'en-US', label: 'English (US)' },
  { code: 'es-ES', label: 'Spanish' },
  { code: 'fr-FR', label: 'French' },
  { code: 'de-DE', label: 'German' },
  { code: 'it-IT', label: 'Italian' },
  { code: 'pt-BR', label: 'Portuguese (Brazil)' },
  { code: 'ja-JP', label: 'Japanese' },
  { code: 'zh-CN', label: 'Chinese (Mandarin)' },
  { code: 'ko-KR', label: 'Korean' },
  { code: 'ar-SA', label: 'Arabic' },
];

interface CallControlPanelProps {
  callId: number | string;
  callSid: string;
  isAICall: boolean;
  isHumanCall: boolean;
  isInConference: boolean;
  isRecording: boolean;
  userRole?: string;
  // Optional Call object: when provided, buttons gate on its
  // transport-specific capability set. Without it the hook returns the
  // conference set.
  call?: Call | null;
  onRecordingChange?: (recording: boolean) => void;
  /** The call Assist is on here: its offers of a call control are taken
   *  on only when they are for this call. */
  assistCallSid?: string | null;
  onBackupRequested?: () => void;
  onEscalateRequested?: () => void;
}

const SINGLE_SEAT_REASON =
  'Needs a second agent. A demo workspace has one seat: clone the project to try this with your team.';

export default function CallControlPanel({
  callId,
  // callSid, isAICall: accepted by callers (see props interface) but not used
  // by this panel's current control set.
  isHumanCall,
  isInConference,
  isRecording,
  assistCallSid,
  userRole = 'agent',
  call,
  onRecordingChange,
  onBackupRequested,
  onEscalateRequested,
}: CallControlPanelProps) {
  // Per-call capability set. UI buttons gate on these flags instead of
  // branching on transport directly.
  const caps = useCallCapabilities(call);
  const [showTtsInput, setShowTtsInput] = useState(false);
  const [ttsText, setTtsText] = useState('');
  // One send at a time: the caller hears every one, so a repeated or held
  // Enter must not queue the same message twice.
  const ttsSendingRef = useRef(false);
  const [isLoading, setIsLoading] = useState<string | null>(null); // track which action is loading
  const [expanded, setExpanded] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showTranslatePicker, setShowTranslatePicker] = useState(false);
  const [translateActive, setTranslateActive] = useState(false);
  const [translateFromLang, setTranslateFromLang] = useState<string>('es-ES');
  const [translateToLang, setTranslateToLang] = useState<string>('en-US');

  // Hosted 'visitor's are included: they run their own floor.
  const isSupervisor = isSupervisory(userRole);

  // Hold silences this browser's leg and plays the caller hold music
  // (CallFabricContext.hold, backend call_hold.py).
  const cf = useCallFabricContext();
  const { isOnHold, hold: holdCall } = cf;
  // Only the agent on the call holds it: it's their leg that goes silent.
  const onThisCall = !!cf.activeCall && cf.callState === 'active';

  const clearError = () => setError(null);

  const handleHold = useCallback(async () => {
    setIsLoading('hold');
    clearError();
    try {
      if (isOnHold) await cf.unhold(callId);
      else await cf.hold(callId);
    } catch (e: any) {
      setError(e?.response?.data?.error || e?.message || (isOnHold ? "Couldn't take the call off hold" : "Couldn't put the call on hold"));
    } finally {
      setIsLoading(null);
    }
  }, [callId, isOnHold, cf]);

  // A hold this agent started that outlived this panel (the page reloaded
  // mid-hold) is picked back up, so their side matches what the caller
  // hears. Checked once per call, counted only when an answer arrived.
  const userId = useAuthStore((s) => s.user?.id);
  const holdHydratedRef = useRef<string | number | null>(null);
  useEffect(() => {
    if (!onThisCall || isOnHold || !callId || holdHydratedRef.current === callId) return;
    let cancelled = false;
    callControlApi.holdStatus(callId)
      .then((res) => {
        if (cancelled) return undefined;
        holdHydratedRef.current = callId;
        if (res.data?.on_hold && userId != null && String(res.data.by_user_id) === String(userId)) {
          return holdCall(callId);
        }
        return undefined;
      })
      .catch((e) => logger.warn('[Hold] status check failed:', e));
    return () => { cancelled = true; };
  }, [callId, onThisCall, isOnHold, holdCall, userId]);

  const handleRecord = useCallback(async () => {
    setIsLoading('record');
    clearError();
    try {
      if (isRecording) {
        await callControlApi.stopRecording(callId);
        onRecordingChange?.(false);
      } else {
        await callControlApi.startRecording(callId);
        onRecordingChange?.(true);
      }
    } catch (e: any) {
      // It may be recording after all (the reply was lost and it couldn't be
      // stopped): show Stop, so it can be ended.
      if (e?.response?.data?.recording === true) onRecordingChange?.(true);
      setError(e.response?.data?.error || 'Failed to toggle recording');
    } finally {
      setIsLoading(null);
    }
  }, [callId, isRecording, onRecordingChange]);

  // Assist may take one of these controls on for the agent (a one-click
  // card in its widget, or at once when the workspace allows it). It asks
  // here, so the action is the button's own: same call, same state.
  useEffect(() => {
    const onAssistControl = (event: Event) => {
      const request = (event as CustomEvent<AssistControlRequest>).detail;
      // Only for the call these controls are for.
      if (!request || request.result || !assistCallSid || request.callSid !== assistCallSid) return;
      request.result = (async () => {
        if (request.control === 'hold') {
          if (!onThisCall) throw new Error('You are not on this call.');
          if (!isOnHold) await cf.hold(callId);
        } else if (request.control === 'record') {
          if (!isRecording) {
            await callControlApi.startRecording(callId);
            onRecordingChange?.(true);
          }
        } else if (request.control === 'translate') {
          const from = String(request.args.caller_language || '');
          // Into the agent's own language, as the offer recorded it.
          const to = String(request.args.agent_language || 'en-US');
          const known = (code: string) => TRANSLATE_LANGUAGES.some((l) => l.code === code);
          if (!known(from) || !known(to) || from === to) {
            throw new Error('Assist did not name a language this can translate.');
          }
          try {
            // Never over a pair that is already running: changing languages
            // is the Translate button's to do.
            await api.post(`/api/call-control/${callId}/translate/start`,
              { from_lang: from, to_lang: to, only_if_inactive: true });
            setTranslateFromLang(from);
            setTranslateToLang(to);
          } catch (e: any) {
            if (e?.response?.status !== 409 || !e.response.data?.active) throw e;
          }
          setTranslateActive(true);
        } else if (request.control === 'callback') {
          // The customer's number as the server worked it out (an outbound
          // call's "from" is ours). reuse_open: a second try after a lost
          // reply gets the callback already made, not another.
          const phone = String(request.args.phone_number || '');
          if (!phone) throw new Error('There is no number on this call to ring back.');
          await api.post('/api/callbacks', {
            phone_number: phone, call_id: callId, reason: String(request.args.reason || ''), reuse_open: true,
          });
        }
      })();
    };
    window.addEventListener(ASSIST_CONTROL_EVENT, onAssistControl);
    return () => window.removeEventListener(ASSIST_CONTROL_EVENT, onAssistControl);
  }, [callId, cf, onThisCall, isOnHold, isRecording, onRecordingChange, assistCallSid]);

  const handlePlayTts = useCallback(async () => {
    const text = ttsText.trim();
    if (!text || ttsSendingRef.current) return;
    ttsSendingRef.current = true;
    setIsLoading('tts');
    clearError();
    try {
      await callControlApi.playTts(callId, text);
      setTtsText('');
    } catch (e: any) {
      setError(e.response?.data?.error || "Couldn't send that to the caller");
    } finally {
      ttsSendingRef.current = false;
      setIsLoading(null);
    }
  }, [callId, ttsText]);

  const handleRequestBackup = useCallback(async () => {
    setIsLoading('backup');
    clearError();
    try {
      await callControlApi.requestBackup(callId);
      onBackupRequested?.();
    } catch (e: any) {
      setError(e.response?.data?.error || 'Nobody else is available for backup right now.');
    } finally {
      setIsLoading(null);
    }
  }, [callId, onBackupRequested]);

  // Hydrate translate state from backend so the panel reflects auto-started
  // translations and survives reloads / takeovers.
  useEffect(() => {
    // No call yet: there is nothing to ask about (an empty id requested
    // /api/call-control//translate/status).
    if (!callId) return undefined;
    let cancelled = false;
    callControlApi
      .getTranslateStatus(callId)
      .then((res) => {
        if (cancelled) return;
        setTranslateActive(res.data.active);
        if (res.data.from_lang) setTranslateFromLang(res.data.from_lang);
        if (res.data.to_lang) setTranslateToLang(res.data.to_lang);
        // Pre-fill from caller_language if no active session
        if (!res.data.active && res.data.caller_language) {
          setTranslateFromLang(res.data.caller_language);
        }
      })
      .catch(() => {
        // Silent: endpoint may 404 for non-conference calls; just leave defaults.
      });
    return () => {
      cancelled = true;
    };
  }, [callId]);

  const handleStartTranslate = useCallback(async () => {
    if (translateFromLang === translateToLang) {
      setError('Pick two different languages to translate between');
      return;
    }
    setIsLoading('translate');
    clearError();
    try {
      await callControlApi.startTranslate(callId, translateFromLang, translateToLang);
      setTranslateActive(true);
      setShowTranslatePicker(false);
    } catch (e: any) {
      setError(e.response?.data?.error || 'Failed to start translation');
      // A change of languages stops the running pair first: show what the
      // call has now, not the pair it had.
      callControlApi.getTranslateStatus(callId)
        .then((res) => setTranslateActive(res.data.active))
        .catch(() => {});
    } finally {
      setIsLoading(null);
    }
  }, [callId, translateFromLang, translateToLang]);

  const handleStopTranslate = useCallback(async () => {
    setIsLoading('translate');
    clearError();
    try {
      await callControlApi.stopTranslate(callId);
      setTranslateActive(false);
    } catch (e: any) {
      setError(e.response?.data?.error || 'Failed to stop translation');
    } finally {
      setIsLoading(null);
    }
  }, [callId]);

  const handleToggleTranslate = useCallback(() => {
    if (translateActive) {
      handleStopTranslate();
    } else {
      // Open picker to choose languages first
      setShowTranslatePicker((s) => !s);
    }
  }, [translateActive, handleStopTranslate]);

  const handleEscalate = useCallback(async () => {
    setIsLoading('escalate');
    clearError();
    try {
      await callControlApi.escalate(callId, true); // whisper mode by default
      onEscalateRequested?.();
    } catch (e: any) {
      setError(e.response?.data?.error || 'No supervisors available');
    } finally {
      setIsLoading(null);
    }
  }, [callId, onEscalateRequested]);

  // Return-to-queue: confirmation sheet with mandatory reason
  // code so the agent doesn't bounce callers reflexively. The reason gets
  // saved to Call.last_return_reason for supervisor reporting.
  const [showReturnSheet, setShowReturnSheet] = useState(false);
  const [returnReason, setReturnReason] = useState<string>('cannot-resolve');
  const [returnNote, setReturnNote] = useState('');
  // Return to queue can name another queue (transfer to a queue); empty is
  // the call's own.
  const [returnQueue, setReturnQueue] = useState('');

  // Transfer to a named agent: who can take it now, and the queues for
  // Return to queue, from one lookup.
  const [targets, setTargets] = useState<TransferTargets | null>(null);
  const returnChoice = returnQueueChoice(targets, returnQueue);
  const [showTransferSheet, setShowTransferSheet] = useState(false);
  const [transferTo, setTransferTo] = useState<number | null>(null);
  const [transferNote, setTransferNote] = useState('');
  const loadTargets = useCallback(async () => {
    try {
      const res = await callControlApi.transferTargets(callId);
      setTargets(res.data);
    } catch (e: any) {
      setError(e?.response?.data?.error || "Couldn't load who's available");
    }
  }, [callId]);
  const submitTransfer = useCallback(async () => {
    if (transferTo == null) return;
    setIsLoading('transfer');
    clearError();
    try {
      const res = await callControlApi.transfer(callId, {
        agent_id: transferTo,
        note: transferNote.trim() || undefined,
      });
      setShowTransferSheet(false);
      setTransferNote('');
      setTransferTo(null);
      // Like Return to queue: leaving ends the conference, and the caller's
      // own call flow rejoins them to wait for the new agent.
      if (res.data.frontend_action === 'sdk_hangup' && !(await cf.hangup())) {
        logger.warn('[Transfer] SDK hangup failed');
        setError(`Your line didn't hang up, so ${res.data.to.name} hasn't been offered the call yet. Hang up now to hand it over; otherwise it comes back to you in a few seconds.`);
      }
    } catch (e: any) {
      setError(e?.response?.data?.error || "Couldn't transfer the call");
    } finally {
      setIsLoading(null);
    }
  }, [callId, transferTo, transferNote, cf]);

  const submitReturn = useCallback(async () => {
    setIsLoading('return');
    clearError();
    try {
      const res = await callControlApi.returnToQueue(callId, {
        reason: returnReason,
        note: returnReason === 'other' ? returnNote.trim() || undefined : undefined,
        target_queue_slug: returnChoice.target || undefined,
      });
      // The backend has marked the call returned; the SDK hangup is what
      // leaves the conference.
      if (res.data.frontend_action === 'sdk_hangup' && !(await cf.hangup())) {
        logger.warn('[ReturnToQueue] SDK hangup failed (state already returned)');
        setError("Your line didn't hang up, so the caller is still with you. Hang up now to put them back in the queue.");
      }
      setShowReturnSheet(false);
      setReturnNote('');
      setReturnQueue('');
    } catch (e: any) {
      const data = e?.response?.data;
      // Soft-cap escalation hint from the backend.
      if (data?.must_escalate) {
        setError('Already returned twice. Escalate to a supervisor instead.');
      } else {
        setError(data?.error || 'Failed to return call to queue');
      }
    } finally {
      setIsLoading(null);
    }
  }, [callId, returnReason, returnNote, returnChoice.target, cf]);

  // Every primary control inside this panel (Hold, Record, Say,
  // Translate, Backup, Escalate) is gated on `isHumanCall` and a capability
  // check, and a panel header with nothing under it would be an empty Call
  // Controls dropdown. Per-button visibility is computed once so the header
  // can be skipped.
  //
  // Someone on the call who isn't handling it (a backup, an escalated
  // supervisor) sees only what the server lets them do.
  const { isHandler, ownsCall } = callControlAccess(call, userId, isSupervisor);
  const showHold = isHumanCall && onThisCall && isHandler && (caps.canHold || isOnHold);
  const showRecord = isHumanCall && ownsCall;  // recording perm gated server-side
  // calling.play on the caller's leg, in either transport.
  const showTts = isHumanCall && ownsCall;
  const showTranslate = isHumanCall && ownsCall && caps.canLiveTranslate;
  // Backup/Escalate add a second agent to the conference: multi-party only.
  // `isInConference` is a runtime gate: the agent has to be in the
  // conference for the operation to make sense.
  const showBackup = isHumanCall && ownsCall && caps.isMultiPartyCapable && isInConference;
  const showEscalate = isHumanCall && caps.isMultiPartyCapable && isInConference && !isSupervisor;
  // Blind transfer rides the conference's after-conference rejoin.
  const showTransfer = isHumanCall && isHandler && isInConference && caps.canTransfer;
  const showReturn = isHumanCall && isHandler && isInConference;
  // Hosted demo: the page's own hints (LiveCallTab's, then the tabs') come
  // first, these after: two at once sat on top of each other. "No hint up"
  // is read from the page itself, and has to hold for a moment: between one
  // of its hints going and the next coming there is an instant with none.
  const pageHintUp = usePageTourStore((s) => s.pointing || s.tabsHintUp);
  const [pageToured, setPageToured] = useState(false);
  useEffect(() => {
    if (!showHold || pageHintUp) {
      setPageToured(false);
      return;
    }
    const timer = window.setTimeout(() => setPageToured(true), 1500);
    return () => window.clearTimeout(timer);
  }, [showHold, pageHintUp]);
  const controlsTip = useDemoTip('demo-human-controls');
  // A hosted demo workspace is one person: nobody to transfer to or bring
  // on, and no way to add anyone. The two controls stay, greyed, and say why.
  const singleSeat = useSingleSeat();
  // The hint on Transfer opens leftward, clear of the pane's right edge,
  // unless the row has wrapped and Transfer sits near the left: there it
  // would run out of the pane the other way.
  const transferSpot = useRef<HTMLSpanElement | null>(null);
  const [handoffTipOpens, setHandoffTipOpens] = useState<'bottom-end' | 'bottom-start'>('bottom-end');
  useEffect(() => {
    const el = transferSpot.current;
    if (!el || !pageToured) return;
    setHandoffTipOpens(el.offsetLeft + el.offsetWidth >= 288 ? 'bottom-end' : 'bottom-start');
  }, [pageToured]);

  const hasAnyVisibleControl =
    showHold || showRecord || showTts || showTranslate
    || showBackup || showEscalate || showTransfer || showReturn;
  if (!hasAnyVisibleControl) return null;

  return (
    <div className="mt-3">
      {/* Toggle header */}
      <button
        onClick={() => setExpanded(!expanded)}
        className="flex items-center gap-2 text-xs text-gray-400 hover:text-gray-300 transition-colors mb-2"
      >
        {expanded ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
        <span className="uppercase tracking-wider font-medium">Call Controls</span>
      </button>

      {expanded && (
        <div className="space-y-2">
          {/* Primary control buttons */}
          <div className="relative flex flex-wrap items-center gap-2">
            {/* Hosted first visit: the call is theirs now, and these are
                what they can do with it. After the page's own hints (the
                last of those is the transcript's), one at a time. */}
            <DemoTip
              id="demo-human-controls"
              show={showHold && pageToured}
              title="The call is yours now"
              body="Hold plays music to the caller. Say speaks a line you type. Translate puts each of you in the other's language, live. Record saves the call: this demo records nothing until you press it, while your own install records every incoming call from the start."
              placement="bottom-start"
              autoAdvanceMs={12000}
            />
            {/* Hold: the caller hears music; this browser's leg is silent
                both ways until Resume. */}
            {showHold && (
              <button
                onClick={handleHold}
                disabled={isLoading === 'hold'}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium border transition-colors disabled:opacity-50 ${
                  isOnHold
                    ? 'bg-canvas-hover text-ink border-rule-strong'
                    : 'bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border-rule-strong'
                }`}
                title={
                  isOnHold
                    ? 'Take the caller off hold'
                    : "Put the caller on hold: they hear music, and neither of you hears the other until you resume"
                }
              >
                {isOnHold && <span className="w-1.5 h-1.5 rounded-full bg-status-warning flex-shrink-0" />}
                {isOnHold ? <Play className="w-3.5 h-3.5" /> : <Pause className="w-3.5 h-3.5" />}
                {isLoading === 'hold' ? '...' : isOnHold ? 'Resume' : 'Hold'}
              </button>
            )}

            {/* Record: only for human agent calls (AI calls auto-record via SWML).
                Button state is hydrated from GET /record/status on mount so it
                accurately reflects whether a manual recording session is live. */}
            {showRecord && (
              <button
                onClick={handleRecord}
                disabled={isLoading === 'record'}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium border transition-colors ${
                  isRecording
                    ? 'bg-canvas-hover text-ink border-rule-strong'
                    : 'bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border-rule-strong'
                } disabled:opacity-50`}
                title={
                  isRecording
                    ? 'Stop the manual recording session'
                    : 'Start recording this call on demand. AI calls already record by default via SWML.'
                }
              >
                {isRecording ? (
                  <>
                    <StopCircle className="w-3.5 h-3.5" />
                    <span className="flex items-center gap-1">
                      Stop
                      <span className="w-2 h-2 rounded-full bg-red-400 animate-pulse" />
                    </span>
                  </>
                ) : (
                  <>
                    <Circle className="w-3.5 h-3.5" />
                    {isLoading === 'record' ? '...' : 'Record'}
                  </>
                )}
              </button>
            )}
            {showRecord && <HowItWorks feature="record" name="Record" />}

            {/* Say to caller: typed text spoken into the caller's leg
                (calling.play, which needs a control_id; see
                call_control.play_into_call). The event stream confirms when
                it played. */}
            {showTts && (
              <button
                onClick={() => setShowTtsInput(!showTtsInput)}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium border transition-colors ${
                  showTtsInput
                    ? 'bg-canvas-hover text-ink border-rule-strong'
                    : 'bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border-rule-strong'
                }`}
                title="Type a message and the caller hears it spoken. Useful for reading back details, or when you can't talk."
              >
                <Volume2 className="w-3.5 h-3.5" />
                Say
              </button>
            )}

            {/* Live Translate toggle: human agent calls only */}
            {showTranslate && (
              <button
                onClick={handleToggleTranslate}
                disabled={isLoading === 'translate'}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium border transition-colors disabled:opacity-50 ${
                  translateActive || showTranslatePicker
                    ? 'bg-canvas-hover text-ink border-rule-strong'
                    : 'bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border-rule-strong'
                }`}
                title={translateActive ? `Translating ${translateFromLang} ↔ ${translateToLang}` : 'Start live translation'}
              >
                {translateActive && <span className="w-1.5 h-1.5 rounded-full bg-status-success flex-shrink-0" />}
                <Languages className="w-3.5 h-3.5" />
                {isLoading === 'translate'
                  ? '...'
                  : translateActive
                    ? `${translateFromLang.split('-')[0]}↔${translateToLang.split('-')[0]}`
                    : 'Translate'}
              </button>
            )}
            {showTranslate && <HowItWorks feature="translate" name="Translate" />}

            {/* Separator */}
            <div className="w-px h-6 bg-rule-strong mx-1" />

            {/* Listen/Whisper/Barge intentionally omitted: those are observer
                actions for calls you are not on. See ObserverControls. */}

            {/* Request Backup: multi-party only (conference). Bridge calls
                lack this capability. */}
            {showBackup && (
              <button
                onClick={handleRequestBackup}
                disabled={isLoading === 'backup' || singleSeat}
                title={singleSeat ? SINGLE_SEAT_REASON : 'Bring a colleague onto this call with you'}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border border-rule-strong rounded-lg text-sm font-medium transition-colors disabled:opacity-50"
              >
                <Users className="w-3.5 h-3.5" />
                {isLoading === 'backup' ? '...' : 'Backup'}
              </button>
            )}

            {/* Escalate to Supervisor: same multi-party gate as Backup. */}
            {showEscalate && (
              <button
                onClick={handleEscalate}
                disabled={isLoading === 'escalate'}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border border-rule-strong rounded-lg text-sm font-medium transition-colors disabled:opacity-50"
              >
                <ShieldAlert className="w-3.5 h-3.5" />
                {isLoading === 'escalate' ? '...' : 'Escalate'}
              </button>
            )}

            {/* Transfer, then Return to Queue. Return bounces the caller
                back into queue routing with the original AI context
                preserved, through a sheet that makes the agent pick a
                reason (so it isn't a "get rid of annoying caller"
                shortcut). Both show for the handling agent while they are
                in the conference; the permission decorator on the backend
                endpoint enforces revocable access. */}
            {showTransfer && (
              <span ref={transferSpot} className="relative inline-flex">
                <DemoTip
                  id="demo-human-handoff"
                  show={pageToured && !controlsTip.shouldShow}
                  title="Or hand it on"
                  body="Return to queue puts the caller back in line. Transfer and Backup hand the call to a colleague or bring one on: they are greyed out here because a demo workspace has one seat. Clone the project and they work with your team."
                  placement={handoffTipOpens}
                  autoAdvanceMs={12000}
                />
              <button
                onClick={() => {
                  setShowTransferSheet((s) => !s);
                  setShowReturnSheet(false);
                  void loadTargets();
                }}
                disabled={isLoading === 'transfer' || singleSeat}
                className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-sm font-medium border transition-colors disabled:opacity-50 ${
                  showTransferSheet
                    ? 'bg-canvas-hover text-ink border-rule-strong'
                    : 'bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border-rule-strong'
                }`}
                title={singleSeat ? SINGLE_SEAT_REASON : "Hand this caller to a colleague who's free now"}
              >
                <PhoneForwarded className="w-3.5 h-3.5" />
                {isLoading === 'transfer' ? '...' : 'Transfer'}
              </button>
              </span>
            )}

            {showReturn && (
              <button
                onClick={() => {
                  setShowReturnSheet((s) => !s);
                  setShowTransferSheet(false);
                  void loadTargets();
                }}
                disabled={isLoading === 'return'}
                className="flex items-center gap-1.5 px-3 py-1.5 bg-canvas-raised hover:bg-canvas-hover text-ink-muted hover:text-ink border border-rule-strong rounded-lg text-sm font-medium transition-colors disabled:opacity-50"
                title="Send this caller back to the queue for another agent"
              >
                <Users className="w-3.5 h-3.5" />
                {isLoading === 'return' ? '...' : 'Return to queue'}
              </button>
            )}
          </div>

          {/* Return-to-queue confirmation sheet: opens below the button row.
              Reason is mandatory (default: cannot-resolve). For "other", a
              free-text note becomes available so the agent can describe what
              didn't fit the canned reasons. Submission triggers the API call
              and the SDK hangup. */}
          {/* Transfer sheet: who's free now (everyone else listed, greyed,
              so it's clear why they can't be picked) and an optional note
              the other agent sees as the call rings. */}
          {showTransferSheet && (
            <div className="mt-2 p-3 bg-canvas-raised border border-rule-strong rounded-lg">
              <div className="text-[12px] text-ink-muted mb-2">Transfer to</div>
              {!targets ? (
                <div className="text-[12.5px] text-ink-muted mb-2">Loading…</div>
              ) : targets.agents.length === 0 ? (
                <div className="text-[12.5px] text-ink-muted mb-2 leading-relaxed">
                  There's no one else on this team yet. Add another agent under Settings, User
                  Management, then sign in as them in a second browser to hand a call over.
                </div>
              ) : (
                <div className="grid grid-cols-1 gap-1 mb-2 text-[12.5px] max-h-48 overflow-y-auto">
                  {targets.agents.map((agent) => (
                    <label
                      key={agent.id}
                      className={`flex items-center gap-2 ${agent.available ? 'cursor-pointer text-ink' : 'text-ink-dim'}`}
                    >
                      <input
                        type="radio"
                        name="transfer-to"
                        value={agent.id}
                        disabled={!agent.available}
                        checked={transferTo === agent.id}
                        onChange={() => setTransferTo(agent.id)}
                        className="accent-sw-fuchsia"
                      />
                      <span className="min-w-0 truncate">{agent.name}</span>
                      <span className="ml-auto flex items-center gap-1.5 text-[11.5px] text-ink-muted shrink-0">
                        <span className={`w-1.5 h-1.5 rounded-full ${agent.available ? 'bg-status-success' : 'bg-ink-faint'}`} />
                        {agent.available ? 'Available' : agent.status === 'available' ? 'No phone set up' : agent.status === 'busy' ? 'On a call' : agent.status === 'after-call' ? 'Wrapping up' : agent.status === 'break' ? 'On a break' : 'Offline'}
                      </span>
                    </label>
                  ))}
                </div>
              )}
              <input
                type="text"
                value={transferNote}
                onChange={(e) => setTransferNote(e.target.value)}
                maxLength={300}
                placeholder="Note for them (optional): what the caller needs"
                className="w-full mb-2 px-2 py-1.5 bg-canvas border border-rule-strong rounded text-[12.5px] text-ink placeholder:text-ink-dim focus:outline-none focus:border-ink-muted"
              />
              <div className="flex justify-end gap-2">
                <button
                  onClick={() => { setShowTransferSheet(false); setTransferNote(''); setTransferTo(null); }}
                  disabled={isLoading === 'transfer'}
                  className="px-3 py-1 text-[12px] text-ink-muted hover:text-ink"
                >
                  Cancel
                </button>
                <button
                  onClick={submitTransfer}
                  disabled={isLoading === 'transfer' || transferTo == null}
                  className="px-3 py-1 bg-sw-fuchsia hover:bg-sw-fuchsia/90 text-white rounded text-[12px] disabled:opacity-50"
                >
                  {isLoading === 'transfer' ? 'Transferring…' : 'Transfer'}
                </button>
              </div>
            </div>
          )}

          {showReturnSheet && (
            <div className="mt-2 p-3 bg-canvas-raised border border-rule-strong rounded-lg">
              {targets && returnChoice.showPicker && (
                <label className="flex items-center gap-2 mb-3 text-[12px] text-ink-muted">
                  Queue
                  <select
                    value={returnChoice.target || targets.current_queue || ''}
                    onChange={(e) => setReturnQueue(e.target.value === targets.current_queue ? '' : e.target.value)}
                    className="px-2 py-1 bg-canvas border border-rule-strong rounded text-[12.5px] text-ink focus:outline-none focus:border-ink-muted"
                  >
                    {returnChoice.needsChoice && <option value="" disabled>Choose a queue</option>}
                    {targets.queues.map((q) => (
                      <option key={q.slug} value={q.slug}>
                        {q.name}{q.slug === targets.current_queue ? ' (this call\'s queue)' : ''}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              <div className="text-[12px] text-ink-muted mb-2">
                Why are you returning this call to the queue?
              </div>
              <div className="grid grid-cols-1 gap-1 mb-2 text-[12.5px]">
                {[
                  ['wrong-queue',    'Wrong queue: caller belongs elsewhere'],
                  ['taking-break',   "Taking a break: can't take this call"],
                  ['cannot-resolve', "Can't resolve: needs different skill"],
                  ['caller-request', 'Caller asked for someone else'],
                  ['other',          'Other (add a note)'],
                ].map(([val, label]) => (
                  <label key={val} className="flex items-center gap-2 cursor-pointer text-ink">
                    <input
                      type="radio"
                      name="return-reason"
                      value={val}
                      checked={returnReason === val}
                      onChange={() => setReturnReason(val)}
                      className="accent-sw-fuchsia"
                    />
                    {label}
                  </label>
                ))}
              </div>
              {returnReason === 'other' && (
                <input
                  type="text"
                  value={returnNote}
                  onChange={(e) => setReturnNote(e.target.value)}
                  placeholder="Brief note (optional)"
                  className="w-full mb-2 px-2 py-1.5 bg-canvas border border-rule-strong rounded text-[12.5px] text-ink placeholder:text-ink-dim focus:outline-none focus:border-ink-muted"
                />
              )}
              <div className="flex justify-end gap-2">
                <button
                  onClick={() => { setShowReturnSheet(false); setReturnNote(''); setReturnQueue(''); }}
                  disabled={isLoading === 'return'}
                  className="px-3 py-1 text-[12px] text-ink-muted hover:text-ink"
                >
                  Cancel
                </button>
                <button
                  onClick={submitReturn}
                  disabled={isLoading === 'return' || returnChoice.needsChoice}
                  className="px-3 py-1 bg-sw-fuchsia hover:bg-sw-fuchsia/90 text-white rounded text-[12px] disabled:opacity-50"
                >
                  {isLoading === 'return' ? 'Returning…' : 'Return to queue'}
                </button>
              </div>
            </div>
          )}

          {/* Translate language picker (shown for the first start and for a mid-call language change) */}
          {showTranslatePicker && (
            <div className="p-3 bg-gray-800 rounded-lg border border-gray-700 space-y-2">
              <div className="text-xs text-gray-400 uppercase tracking-wider font-medium mb-1">
                Live Translate
              </div>
              <div className="flex items-center gap-2">
                <div className="flex-1">
                  <label className="block text-[10px] text-gray-500 mb-1 uppercase">Caller speaks</label>
                  <select
                    value={translateFromLang}
                    onChange={(e) => setTranslateFromLang(e.target.value)}
                    className="w-full px-2 py-1.5 bg-gray-700 border border-gray-600 rounded text-xs text-white"
                  >
                    {TRANSLATE_LANGUAGES.map((l) => (
                      <option key={l.code} value={l.code}>
                        {l.label} ({l.code})
                      </option>
                    ))}
                  </select>
                </div>
                <span className="text-gray-500 text-lg mt-4">↔</span>
                <div className="flex-1">
                  <label className="block text-[10px] text-gray-500 mb-1 uppercase">You speak</label>
                  <select
                    value={translateToLang}
                    onChange={(e) => setTranslateToLang(e.target.value)}
                    className="w-full px-2 py-1.5 bg-gray-700 border border-gray-600 rounded text-xs text-white"
                  >
                    {TRANSLATE_LANGUAGES.map((l) => (
                      <option key={l.code} value={l.code}>
                        {l.label} ({l.code})
                      </option>
                    ))}
                  </select>
                </div>
              </div>
              <div className="flex gap-2 pt-1">
                <button
                  onClick={handleStartTranslate}
                  disabled={isLoading === 'translate' || translateFromLang === translateToLang}
                  className="flex-1 px-3 py-1.5 bg-sw-fuchsia hover:bg-sw-fuchsia/90 text-white rounded text-xs font-medium transition-colors disabled:opacity-50"
                >
                  {isLoading === 'translate'
                    ? (translateActive ? 'Updating...' : 'Starting...')
                    : (translateActive ? 'Update languages' : 'Start translation')}
                </button>
                <button
                  onClick={() => setShowTranslatePicker(false)}
                  className="px-3 py-1.5 text-gray-400 hover:text-white text-xs"
                >
                  Cancel
                </button>
              </div>
            </div>
          )}

          {/* Active translation status with change-language button */}
          {translateActive && (
            <div className="flex items-center justify-between p-2 bg-canvas-raised border border-rule rounded text-xs">
              <span className="flex items-center gap-2 text-ink-muted">
                <span className="w-1.5 h-1.5 rounded-full bg-status-success flex-shrink-0" />
                <Languages className="w-3.5 h-3.5" />
                Translating <span className="mono">{translateFromLang}</span> ↔ <span className="mono">{translateToLang}</span>
              </span>
              <button
                onClick={() => setShowTranslatePicker(true)}
                className="text-ink-dim hover:text-ink underline"
              >
                Change languages
              </button>
            </div>
          )}

          {/* Say to caller */}
          {showTtsInput && (
            <div className="flex items-center gap-2">
              <label htmlFor="say-to-caller" className="sr-only">Say to the caller</label>
              <input
                id="say-to-caller"
                type="text"
                value={ttsText}
                maxLength={500}
                onChange={(e) => setTtsText(e.target.value)}
                onKeyDown={(e) => { if (e.key === 'Enter' && !e.repeat) handlePlayTts(); }}
                placeholder="Type what the caller should hear…"
                className="input flex-1 min-w-0"
                autoFocus
              />
              <button
                onClick={handlePlayTts}
                disabled={!ttsText.trim() || isLoading === 'tts'}
                className="btn-primary disabled:opacity-50"
              >
                <Send className="w-3.5 h-3.5" />
                {isLoading === 'tts' ? 'Sending…' : 'Say'}
              </button>
            </div>
          )}

          {/* AudioMonitor (tap-based listening) lives in ObserverControls: you
              only hear audio from calls you're observing, not calls you're on. */}

          {/* Error display */}
          {error && (
            <div className="flex items-center gap-2 p-2 bg-red-500/20 border border-red-500/50 rounded text-red-400 text-xs">
              <span>{error}</span>
              <button onClick={clearError} className="ml-auto hover:text-white">✕</button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

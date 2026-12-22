import { useCallback, useEffect, useRef, useState } from 'react';
import { AlertCircle, Mic, Volume2, X } from 'lucide-react';
import {
  preferredMicId,
  preferredSpeakerId,
  routeToSpeaker,
  setPreferredMic,
  setPreferredSpeaker,
  speakerSelectionSupported,
} from '../../lib/audioDevices';
import { logger } from '../../lib/logger';

// Audio devices: which microphone and speaker calls use in this browser,
// with a live mic level and a test sound. A choice applies straight away,
// including to a call in progress (CallFabricContext listens).

interface DeviceOption {
  id: string;
  label: string;
}

// A short two-note chime as a WAV, so it can play through a chosen speaker
// with setSinkId (Web Audio output can't be routed in every browser).
let chimeUrl: string | null = null;
function testSoundUrl(): string {
  if (chimeUrl) return chimeUrl;
  const rate = 44100;
  const notes: Array<[number, number]> = [[659.25, 0.18], [987.77, 0.34]];
  const total = notes.reduce((n, [, secs]) => n + Math.round(secs * rate), 0);
  const buffer = new ArrayBuffer(44 + total * 2);
  const view = new DataView(buffer);
  const text = (offset: number, value: string) =>
    [...value].forEach((ch, i) => view.setUint8(offset + i, ch.charCodeAt(0)));
  text(0, 'RIFF');
  view.setUint32(4, 36 + total * 2, true);
  text(8, 'WAVE');
  text(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);          // PCM
  view.setUint16(22, 1, true);          // mono
  view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  text(36, 'data');
  view.setUint32(40, total * 2, true);
  let offset = 44;
  for (const [freq, secs] of notes) {
    const count = Math.round(secs * rate);
    for (let i = 0; i < count; i++) {
      const t = i / rate;
      const envelope = Math.min(1, t / 0.005) * Math.exp(-t * 7);
      const sample = Math.sin(2 * Math.PI * freq * t) * envelope * 0.35;
      view.setInt16(offset, Math.max(-1, Math.min(1, sample)) * 0x7fff, true);
      offset += 2;
    }
  }
  chimeUrl = URL.createObjectURL(new Blob([buffer], { type: 'audio/wav' }));
  return chimeUrl;
}

function DevicePicker({ id, label, icon, value, devices, onChange }: {
  id: string;
  label: string;
  icon: React.ReactNode;
  value: string;
  devices: DeviceOption[];
  onChange: (id: string) => void;
}) {
  const missing = !!value && !devices.some((d) => d.id === value);
  return (
    <div>
      <label htmlFor={id} className="flex items-center gap-1.5 kicker mb-1.5">
        {icon}
        {label}
      </label>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)} className="input w-full">
        <option value="">System default</option>
        {devices.map((d) => (
          <option key={d.id} value={d.id}>{d.label}</option>
        ))}
        {missing && <option value={value}>Not connected</option>}
      </select>
      {missing && (
        <p className="mt-1 text-[11.5px] text-wait-soft">
          That device isn't connected. Calls use the system default until it is.
        </p>
      )}
    </div>
  );
}

export function AudioDevicesDialog({ onClose }: { onClose: () => void }) {
  const [mics, setMics] = useState<DeviceOption[]>([]);
  const [speakers, setSpeakers] = useState<DeviceOption[]>([]);
  const [micId, setMicId] = useState(() => preferredMicId() || '');
  const [speakerId, setSpeakerId] = useState(() => preferredSpeakerId() || '');
  const [micError, setMicError] = useState<string | null>(null);
  const [playing, setPlaying] = useState(false);
  const [soundError, setSoundError] = useState<string | null>(null);
  const meterRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);

  const refreshDevices = useCallback(async () => {
    try {
      const all = await navigator.mediaDevices.enumerateDevices();
      const pick = (kind: MediaDeviceKind, fallback: string) =>
        all
          .filter((d) => d.kind === kind && d.deviceId && d.deviceId !== 'default' && d.deviceId !== 'communications')
          .map((d, i) => ({ id: d.deviceId, label: d.label || `${fallback} ${i + 1}` }));
      setMics(pick('audioinput', 'Microphone'));
      setSpeakers(pick('audiooutput', 'Speaker'));
    } catch (err) {
      logger.warn('[Devices] could not list devices:', err);
    }
  }, []);

  useEffect(() => {
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose]);

  useEffect(() => {
    refreshDevices();
    const media = navigator.mediaDevices;
    media?.addEventListener?.('devicechange', refreshDevices);
    return () => media?.removeEventListener?.('devicechange', refreshDevices);
  }, [refreshDevices]);

  // Live level of the chosen mic while the dialog is open.
  useEffect(() => {
    const meter = meterRef.current;
    let stopped = false;
    let stream: MediaStream | null = null;
    let context: AudioContext | null = null;
    let frame = 0;
    (async () => {
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: micId ? { deviceId: { exact: micId } } : true,
        });
      } catch (err: any) {
        if (stopped) return;
        setMicError(
          err?.name === 'NotAllowedError'
            ? 'Allow microphone access for this site to test and choose a mic.'
            : err?.name === 'OverconstrainedError' || err?.name === 'NotFoundError'
            ? "That microphone isn't available."
            : "Couldn't open the microphone.",
        );
        return;
      }
      if (stopped) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      setMicError(null);
      // Names appear once the browser has mic permission.
      refreshDevices();
      context = new AudioContext();
      // Created after an await, so it can start suspended.
      context.resume().catch(() => undefined);
      const analyser = context.createAnalyser();
      analyser.fftSize = 1024;
      context.createMediaStreamSource(stream).connect(analyser);
      const samples = new Float32Array(analyser.fftSize);
      let level = 0;
      const draw = () => {
        analyser.getFloatTimeDomainData(samples);
        let sum = 0;
        for (const v of samples) sum += v * v;
        const rms = Math.sqrt(sum / samples.length);
        // -60 dB (room) to 0 dB, falling back gently.
        const target = Math.max(0, Math.min(1, (20 * Math.log10(rms || 1e-8) + 60) / 60));
        level = Math.max(target, level * 0.9);
        if (meter) meter.style.width = `${Math.round(level * 100)}%`;
        frame = requestAnimationFrame(draw);
      };
      draw();
    })();
    return () => {
      stopped = true;
      cancelAnimationFrame(frame);
      stream?.getTracks().forEach((t) => t.stop());
      context?.close().catch(() => undefined);
      if (meter) meter.style.width = '0%';
    };
  }, [micId, refreshDevices]);

  const chooseMic = (id: string) => {
    setMicId(id);
    setPreferredMic(id || null);
  };

  const chooseSpeaker = (id: string) => {
    setSpeakerId(id);
    setPreferredSpeaker(id || null);
  };

  const playTestSound = async () => {
    setSoundError(null);
    setPlaying(true);
    const audio = new Audio(testSoundUrl());
    audio.onended = () => setPlaying(false);
    try {
      await routeToSpeaker(audio, speakerId || null);
      await audio.play();
    } catch (err) {
      logger.warn('[Devices] test sound failed:', err);
      setPlaying(false);
      setSoundError("Couldn't play the test sound.");
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/60 backdrop-blur-sm" onClick={onClose} />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="audio-devices-title"
        className="relative bg-canvas-raised rounded-md shadow-panel w-full max-w-md"
      >
        <div className="flex items-center justify-between px-5 pt-5">
          <h3 id="audio-devices-title" className="font-heading text-[16px] font-semibold text-ink tracking-heading">
            Audio devices
          </h3>
          <button
            ref={closeRef}
            type="button"
            onClick={onClose}
            className="p-1 rounded text-ink-dim hover:text-ink"
            aria-label="Close"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        <p className="px-5 mt-1 text-[12.5px] text-ink-muted">
          Used for your calls in this browser. Changes apply right away, including to a call in progress;
          if you're muted, a new microphone takes over when you unmute.
        </p>

        <div className="px-5 py-4 space-y-5">
          <div className="space-y-2">
            <DevicePicker
              id="audio-mic"
              label="Microphone"
              icon={<Mic className="w-3.5 h-3.5" />}
              value={micId}
              devices={mics}
              onChange={chooseMic}
            />
            <div className="flex items-center gap-2.5">
              <div className="flex-1 h-1.5 rounded-full bg-canvas border border-rule overflow-hidden" aria-hidden>
                <div ref={meterRef} className="h-full w-0 bg-ai rounded-full" />
              </div>
              <span className="text-[11.5px] text-ink-dim shrink-0">Speak to test</span>
            </div>
            {micError && (
              <p className="text-[11.5px] text-urgent-soft flex items-start gap-1.5">
                <AlertCircle className="w-3 h-3 mt-0.5 shrink-0" />
                {micError}
              </p>
            )}
          </div>

          <div className="space-y-2">
            {speakerSelectionSupported ? (
              <DevicePicker
                id="audio-speaker"
                label="Speaker"
                icon={<Volume2 className="w-3.5 h-3.5" />}
                value={speakerId}
                devices={speakers}
                onChange={chooseSpeaker}
              />
            ) : (
              <div>
                <div className="flex items-center gap-1.5 kicker mb-1.5">
                  <Volume2 className="w-3.5 h-3.5" />
                  Speaker
                </div>
                <p className="text-[12px] text-ink-muted">
                  This browser plays calls through the system's output device. Change it in your
                  computer's sound settings.
                </p>
              </div>
            )}
            <button type="button" onClick={playTestSound} disabled={playing} className="btn-secondary disabled:opacity-50">
              <Volume2 className="w-3.5 h-3.5" />
              {playing ? 'Playing…' : 'Play test sound'}
            </button>
            {soundError && <p className="text-[11.5px] text-urgent-soft">{soundError}</p>}
          </div>
        </div>

        <div className="px-5 pb-5 flex justify-end">
          <button type="button" onClick={onClose} className="btn-primary">
            Done
          </button>
        </div>
      </div>
    </div>
  );
}

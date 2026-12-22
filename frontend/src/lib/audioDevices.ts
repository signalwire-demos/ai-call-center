// The agent's chosen microphone and speaker, kept in this browser. Device ids
// only mean something on this machine (and this site), so they never go to
// the server. Calls read them when they dial or answer; a change during a
// call reaches the live call through AUDIO_DEVICES_CHANGED.

import { logger } from './logger';

const MIC_KEY = 'audio-input-device';
const SPEAKER_KEY = 'audio-output-device';

export type AudioDeviceKind = 'mic' | 'speaker';
/** window event; `detail.kind` says which device changed. */
export const AUDIO_DEVICES_CHANGED = 'audio-devices-changed';

// Choices made on this page, so they apply even when storage refuses them.
const chosen = new Map<string, string | null>();

function read(key: string): string | null {
  if (chosen.has(key)) return chosen.get(key) ?? null;
  try {
    return localStorage.getItem(key) || null;
  } catch {
    return null;
  }
}

function write(key: string, value: string | null, kind: AudioDeviceKind) {
  chosen.set(key, value);
  try {
    if (value) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
  } catch {
    // Storage refused: the choice lasts for this page only.
  }
  window.dispatchEvent(new CustomEvent(AUDIO_DEVICES_CHANGED, { detail: { kind } }));
}

/** null means the system default. */
export const preferredMicId = () => read(MIC_KEY);
export const preferredSpeakerId = () => read(SPEAKER_KEY);
export const setPreferredMic = (id: string | null) => write(MIC_KEY, id, 'mic');
export const setPreferredSpeaker = (id: string | null) => write(SPEAKER_KEY, id, 'speaker');

/** Choosing the speaker needs HTMLMediaElement.setSinkId (not in Safari). */
export const speakerSelectionSupported =
  typeof HTMLMediaElement !== 'undefined' && 'setSinkId' in HTMLMediaElement.prototype;

/** The `audio` option for a dial or answer. A preference, not `exact`: an
 *  unplugged mic falls back to the default instead of failing the call. */
export function micConstraint(): boolean | MediaTrackConstraints {
  const id = preferredMicId();
  return id ? { deviceId: id } : true;
}

/** Move a live SignalWire call to the chosen mic. */
export async function applyMicToCall(call: any) {
  if (typeof call?.updateMicrophone !== 'function') return;
  const id = preferredMicId();
  try {
    await call.updateMicrophone(id ? { deviceId: id } : {});
  } catch (err) {
    logger.warn('[Devices] could not switch the microphone:', err);
  }
}

/** Play a SignalWire call through the chosen speaker. On connect there is
 *  nothing to do without a choice; after the agent goes back to the system
 *  default (`toDefault`), the call follows. */
export async function applySpeakerToCall(call: any, { toDefault = false } = {}) {
  if (!speakerSelectionSupported || typeof call?.updateSpeaker !== 'function') return;
  const id = preferredSpeakerId();
  if (!id && !toDefault) return;
  try {
    await call.updateSpeaker({ deviceId: id || 'default' });
  } catch (err) {
    logger.warn('[Devices] could not switch the speaker:', err);
  }
}

/** Web Audio output (the supervisor's listen monitor) to the chosen speaker,
 *  where the browser has AudioContext.setSinkId. `toDefault` as above. */
export function routeContextToSpeaker(ctx: AudioContext, { toDefault = false } = {}) {
  const setSink = (ctx as any).setSinkId;
  const id = preferredSpeakerId();
  if (typeof setSink !== 'function' || (!id && !toDefault)) return;
  Promise.resolve(setSink.call(ctx, id || '')).catch((err: unknown) => {
    logger.warn('[Devices] could not route the monitor to the chosen speaker:', err);
  });
}

/** Route a media element to the chosen speaker (the test sound). */
export async function routeToSpeaker(el: HTMLMediaElement, id: string | null) {
  if (!id || !speakerSelectionSupported) return;
  try {
    await (el as any).setSinkId(id);
  } catch (err) {
    logger.warn('[Devices] could not route audio to the chosen speaker:', err);
  }
}

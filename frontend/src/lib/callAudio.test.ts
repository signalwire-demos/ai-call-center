import { describe, expect, it } from 'vitest';
import { setOutgoingAudioEnabled } from './callAudio';

function sdkCall() {
  const mic = { kind: 'audio', enabled: true };
  const camera = { kind: 'video', enabled: true };
  return { mic, call: { peer: { instance: { getSenders: () => [{ track: mic }, { track: camera }] } } } };
}

describe('setOutgoingAudioEnabled', () => {
  it("switches the SDK call's microphone off", () => {
    const { mic, call } = sdkCall();
    expect(setOutgoingAudioEnabled(call, false)).toBe(1);
    expect(mic.enabled).toBe(false);
  });

  it('reaches the SDK call inside the wrapper of an outbound or answered call', () => {
    const { mic, call } = sdkCall();
    const wrapper = { mute: () => Promise.reject(new Error('Missing audio mute capability')), leg: call };
    expect(setOutgoingAudioEnabled(wrapper, false)).toBe(1);
    expect(mic.enabled).toBe(false);
  });

  it('says so when there is no peer connection to reach', () => {
    expect(setOutgoingAudioEnabled({ leg: {} }, false)).toBeNull();
  });
});

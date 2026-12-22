/** The RTCPeerConnection of a Call Fabric call, or undefined.
 *
 *  An outbound or answered call is a wrapper whose SDK call is ``leg``
 *  (CallFabricContext); the peer hangs off that, under whichever property name
 *  the current SDK build uses: ``peer``, ``peer.instance``,
 *  ``rtcPeerConnection``, or a ``getRTCPeerConnection()`` getter. The wrapper
 *  itself has none, and this is Mute's fallback on an agent's outbound call
 *  (its SDK mute is refused on conference-SWML dials). */
export function peerConnectionOf(activeCall: any): RTCPeerConnection | undefined {
  const call = activeCall?.leg ?? activeCall;
  return call?.peer?.instance
    || call?.peer
    || call?.rtcPeerConnection
    || (typeof call?.getRTCPeerConnection === 'function'
        ? call.getRTCPeerConnection()
        : undefined);
}

/** Enable or disable the call's outgoing audio tracks on its
 *  RTCPeerConnection, synchronously. Returns how many it toggled, or null
 *  when there is no peer connection to reach. */
export function setOutgoingAudioEnabled(activeCall: any, enabled: boolean): number | null {
  const peer = peerConnectionOf(activeCall);
  if (!peer || typeof peer.getSenders !== 'function') return null;
  let toggled = 0;
  for (const sender of peer.getSenders()) {
    if (sender.track?.kind === 'audio') {
      sender.track.enabled = enabled;
      toggled++;
    }
  }
  return toggled;
}

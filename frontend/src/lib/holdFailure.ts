// A hold request failed: may the agent's silenced side come back?
//
// - 'release': the server refused it (a 4xx, before anything played) or
//   says nothing is playing (on_hold false).
// - 'stay': the server says the music may be playing (SignalWire's reply to
//   the play was lost and it couldn't stop it): on hold until Resume works.
// - 'unconfirmed': no answer from the server itself (this reply lost, a
//   timeout, a proxy's 502 or 504, a crash after the music started). The
//   music may be playing, and asking now could beat the hold still being
//   made, so the agent stays silent until Resume, which stops the music if
//   it started and is harmless if it didn't.
export type HoldFailure = 'release' | 'stay' | 'unconfirmed';

export function holdFailure(error: unknown): HoldFailure {
  const response = (error as { response?: { status?: number; data?: { on_hold?: unknown } } } | null)?.response;
  if (!response) return 'unconfirmed';
  if (response.data?.on_hold === true) return 'stay';
  if (response.data?.on_hold === false) return 'release';
  const status = response.status ?? 0;
  return status >= 400 && status < 500 ? 'release' : 'unconfirmed';
}

/**
 * A deadline for the agent's own line to connect to a call they answered
 * (CallFabricContext's acceptCallAssignment / acceptCallAssignmentWithData).
 *
 * The softphone's dial and its start() wait on the softphone's socket. With
 * that socket dead and not yet noticed (a tab left open for hours, a network
 * change), neither ever settles: Answer would take the banner down and show
 * nothing, a Take of the same call would show a live call (timer, Mute, End
 * call) the agent was never on, and the server would re-queue the caller and
 * put the agent on Break behind that screen.
 *
 * One deadline covers the whole connect: each step gets what is left of it.
 */

/** Well inside the server's wait for an answered line to connect
 * (call_offers.ANSWERING_GRACE_SECONDS), so the agent is told while the call
 * is still theirs to try again. A healthy line connects in a few seconds. */
export const CONNECT_DEADLINE_MS = 15000;

export const CONNECT_FAILED_MESSAGE =
  "Your phone didn't connect to the call. Try again, and reload the page if it keeps happening.";

export class ConnectTimeout extends Error {
  constructor() {
    super(CONNECT_FAILED_MESSAGE);
    this.name = 'ConnectTimeout';
  }
}

export function connectDeadline(ms: number = CONNECT_DEADLINE_MS, now: () => number = Date.now) {
  const endsAt = now() + ms;
  return function within<T>(step: Promise<T>): Promise<T> {
    const left = endsAt - now();
    return new Promise<T>((resolve, reject) => {
      // Nothing left for this step: it fails even if it has already settled.
      if (left <= 0) {
        step.then(() => {}, () => {});
        reject(new ConnectTimeout());
        return;
      }
      const timer = setTimeout(() => reject(new ConnectTimeout()), left);
      step.then(
        (value) => {
          clearTimeout(timer);
          // A timer the browser ran late must not let a late step through.
          if (now() > endsAt) reject(new ConnectTimeout());
          else resolve(value);
        },
        (error) => { clearTimeout(timer); reject(error); },
      );
    });
  };
}

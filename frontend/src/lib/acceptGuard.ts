/**
 * One accept at a time, and none while already on a call (CallFabricContext's
 * acceptCallAssignment / acceptCallAssignmentWithData). A double click on
 * Answer, or Take / Answer now from the queue mid-call, would dial a second
 * leg into a conference: the mic would reach both, and Mute mute only one.
 *
 * `accepting` is a ref the guard sets while an accept runs; `onCall` says
 * whether this tab is on a call now.
 */
export function acceptGuard(accepting: { current: boolean }, onCall: () => boolean) {
  return <A extends unknown[]>(accept: (...args: A) => Promise<void>) =>
    async (...args: A): Promise<void> => {
      if (accepting.current) return;
      if (onCall()) {
        throw new Error("You're on a call. End it or hand it on before you take another.");
      }
      accepting.current = true;
      try {
        await accept(...args);
      } finally {
        accepting.current = false;
      }
    };
}

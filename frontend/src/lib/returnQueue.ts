import type { TransferTargets } from '../services/api';

/**
 * The queue a Return to queue sends the call to, and how the sheet asks for
 * it. A call with no queue (an AI call taken over before triage chose one)
 * has nowhere to go back to: the backend refuses it with no queue named, and
 * a select with no value shows the first queue as if it were chosen. Such a
 * call gets the only queue there is, or the agent picks one.
 */
export function returnQueueChoice(targets: TransferTargets | null, chosen: string) {
  const queues = targets?.queues ?? [];
  const hasQueue = !targets || !!targets.current_queue;
  const target = chosen || (!hasQueue && queues.length === 1 ? queues[0].slug : '');
  return {
    /** Sent as target_queue_slug; '' leaves the call's own queue. */
    target,
    showPicker: queues.length > 1 || (!hasQueue && queues.length > 0),
    /** No queue to go back to and none picked yet. */
    needsChoice: !hasQueue && !target,
  };
}

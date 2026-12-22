/**
 * After a Decline request fails: whether the banner should stay up for
 * another try. A refusal (4xx) means the offer is settled, so nothing is
 * left to decline. No answer, or a server error, and the decline may not
 * have happened: the agent can try again rather than wait the offer out
 * (and be put on Break for "missing" it).
 */
export function declineCanBeRetried(error: unknown): boolean {
  const status = (error as { response?: { status?: number } } | null)?.response?.status;
  return status == null || status >= 500;
}

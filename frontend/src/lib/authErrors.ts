// Did the server turn the session down, or just not answer?
//
// Only a refusal (a 4xx the server actually sent) means the tokens are no
// good. A request that never got an answer (backend restarting during a
// deploy, network down) or got a 5xx from it or from the proxy in front says
// nothing about the session: signing the user out on one of those would log
// out everyone who reloads during a deploy. 408 and 429 are "try again", not
// "no".
export function isAuthRefusal(error: unknown): boolean {
  const status = (error as { response?: { status?: number } } | null)?.response?.status;
  return typeof status === 'number' && status >= 400 && status < 500 && status !== 408 && status !== 429;
}

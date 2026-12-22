/** The stored transcript, then the live lines it doesn't hold yet.
 *
 *  A page loads the stored lines once and appends live ones from the socket.
 *  A live line that lands while the load is in flight, or the lines spoken
 *  while the socket was down (re-loaded after a reconnect), would otherwise be
 *  lost or doubled. Lines are matched by the stored row's id, which every
 *  transcription event carries: a "Yes." said twice is two rows, never one
 *  absorbing the other. A live line without an id can't be matched and is
 *  kept. Ids compare as strings: the API sends stored ids as numbers. */
export function mergeTranscript<T>(
  history: T[],
  live: T[],
  idOf: (line: T) => string | number | null | undefined,
): T[] {
  const key = (line: T) => {
    const id = idOf(line);
    return id == null || id === '' ? null : String(id);
  };
  const held = new Set<string>();
  for (const line of history) {
    const id = key(line);
    if (id) held.add(id);
  }
  return [...history, ...live.filter((line) => {
    const id = key(line);
    return !id || !held.has(id);
  })];
}

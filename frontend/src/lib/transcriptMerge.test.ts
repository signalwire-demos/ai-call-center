import { describe, expect, it } from 'vitest';
import { mergeTranscript } from './transcriptMerge';

type Line = { id: string | null; text: string };
const line = (id: string | null, text: string) => ({ id, text });
const idOf = (l: Line) => l.id;

describe('mergeTranscript', () => {
  it('keeps live lines the history does not hold, after it', () => {
    const history = [line('1', 'Hi'), line('2', 'Hello')];
    const live = [line('2', 'Hello'), line('3', 'I need help')];
    expect(mergeTranscript(history, live, idOf).map((l) => l.id)).toEqual(['1', '2', '3']);
  });

  it('keeps a "Yes." said again while the history was being read (Codex review)', () => {
    const history = [line('1', 'Yes.')];
    const live = [line('7', 'Yes.')];
    expect(mergeTranscript(history, live, idOf).map((l) => l.id)).toEqual(['1', '7']);
  });

  it('fills a gap from the history after a reconnect', () => {
    const live = [line('1', 'one'), line('4', 'four')];
    const history = [line('1', 'one'), line('2', 'two'), line('3', 'three')];
    expect(mergeTranscript(history, live, idOf).map((l) => l.text)).toEqual(['one', 'two', 'three', 'four']);
  });

  it('keeps a live line it cannot match', () => {
    expect(mergeTranscript([line('1', 'Hi')], [line(null, 'Hi')], idOf)).toHaveLength(2);
  });

  it('is the live lines when there is no history yet', () => {
    const live = [line('1', 'Hi')];
    expect(mergeTranscript([], live, idOf)).toEqual(live);
  });
});

describe('mergeTranscript ids', () => {
  it('matches a numeric stored id with the same id as a string (Codex review)', () => {
    const history = [{ id: 42 as number | string, text: 'Yes.' }];
    const live = [{ id: '42' as number | string, text: 'Yes.' }];
    expect(mergeTranscript(history, live, (l) => l.id)).toHaveLength(1);
  });
});

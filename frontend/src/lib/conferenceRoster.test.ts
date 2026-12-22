import { describe, expect, it } from 'vitest';
import type { ConferenceParticipant } from '../types/callcenter';
import { withJoined, withLeft, withOnCall } from './conferenceRoster';

const person = (participantId: string, participantType = 'agent', status = 'active') => ({
  id: Number(participantId.replace(/\D/g, '')) || 1,
  conferenceId: 7,
  participantType,
  participantId,
  status,
  joinedAt: '2026-11-03T15:25:00',
  isMuted: false,
  isDeaf: false,
}) as unknown as ConferenceParticipant;

const onCall = (roster: ConferenceParticipant[]) =>
  roster.filter(p => p.status === 'active').map(p => p.participantId);

describe('conference roster', () => {
  it('lists who was on the call before the page joined, ahead of later joins', () => {
    const roster = withOnCall([person('1', 'backup')], [person('293'), person('caller-leg', 'customer')]);
    expect(onCall(roster)).toEqual(['293', 'caller-leg', '1']);
  });

  it('does not list anyone twice', () => {
    const roster = withOnCall(withJoined([], person('293')), [person('293'), person('caller-leg', 'customer')]);
    expect(onCall(roster)).toEqual(['caller-leg', '293']);
  });

  it('keeps someone who left before the list arrived off the call', () => {
    // The list was read while the caller was still on; their leave got here first.
    const roster = withOnCall(withLeft([], 'caller-leg', person('caller-leg', 'customer')),
      [person('293'), person('caller-leg', 'customer')]);
    expect(onCall(roster)).toEqual(['293']);
  });

  it('marks a listed participant as left', () => {
    const roster = withLeft([person('293'), person('caller-leg', 'customer')], 'caller-leg');
    expect(onCall(roster)).toEqual(['293']);
  });

  it('brings someone back who rejoins after leaving', () => {
    const roster = withJoined(withLeft([person('293')], '293'), person('293'));
    expect(onCall(roster)).toEqual(['293']);
  });

  it('leaves the roster alone for a leave it cannot place', () => {
    const roster = [person('293')];
    expect(withLeft(roster, 'unknown')).toBe(roster);
  });
});

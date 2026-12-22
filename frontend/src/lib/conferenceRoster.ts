import type { ConferenceParticipant } from '../types/callcenter';

/** "On the call": who the page's conference room has named. Built from the
 *  room's join and leave events, and from the list of who was on the call
 *  when the page joined the room (withOnCall). People who left stay in it,
 *  marked left, so that list can't bring them back. */
type Roster = ConferenceParticipant[];

/** Someone joined (conference_participant_joined): listed, or brought up to
 *  date if they already were. */
export function withJoined(roster: Roster, participant: ConferenceParticipant): Roster {
  if (roster.some(p => p.participantId === participant.participantId)) {
    return roster.map(p => (p.participantId === participant.participantId ? participant : p));
  }
  return [...roster, participant];
}

/** Someone left (conference_participant_left). Kept as left even when the
 *  page hadn't listed them: the list from joining the room was read before
 *  they left, can arrive after this, and would show them on the call for
 *  the rest of it. */
export function withLeft(roster: Roster, leftId: string, participant?: ConferenceParticipant): Roster {
  if (roster.some(p => p.participantId === leftId)) {
    return roster.map(p => (p.participantId === leftId ? { ...p, status: 'left' as const } : p));
  }
  return participant ? [...roster, { ...participant, status: 'left' as const }] : roster;
}

/** Who was on the call when the page joined the room (the join_conference
 *  acknowledgement), listed first. Adds only people no event has named: an
 *  event is newer than this list, whichever of the two arrived first. */
export function withOnCall(roster: Roster, participants: ConferenceParticipant[]): Roster {
  const named = new Set(roster.map(p => p.participantId));
  const earlier = participants.filter(p => !named.has(p.participantId));
  return earlier.length ? [...earlier, ...roster] : roster;
}

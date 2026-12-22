import { Call } from '../types/callcenter';

type ContactRef = { id: number; phone?: string | null };

const TERMINAL = new Set(['ended', 'completed', 'failed']);

/** Is this call the contact's? Linked by contact id, or, before the call is
 *  linked, by the contact's number on the far side of it. */
export function callIsForContact(call: Call, contact: ContactRef): boolean {
  if (call.contact_id === contact.id || (call as any).contactId === contact.id) {
    return true;
  }
  if (!contact.phone) return false;
  if (call.direction === 'outbound') {
    return (call as any).destination === contact.phone;
  }
  return call.from_number === contact.phone ||
         (call as any).fromNumber === contact.phone ||
         call.phoneNumber === contact.phone;
}

/** Ids of the contacts with a live call among ``calls``: the desk's live
 *  calls and queue, so the Contacts list shows the same calls those views do
 *  (and only the ones this user may see). */
export function contactsOnCall(calls: Call[], contacts: ContactRef[]): Set<number> {
  const live = calls.filter((c) => !TERMINAL.has(c.status || ''));
  const ids = new Set<number>();
  if (live.length === 0) return ids;
  for (const contact of contacts) {
    if (live.some((c) => callIsForContact(c, contact))) ids.add(contact.id);
  }
  return ids;
}

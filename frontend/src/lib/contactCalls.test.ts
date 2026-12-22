import { describe, expect, it } from 'vitest';
import type { Call } from '../types/callcenter';
import { callIsForContact, contactsOnCall } from './contactCalls';

const call = (fields: Record<string, unknown>) => ({ status: 'active', direction: 'inbound', ...fields }) as unknown as Call;

describe('callIsForContact', () => {
  it('matches a call linked to the contact', () => {
    expect(callIsForContact(call({ contact_id: 7 }), { id: 7, phone: '+15550001' })).toBe(true);
    expect(callIsForContact(call({ contactId: 7 }), { id: 7 })).toBe(true);
  });

  it('matches an unlinked call by the number on the far side', () => {
    expect(callIsForContact(call({ from_number: '+15550001' }), { id: 7, phone: '+15550001' })).toBe(true);
    expect(callIsForContact(call({ direction: 'outbound', destination: '+15550001' }), { id: 7, phone: '+15550001' })).toBe(true);
    // An outbound call's caller id is ours, not the contact's.
    expect(callIsForContact(call({ direction: 'outbound', from_number: '+15550001', destination: '+15559999' }),
      { id: 7, phone: '+15550001' })).toBe(false);
  });

  it('does not match a contact without a number to an unlinked call', () => {
    expect(callIsForContact(call({ from_number: '' }), { id: 7, phone: '' })).toBe(false);
  });
});

describe('contactsOnCall', () => {
  const contacts = [{ id: 1, phone: '+1' }, { id: 2, phone: '+2' }, { id: 3, phone: '+3' }];

  it('lists contacts with a live call, waiting ones included', () => {
    const ids = contactsOnCall([
      call({ contact_id: 1, status: 'active' }),
      call({ from_number: '+2', status: 'waiting' }),
    ], contacts);
    expect([...ids].sort()).toEqual([1, 2]);
  });

  it('leaves out calls that have ended', () => {
    expect(contactsOnCall([call({ contact_id: 3, status: 'ended' })], contacts).size).toBe(0);
  });
});

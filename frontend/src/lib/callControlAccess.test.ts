import { describe, expect, it } from 'vitest';
import { callControlAccess, hangUpControls } from './callControlAccess';

// The call as Call.to_dict sends it: Dana (7) is handling it, owned by the
// admin (1) who owns every inbound call in clone-and-own.
const call = { handler_agent_id: 7, assigned_agent_id: 7, userId: 1 };

describe('callControlAccess', () => {
  it('lets the handling agent use every control', () => {
    expect(callControlAccess(call, 7, false)).toEqual({ isHandler: true, ownsCall: true });
  });

  it('gives an agent backup none of the handler or owner controls', () => {
    expect(callControlAccess(call, 9, false)).toEqual({ isHandler: false, ownsCall: false });
  });

  it('gives a supervisor on the call the owner controls but not the handler ones', () => {
    expect(callControlAccess(call, 3, true)).toEqual({ isHandler: false, ownsCall: true });
  });

  it('knows who took a call over, with nobody assigned', () => {
    const takenOver = { handler_agent_id: 5, assigned_agent_id: undefined, userId: 5 };
    expect(callControlAccess(takenOver, 5, false)).toEqual({ isHandler: true, ownsCall: true });
    expect(callControlAccess(takenOver, 7, false).isHandler).toBe(false);
  });

  it('leaves it to the server when it does not know', () => {
    expect(callControlAccess(null, 9, false)).toEqual({ isHandler: true, ownsCall: true });
    expect(callControlAccess({ assigned_agent_id: 7 }, 9, false).isHandler).toBe(true);
  });

  it('matches ids sent as strings', () => {
    expect(callControlAccess(call, '7', false).isHandler).toBe(true);
  });
});

describe('hangUpControls', () => {
  it('lets the handling agent end the call', () => {
    expect(hangUpControls(true, false)).toEqual({ leave: false, endForEveryone: true });
  });

  it('lets a backup leave without hanging the customer up', () => {
    expect(hangUpControls(false, false)).toEqual({ leave: true, endForEveryone: false });
  });

  it('lets an escalated supervisor leave, and end the call only on purpose', () => {
    expect(hangUpControls(false, true)).toEqual({ leave: true, endForEveryone: true });
  });
});

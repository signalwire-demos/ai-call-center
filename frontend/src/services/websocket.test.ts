import { describe, expect, it } from 'vitest';
import type { Socket } from 'socket.io-client';
import { WebSocketService } from './websocket';

// Just enough of a Socket.IO client socket: per-event handler sets, and a
// way to deliver an event the way the server would.
function fakeSocket() {
  const handlers = new Map<string, Set<(data: any) => void>>();
  const emitted: Array<[string, any]> = [];
  const socket = {
    on(event: string, cb: (data: any) => void) {
      if (!handlers.has(event)) handlers.set(event, new Set());
      handlers.get(event)!.add(cb);
      return socket;
    },
    off(event: string, cb?: (data: any) => void) {
      if (cb) handlers.get(event)?.delete(cb);
      else handlers.delete(event);
      return socket;
    },
    emit(event: string, data: any) {
      emitted.push([event, data]);
      return socket;
    },
  };
  const deliver = (event: string, data: any) => handlers.get(event)?.forEach((cb) => cb(data));
  const count = (event: string) => handlers.get(event)?.size ?? 0;
  return { socket: socket as unknown as Socket, deliver, count, emitted };
}

describe('WebSocketService', () => {
  it('attaches listeners registered before the socket exists', () => {
    const ws = new WebSocketService();
    const got: unknown[] = [];
    ws.on('kb_fact', (d) => got.push(d));
    const s = fakeSocket();
    ws.setSocket(s.socket);
    s.deliver('kb_fact', 1);
    expect(got).toEqual([1]);
  });

  it('delivers each event once, however often a listener is registered', () => {
    const ws = new WebSocketService();
    const s = fakeSocket();
    ws.setSocket(s.socket);
    const got: unknown[] = [];
    const cb = (d: unknown) => got.push(d);
    ws.on('kb_fact', cb);
    ws.on('kb_fact', cb);
    s.deliver('kb_fact', 'x');
    expect(got).toEqual(['x']);
  });

  it('moves listeners to a new socket and off the old one', () => {
    const ws = new WebSocketService();
    const first = fakeSocket();
    const second = fakeSocket();
    const got: unknown[] = [];
    ws.setSocket(first.socket);
    ws.on('coaching_suggestion', (d) => got.push(d));
    ws.setSocket(second.socket);
    first.deliver('coaching_suggestion', 'old');
    second.deliver('coaching_suggestion', 'new');
    expect(got).toEqual(['new']);
    expect(first.count('coaching_suggestion')).toBe(0);
  });

  it('removes only its own handler from the shared socket', () => {
    const ws = new WebSocketService();
    const s = fakeSocket();
    ws.setSocket(s.socket);
    const someoneElse = () => {};
    s.socket.on('call_update', someoneElse);
    const mine = () => {};
    ws.on('call_update', mine);
    ws.off('call_update', mine);
    expect(s.count('call_update')).toBe(1);
  });

  it('keeps nothing attached after sign-out and emits on the current socket only', () => {
    const ws = new WebSocketService();
    const s = fakeSocket();
    ws.setSocket(s.socket);
    ws.on('demo_phone_verified', () => {});
    ws.setSocket(null);
    expect(s.count('demo_phone_verified')).toBe(0);
    ws.emit('watch_workspace', { workspace_id: 'w1' });
    expect(s.emitted).toEqual([]);
    const next = fakeSocket();
    ws.setSocket(next.socket);
    ws.emit('watch_workspace', { workspace_id: 'w1' });
    expect(next.emitted).toEqual([['watch_workspace', { workspace_id: 'w1' }]]);
    expect(next.count('demo_phone_verified')).toBe(1);
  });
});

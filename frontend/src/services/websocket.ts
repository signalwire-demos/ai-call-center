import { Socket } from 'socket.io-client';

// Listeners on the tab's one Socket.IO connection, the one SocketContext
// opens and hands over with setSocket(). Modules that aren't React
// components (or would rather not take the context) subscribe here.
// Listeners registered before the socket exists, or across a socket swap
// (sign-out, another account signing in), are moved onto the new one.
// Room joins emitted through here are the shared socket's: anything this
// tab's own UI listens to will hear what they bring in.
export class WebSocketService {
  private socket: Socket | null = null;
  private listeners: Map<string, Set<(data: any) => void>> = new Map();

  setSocket(socket: Socket | null) {
    if (socket === this.socket) return;
    const previous = this.socket;
    this.socket = socket;
    this.listeners.forEach((callbacks, event) => {
      callbacks.forEach((callback) => {
        // Always with the handler: the socket is shared, and off(event)
        // alone would strip every other component's listener too.
        previous?.off(event, callback);
        socket?.on(event, callback);
      });
    });
  }

  on(event: string, callback: (data: any) => void) {
    if (!this.listeners.has(event)) {
      this.listeners.set(event, new Set());
    }
    const callbacks = this.listeners.get(event)!;
    if (callbacks.has(callback)) return;
    callbacks.add(callback);
    this.socket?.on(event, callback);
  }

  off(event: string, callback: (data: any) => void) {
    this.listeners.get(event)?.delete(callback);
    this.socket?.off(event, callback);
  }

  emit(event: string, data: any) {
    this.socket?.emit(event, data);
  }
}

export default new WebSocketService();

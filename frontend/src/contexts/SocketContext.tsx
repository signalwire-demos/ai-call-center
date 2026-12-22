import { createContext, useContext, useEffect, useRef, useState, ReactNode } from 'react';
import { io, Socket } from 'socket.io-client';
import { useAuthStore } from '../stores/authStore';
import { freshAccessToken, refreshedAccessToken, socketService } from '../services/api';
import websocket from '../services/websocket';
import { logger } from '../lib/logger';

interface SocketContextType {
  socket: Socket | null;
  connectionStatus: 'connected' | 'disconnected' | 'reconnecting';
}

const SocketContext = createContext<SocketContextType>({
  socket: null,
  connectionStatus: 'disconnected',
});

export const useSocketContext = () => useContext(SocketContext);

interface SocketProviderProps {
  children: ReactNode;
}

export function SocketProvider({ children }: SocketProviderProps) {
  const socketRef = useRef<Socket | null>(null);
  // Whose rooms socketRef's connection joined (the server joins them at auth).
  const socketUserRef = useRef<string | null>(null);
  // One re-authentication per refused token (the 'error' handler below).
  const authRetriedRef = useRef(false);
  const [socket, setSocket] = useState<Socket | null>(null);
  const { isAuthenticated } = useAuthStore();
  const userId = useAuthStore((s) => s.user?.id ?? null);
  const [connectionStatus, setConnectionStatus] = useState<'connected' | 'disconnected' | 'reconnecting'>('disconnected');

  useEffect(() => {
    if (!isAuthenticated) {
      if (socketRef.current) {
        logger.debug('[Socket] User logged out, disconnecting');
        socketRef.current.disconnect();
        socketRef.current = null;
        setSocket(null);
      }
      setConnectionStatus('disconnected');
      return;
    }

    const token = localStorage.getItem('access_token');
    if (!token) return;

    // Another account signed in over this session (the login page is
    // reachable while signed in): the open connection sits in the previous
    // user's rooms, so start a fresh one rather than re-authenticate it.
    if (socketRef.current && socketUserRef.current !== userId) {
      logger.debug('[Socket] Signed-in user changed, reconnecting');
      socketRef.current.disconnect();
      socketRef.current = null;
      setSocket(null);
    }

    if (!socketRef.current) {
      logger.debug('[Socket] Creating connection');
      const newSocket = io('/', {
        path: '/socket.io/',
        transports: ['websocket', 'polling'],
        // auth as a callback so every (re)connection handshakes with the
        // current token. A captured token object goes stale after a JWT
        // refresh, and every server emit is room-scoped, so a reconnect that
        // fails auth would silently receive nothing. The token is refreshed
        // here too: the page otherwise refreshes it only when an HTTP call is
        // refused, so a reconnect in the minute after an expiry would use a
        // dead token, join no rooms, and the server would take the agent
        // Offline while the page still showed Available.
        auth: (cb) => { void freshAccessToken().then((current) => cb({ token: current })); },
        reconnection: true,
        reconnectionAttempts: Infinity,
        reconnectionDelay: 1000,
        reconnectionDelayMax: 5000,
        timeout: 20000,
      });

      socketRef.current = newSocket;
      socketUserRef.current = userId;
      setSocket(newSocket);

      newSocket.on('connect', () => {
        // Fires on every (re)connection: re-authenticate with the current
        // token so the server re-joins our user + workspace rooms.
        logger.debug('[Socket] Connected:', newSocket.id);
        setConnectionStatus('connected');
        void freshAccessToken().then((current) => {
          newSocket.emit('authenticate', { token: current || token });
        });
      });

      newSocket.on('authenticated', (data) => {
        logger.debug('[Socket] Authenticated:', data);
        authRetriedRef.current = false;
      });

      newSocket.on('disconnect', (reason) => {
        logger.debug('[Socket] Disconnected:', reason);
        setConnectionStatus('disconnected');

        if (reason === 'io server disconnect') {
          newSocket.connect();
        }
      });

      // Reconnect lifecycle events fire on the manager (socket.io v4), not
      // the socket: socket-level listeners for them never fire.
      newSocket.io.on('reconnect_attempt', (attemptNumber) => {
        logger.debug('[Socket] Reconnecting, attempt', attemptNumber);
        setConnectionStatus('reconnecting');
      });

      newSocket.io.on('reconnect', (attemptNumber) => {
        // Room re-join happens in the 'connect' handler above; this is
        // status-only.
        logger.debug('[Socket] Reconnected after', attemptNumber, 'attempts');
        setConnectionStatus('connected');
      });

      newSocket.io.on('reconnect_error', (error) => {
        logger.error('[Socket] Reconnection error:', error);
      });

      newSocket.io.on('reconnect_failed', () => {
        logger.error('[Socket] Reconnection failed after all attempts');
        setConnectionStatus('disconnected');
      });

      newSocket.on('error', (error) => {
        logger.error('[Socket] Error:', error);
        // The server turned the token down: refresh it (whatever its exp
        // looks like from here) and try once more.
        if (error?.code === 'auth_failed' && !authRetriedRef.current) {
          authRetriedRef.current = true;
          void refreshedAccessToken().then((current) => {
            newSocket.emit('authenticate', { token: current });
          });
        }
      });
    } else if (!socketRef.current.connected) {
      logger.debug('[Socket] Reconnecting existing socket');
      socketRef.current.connect();
    }

    return () => {
      // Socket persists across re-renders, cleaned up on logout
    };
  }, [isAuthenticated, userId]);

  // The tab's one connection, shared with the non-context listener layers.
  useEffect(() => {
    socketService.setSocket(socket);
    websocket.setSocket(socket);
  }, [socket]);

  return (
    <SocketContext.Provider value={{ socket, connectionStatus }}>
      {children}
    </SocketContext.Provider>
  );
}

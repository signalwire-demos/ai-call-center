import { create } from 'zustand';
import { DemoWorkspace, User } from '../types';
import { authApi, runtimeApi, RuntimeConfig } from '../services/api';
import { hostedSession } from '@private';
import { sendOfflineOnSignOut } from '../lib/signOutStatus';
import { isAuthRefusal } from '../lib/authErrors';

// localStorage key marking "this browser holds a hosted-demo session".
// Set by startDemoSession, consumed by checkAuth (restore path) and
// logout (eager lease release). Kept out of the zustand state on purpose:
// it must survive reloads.
const DEMO_SESSION_FLAG = 'demo_session';

// The session check running now, if any: a second call (StrictMode runs the
// mount effect twice) waits on it instead of starting another retry loop.
let authCheckInFlight: Promise<void> | null = null;

interface AuthState {
  user: User | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  isCheckingAuth: boolean;
  // The session check can't reach the server and is retrying.
  serverUnreachable: boolean;
  error: string | null;
  // Runtime config from the backend: tells the UI whether this is the
  // hosted demo (in which case we render a landing card instead of the
  // login form). null until fetchRuntimeConfig() resolves on app boot.
  runtimeConfig: RuntimeConfig | null;
  // Hosted demo only: the visitor's workspace (name/status/expires_at).
  // Set by /demo/start, refreshed by the 60s heartbeat so the banner's
  // lifetime display stays current. null for real logins.
  workspace: DemoWorkspace | null;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string) => Promise<void>;
  logout: () => void;
  checkAuth: () => Promise<void>;
  fetchRuntimeConfig: () => Promise<void>;
  startDemoSession: () => Promise<void>;
  setWorkspace: (workspace: DemoWorkspace | null) => void;
}

export const useAuthStore = create<AuthState>((set) => ({
  user: null,
  isAuthenticated: false,
  isLoading: false,
  isCheckingAuth: true, // Start as true since we'll check on mount
  serverUnreachable: false,
  error: null,
  runtimeConfig: null,
  workspace: null,

  login: async (email, password) => {
    set({ isLoading: true, error: null });
    try {
      const response = await authApi.login(email, password);
      const { access_token, refresh_token, user } = response.data;

      // A real password login supersedes any demo session this browser
      // held (e.g. a platform operator who tried the demo first). Without
      // this, checkAuth's demo-flag path silently swaps the operator back
      // to the visitor workspace on the next reload.
      localStorage.removeItem(DEMO_SESSION_FLAG);

      localStorage.setItem('access_token', access_token);
      localStorage.setItem('refresh_token', refresh_token);

      set({ user, workspace: null, isAuthenticated: true, isLoading: false });
    } catch (error: any) {
      set({
        error: error.response?.data?.error || 'Login failed',
        isLoading: false
      });
      throw error;
    }
  },

  register: async (email, password) => {
    set({ isLoading: true, error: null });
    try {
      const response = await authApi.register(email, password);
      const { access_token, refresh_token, user } = response.data;

      localStorage.setItem('access_token', access_token);
      localStorage.setItem('refresh_token', refresh_token);

      set({ user, isAuthenticated: true, isLoading: false });
    } catch (error: any) {
      set({
        error: error.response?.data?.error || 'Registration failed',
        isLoading: false
      });
      throw error;
    }
  },

  logout: () => {
    // Demo sessions release their persona lease eagerly so it returns
    // to the pool for the next visitor instead of waiting out the TTL.
    if (localStorage.getItem(DEMO_SESSION_FLAG) === '1') {
      hostedSession.end().catch(() => {});
      localStorage.removeItem(DEMO_SESSION_FLAG);
    }
    // Offline now, not after the disconnect grace. The tokens go with it
    // because they're cleared right after.
    void sendOfflineOnSignOut(localStorage.getItem('access_token'), localStorage.getItem('refresh_token'));
    sessionStorage.removeItem('agent_status');
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
    // Clear demo verification state so it can't leak into the next session.
    void import('@private').then((m) => m.useVerifyStore.getState().reset());
    set({ user: null, workspace: null, isAuthenticated: false });
  },

  checkAuth: async () => {
    set({ isCheckingAuth: true });

    // Demo sessions don't restore via /auth/me: persona JWTs are bound
    // to the lease epoch and may be stale after a reload. Instead we
    // re-call /demo/start: the HttpOnly session cookie survives the
    // reload, so the backend refreshes the existing lease and returns
    // the same persona with fresh tokens (or leases a new one if the
    // old lease lapsed), so F5 keeps a demo visitor's session.
    if (localStorage.getItem(DEMO_SESSION_FLAG) === '1') {
      try {
        const response = await hostedSession.start();
        const { access_token, refresh_token, user, workspace } = response.data;
        localStorage.setItem('access_token', access_token);
        localStorage.setItem('refresh_token', refresh_token);
        set({ user, workspace: workspace ?? null, isAuthenticated: true, isCheckingAuth: false });
        return;
      } catch (error: any) {
        // Only drop the flag on definitive signals: demo turned off
        // (404) or pool full (503: our lease is gone anyway). A 429
        // (rate-limit) or network blip is transient: keep the flag so
        // the next reload retries /demo/start, and keep logout's eager
        // lease release working. Either way fall through to the token
        // path, which lands unauthenticated if the persona token is
        // stale.
        const status = error?.response?.status;
        if (status === 404 || status === 503) {
          localStorage.removeItem(DEMO_SESSION_FLAG);
        }
      }
    }

    if (!localStorage.getItem('access_token')) {
      set({ isCheckingAuth: false, isAuthenticated: false });
      return;
    }

    // Only the server refusing the session (after services/api's refresh
    // and retry) signs out. A reload while the backend restarts gets no
    // answer or a 502 from the proxy: keep the tokens and ask again until it
    // answers, or a deploy would sign out everyone who reloads during it.
    if (!authCheckInFlight) {
      authCheckInFlight = (async () => {
        for (let attempt = 0; ; attempt++) {
          try {
            const response = await authApi.me();
            const { user } = response.data;
            set({ user, isAuthenticated: true, isCheckingAuth: false, serverUnreachable: false });
            return;
          } catch (error) {
            if (isAuthRefusal(error) || !localStorage.getItem('access_token')) {
              localStorage.removeItem('access_token');
              localStorage.removeItem('refresh_token');
              set({ user: null, workspace: null, isAuthenticated: false, isCheckingAuth: false, serverUnreachable: false });
              return;
            }
            set({ serverUnreachable: true });
            await new Promise((resolve) => setTimeout(resolve, Math.min(1000 * 2 ** attempt, 10_000)));
          }
        }
      })().finally(() => {
        authCheckInFlight = null;
      });
    }
    return authCheckInFlight;
  },

  fetchRuntimeConfig: async () => {
    // Public endpoint: no auth needed, no error state to expose.
    // Failures (backend down at boot) leave runtimeConfig=null and the
    // app falls through to its production-shape default.
    try {
      const response = await runtimeApi.get();
      set({ runtimeConfig: response.data });
    } catch {
      // Treat as "not in demo mode": safest default.
      set({ runtimeConfig: { demo_mode: false, demo_phone_numbers: [] } });
    }
  },

  startDemoSession: async () => {
    // Hits the demo-only no-auth endpoint and reuses the same login
    // wiring that authApi.login does. Any failure (404 in production,
    // 503 if pool not seeded yet) bubbles up as a thrown error.
    set({ isLoading: true, error: null });
    try {
      const response = await hostedSession.start();
      const { access_token, refresh_token, user, workspace } = response.data;
      localStorage.setItem('access_token', access_token);
      localStorage.setItem('refresh_token', refresh_token);
      // Marks this browser as holding a demo session so checkAuth
      // restores it via /demo/start (lease-aware) instead of /auth/me.
      localStorage.setItem(DEMO_SESSION_FLAG, '1');
      set({ user, workspace: workspace ?? null, isAuthenticated: true, isLoading: false });
    } catch (error: any) {
      set({
        error: error.response?.data?.error || 'Could not start demo session',
        isLoading: false,
      });
      throw error;
    }
  },

  setWorkspace: (workspace) => set({ workspace }),
}));
import { useEffect } from 'react';
import { BrowserRouter as Router, Routes, Route, Navigate } from 'react-router-dom';
import { Toaster } from 'react-hot-toast';
import { useAuthStore } from './stores/authStore';
import { applyBranding } from './lib/branding';
import { ADMIN_SURFACE_ROLES, FULL_ADMIN_ROLES, SUPERVISORY_ROLES } from './lib/roles';
import { SocketProvider } from './contexts/SocketContext';
import { CallFabricProvider } from './contexts/CallFabricContext';
import { UnifiedAgentDesktop } from './pages/UnifiedAgentDesktop';
import Admin from './pages/Admin';
import Login from './pages/Login';
import Register from './pages/Register';
import CallDetails from './components/CallDetails';
import ProtectedRoute from './components/ProtectedRoute';

function App() {
  const { checkAuth, fetchRuntimeConfig } = useAuthStore();
  const runtimeConfig = useAuthStore((s) => s.runtimeConfig);

  // Apply white-label branding whenever runtime config (re)loads, including
  // after an admin saves the Branding tab, which refetches it.
  useEffect(() => {
    applyBranding(runtimeConfig?.branding ?? null);
  }, [runtimeConfig]);

  // Viewport-relative scale. The UI is designed at a 1440 x 800 reference
  // viewport; on larger monitors we zoom the whole document to fill the
  // viewport at the same proportions (thicker top bar, larger type, rail uses
  // real width) instead of spraying tiny elements edge-to-edge. Clamped so it
  // never shrinks below the native design and never blows up past 1.6x on
  // ultra-wides.
  //
  // Both dimensions decide it. Width alone would zoom a 1920 x 1080 monitor
  // by a third while its browser window is only about 950 tall, leaving a
  // layout 710 high: shorter than the design, so a centred page (the demo's
  // landing card) would lose its top and bottom off the screen.
  useEffect(() => {
    const DESIGN_WIDTH = 1440;
    const DESIGN_HEIGHT = 800;
    const root = document.getElementById('root');
    const applyScale = () => {
      const fit = Math.min(window.innerWidth / DESIGN_WIDTH, window.innerHeight / DESIGN_HEIGHT);
      const z = Math.max(1, Math.min(fit, 1.6));
      // `zoom` reflows (unlike transform: scale) and is supported in the
      // Chromium engines this app targets.
      (document.documentElement.style as any).zoom = String(z);
      // Chromium quirk: under `zoom`, `100vh` (Tailwind h-screen) resolves to
      // the physical viewport height and then gets scaled by the zoom, so it
      // comes out z times too tall, pushing centered content below the fold.
      // Pin #root to the true layout height (physical / z) so the h-full
      // shells fill exactly one screen. Shells must use h-full, not h-screen.
      if (root) root.style.height = `${window.innerHeight / z}px`;
      // The same quirk makes every `vh` come out z times too tall, so a dialog
      // capped at 90vh would run off the bottom of the window with no way to
      // scroll to the rest of it. Anything sized from the window's height uses this
      // instead: 1% of the height the layout really has.
      document.documentElement.style.setProperty('--app-vh', `${window.innerHeight / z / 100}px`);
    };
    applyScale();
    window.addEventListener('resize', applyScale);
    return () => window.removeEventListener('resize', applyScale);
  }, []);

  useEffect(() => {
    // Fetch runtime config first so the Login route knows whether to
    // show the production form or the hosted-demo landing card. Both
    // calls run in parallel; neither blocks the other.
    fetchRuntimeConfig();
    checkAuth();
  }, [checkAuth, fetchRuntimeConfig]);

  return (
    <SocketProvider>
      <CallFabricProvider>
      <Router future={{
        v7_startTransition: true,
        v7_relativeSplatPath: true,
      }}>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route path="/register" element={<Register />} />

          {/* Unified agent desktop (primary interface) */}

          {/* Contacts View (Default) */}
          <Route
            path="/"
            element={
              <ProtectedRoute>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />
          <Route
            path="/contacts"
            element={
              <ProtectedRoute>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />
          <Route
            path="/contacts/:contactId"
            element={
              <ProtectedRoute>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />

          {/* Active Calls View */}
          <Route
            path="/calls"
            element={
              <ProtectedRoute>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />
          <Route
            path="/calls/:callId"
            element={
              <ProtectedRoute>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />

          {/* Queue View */}
          <Route
            path="/queue"
            element={
              <ProtectedRoute>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />

          {/* Callbacks View */}
          <Route
            path="/callbacks"
            element={
              <ProtectedRoute>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />

          {/* Supervisor View (integrated): supervisory roles only. Backend
              RBAC gates the supervisor APIs too, but the screen itself
              shouldn't show its buttons to agents. */}
          <Route
            path="/supervisor"
            element={
              <ProtectedRoute requireRole={[...SUPERVISORY_ROLES]}>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />

          {/* Settings View: the admin surface. Hosted 'visitor's belong here:
              queues, knowledge base and branding are their demo to configure.
              The admin-management parts of the panel gate on isFullAdmin
              separately, so a visitor sees no control they can't use. */}
          <Route
            path="/settings"
            element={
              <ProtectedRoute requireRole={[...ADMIN_SURFACE_ROLES]}>
                <UnifiedAgentDesktop />
              </ProtectedRoute>
            }
          />

          {/* Admin Settings (standalone fallback): full admins only. Unlike
              /settings this older screen has no visitor-safe subset. */}
          <Route
            path="/admin"
            element={
              <ProtectedRoute requireRole={[...FULL_ADMIN_ROLES]}>
                <Admin />
              </ProtectedRoute>
            }
          />

          {/* Call Details */}
          <Route
            path="/call/:callSid"
            element={
              <ProtectedRoute>
                <CallDetails />
              </ProtectedRoute>
            }
          />

          {/* /dashboard redirects to the unified interface */}
          <Route path="/dashboard" element={<Navigate to="/" replace />} />
          <Route path="/dashboard/:callId" element={<Navigate to="/calls" replace />} />

          {/* Catch-all redirect */}
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Router>
      </CallFabricProvider>
      {/* Bottom centre: the header's right side holds the status menu, the
          softphone and the account menu, and a toast there would sit on them. */}
      <Toaster
        position="bottom-center"
        toastOptions={{
          duration: 4000,
          style: {
            background: '#363636',
            color: '#fff',
          },
          success: {
            style: {
              background: '#22c55e',
            },
          },
          error: {
            style: {
              background: '#ef4444',
            },
          },
        }}
      />
    </SocketProvider>
  );
}

export default App;

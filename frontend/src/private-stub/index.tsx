/**
 * Public no-op stand-ins for the hosted-mode UI.
 *
 * The public build has no hosted, multi-visitor demo. Components that would
 * render demo affordances (landing card, banner, tips, phone verification,
 * operator workspace roster) resolve `@private` to this module and render
 * nothing; the hooks are no-ops; the verify store reports "not hosted".
 * The operator's deployment mounts a private `src/private` directory that
 * exports the same names (vite.config.ts picks it when present).
 */
import { create } from 'zustand';
import type { AuthResponse } from '../types';

export const hostedFeaturesPresent = false;

export function DemoLanding(): null {
  return null;
}

export function DemoBanner(_props: { onLeave?: () => void }): null {
  return null;
}

export function DemoTip(_props: Record<string, unknown>): null {
  return null;
}

/** A hosted deployment's link from a feature to the example that builds it. */
export function HowItWorks(_props: { feature: string; name?: string; className?: string }): null {
  return null;
}

/** Whether the signed-in user is the only person their workspace can have
 * (a hosted demo visitor). Never, in this repository. */
export function useSingleSeat(): boolean {
  return false;
}

export function useDemoTip(_id: string) {
  return { shouldShow: false, dismiss: () => {} };
}

export function SimulatedCaller(): null {
  return null;
}

/** A hosted deployment's first-visit guide, in place of the empty desk. */
export function GettingStarted(_props: {
  agentStatus: string;
  onStatusChange: (status: string) => void;
  phoneReady: boolean;
  activeCallCount: number;
  /** Callers waiting in a queue for a person. */
  queuedCallCount: number;
  onOpenView: (view: 'contacts' | 'calls' | 'queue' | 'supervisor' | 'settings') => void;
}): null {
  return null;
}

export function useGettingStarted(_activeCallCount = 0): { show: boolean } {
  return { show: false };
}

/** Whether a hosted visitor can send themselves a test call right now. */
export function useTestCallsAvailable(): boolean {
  return false;
}

export function WorkspacesTab(): null {
  return null;
}

export function useDemoLeaseHeartbeat(): void {}

export function useDemoVerification(): void {}

interface VerifyState {
  verified: boolean;
  code: string | null;
  maskedNumber: string | null;
  selfContactId: number | null;
  hydrated: boolean;
  requesting: boolean;
  hydrate: () => Promise<void>;
  requestCode: () => Promise<string | null>;
  markVerified: (maskedNumber: string | null) => void;
  reset: () => void;
}

/** Inert: nothing in the public build is gated on verification. */
export const useVerifyStore = create<VerifyState>(() => ({
  verified: false,
  code: null,
  maskedNumber: null,
  selfContactId: null,
  hydrated: true,
  requesting: false,
  hydrate: async () => {},
  requestCode: async () => null,
  markVerified: () => {},
  reset: () => {},
}));

export const hostedSession = {
  available: false,
  // Same shape the extension returns (an axios-style { data }), so the auth
  // store type-checks against either module; the public build never gets here.
  start: async (): Promise<{ data: AuthResponse }> => {
    throw new Error('hosted mode is not available in this build');
  },
  end: async (): Promise<void> => {},
};

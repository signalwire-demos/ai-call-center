import { useAuthStore } from '../../stores/authStore';
import { usePermissions } from '../../hooks/usePermissions';

/** Which parts of Agent Assist this user gets. The rail shows when either
 *  the coach or the knowledge base search is available. */
export function useAssistAvailability() {
  const { can } = usePermissions();
  const coachPermitted = can('can_use_coach');
  // COACH_ENABLED and not demo mode; the backend gates the coach endpoints
  // the same way.
  const coachEnabled = useAuthStore((s) => !!s.runtimeConfig?.coach_enabled);
  const factbookMode = useAuthStore((s) => s.user?.kb_factbook_mode) || 'manual';
  return {
    coachPermitted,
    coachEnabled,
    coachAllowed: coachPermitted && coachEnabled,
    factbookMode,
    factbookEnabled: factbookMode !== 'off',
  };
}

/** AI agents in plain words. The agents register under their class names;
 *  the call legs and segments may carry either form. */
export function friendlyAgentName(name: string | null | undefined): string {
  switch (name) {
    case 'CallCenterTriageAgent':
      return 'Receptionist (Sam)';
    case 'SalesAISpecialist':
      return 'Sales specialist (Alex)';
    case 'SupportAISpecialist':
      return 'Support specialist (Jordan)';
    case 'GenericAISpecialist':
      return 'Generic specialist (Riley)';
    case 'OutboundSalesAgent':
      return 'Outbound sales';
    case 'OutboundSupportAgent':
      return 'Outbound support';
    default:
      return name || 'unknown';
  }
}

/** The same without the persona's first name, for compact places like the
 *  call history route (Receptionist, then Support, then Dana). */
export function shortAgentName(name: string | null | undefined): string {
  return friendlyAgentName(name).replace(/\s*\([^)]*\)$/, '');
}

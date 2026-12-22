import type { DeploymentInventory } from '../components/unified/DeploymentUrlCard';

/**
 * The Public URL card from an inventory that failed on the SignalWire side
 * (GET /api/admin/deployment/inventory answers 502 'inventory_failed', with the
 * URL status in the body). The URL in force and ngrok's tunnels don't need
 * SignalWire, and they are what someone with wrong credentials needs to see,
 * so the card stays. Null when the body has no URL status.
 */
export function inventoryWithoutSignalWire(body: unknown): DeploymentInventory | null {
  if (!body || typeof body !== 'object' || !('url' in body)) return null;
  const status = body as Partial<DeploymentInventory>;
  return {
    url: status.url ?? null,
    source: status.source ?? null,
    configured_url: status.configured_url ?? null,
    stale_configured_url: status.stale_configured_url ?? null,
    env_url: status.env_url ?? null,
    detected_ngrok_url: status.detected_ngrok_url ?? null,
    detected_ngrok_urls: status.detected_ngrok_urls ?? [],
    pending_rehost_from: status.pending_rehost_from ?? [],
    current_host: status.current_host ?? null,
    managed_numbers: [],
    other_hosts: [],
    prune_candidates: [],
  };
}

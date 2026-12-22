import { useCallback, useEffect, useState } from 'react';
import { AlertCircle, Check, Globe, Loader2, RefreshCw, Trash2 } from 'lucide-react';
import toast from 'react-hot-toast';
import { adminApi } from '../../services/api';
import { inventoryWithoutSignalWire } from '../../lib/deploymentInventory';

/**
 * Settings > Phone numbers > "Deployment" card (platform admins).
 *
 * Where SignalWire reaches this stack, and the three things an operator does
 * after a tunnel rotation, each one click:
 *   1. set the new public URL (typed, or the one ngrok's local API reports);
 *      the backend re-points everything it manages and re-hosts what still
 *      pointed at the previous host;
 *   2. re-host from any other stale host still seen in the project (other
 *      apps that shared the old tunnel), dry run first, then apply;
 *   3. prune webhook resources this app created under old URLs that nothing
 *      references any more: the dry run is the list you see, apply deletes it.
 */

export interface DeploymentInventory {
  url: string | null;
  source: 'config' | 'env' | null;
  configured_url: string | null;
  stale_configured_url: string | null;
  env_url: string | null;
  detected_ngrok_url: string | null;
  /** Every https tunnel any local ngrok agent reports (an operator who started a
   *  new tunnel usually still has the old one running). */
  detected_ngrok_urls: string[];
  pending_rehost_from: string[];
  current_host: string | null;
  managed_numbers: { sid: string; number: string; path: string; host: string | null; current: boolean }[];
  other_hosts: { host: string; numbers: number; resources: number }[];
  prune_candidates: { id: string; type: string; name: string; path: string; host: string }[];
}

interface Props {
  /** Called after anything that changes SignalWire state, so the numbers table reloads. */
  onChanged?: () => void | Promise<void>;
}

export function hostOf(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.port ? `${u.hostname}:${u.port}` : u.hostname;
  } catch {
    return null;
  }
}

/** The detected ngrok tunnels that differ from what is in force (candidates to adopt). */
export function ngrokCandidates(inv: Pick<DeploymentInventory, 'url' | 'detected_ngrok_urls' | 'detected_ngrok_url'>): string[] {
  const all = inv.detected_ngrok_urls?.length ? inv.detected_ngrok_urls : (inv.detected_ngrok_url ? [inv.detected_ngrok_url] : []);
  return all.filter((u) => hostOf(u) !== hostOf(inv.url));
}

/** Hosts are sorted by how much still references them; old tunnels with a
 *  handful of debris resources each can run to dozens, so the list is
 *  collapsed past this many. */
const OTHER_HOSTS_PREVIEW = 5;

export function DeploymentUrlCard({ onChanged }: Props) {
  const [inv, setInv] = useState<DeploymentInventory | null>(null);
  const [showAllHosts, setShowAllHosts] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [draft, setDraft] = useState('');
  const [rehostPlan, setRehostPlan] = useState<{ host: string; count: number } | null>(null);
  const [confirmPrune, setConfirmPrune] = useState(false);
  // SignalWire refused the inventory (most often wrong credentials): the URL
  // part still shows, with this.
  const [signalwireError, setSignalwireError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const resp = await adminApi.getDeploymentInventory();
      setInv(resp.data);
      setSignalwireError(null);
    } catch (err: any) {
      const withoutSignalWire = inventoryWithoutSignalWire(err.response?.data);
      if (withoutSignalWire) {
        setInv(withoutSignalWire);
        setSignalwireError(err.response?.data?.error || 'SignalWire refused the request');
      } else {
        toast.error(err.response?.data?.error || 'Failed to load deployment status');
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const afterChange = async () => {
    await load();
    await onChanged?.();
  };

  /**
   * A 502 from a mutation means "saved, but re-pointing or re-hosting did not
   * finish" (the backend persists first, then talks to SignalWire). That is
   * new state, not a rejected request: reload so the card shows the URL now
   * in force and the hosts still owed, and say so.
   */
  const partialFailure = async (err: any, what: string) => {
    if (err.response?.status === 502 && err.response?.data && typeof err.response.data === 'object' && 'ok' in err.response.data) {
      toast.error(`${what} saved, but SignalWire did not accept every change. The card shows what is still pending; try again.`);
      await afterChange();
      return true;
    }
    return false;
  };

  const setUrl = async (url: string) => {
    setBusy('set');
    try {
      const resp = await adminApi.setDeploymentUrl(url);
      const runs = resp.data.rehost?.runs?.length ?? 0;
      toast.success(runs ? `Public URL set; re-pointed and re-hosted from ${runs} previous host${runs === 1 ? '' : 's'}` : 'Public URL set and resources re-pointed');
      setDraft('');
      await afterChange();
    } catch (err: any) {
      if (!(await partialFailure(err, 'Public URL'))) {
        toast.error(err.response?.data?.error || 'Failed to set the public URL');
      }
    } finally {
      setBusy(null);
    }
  };

  const repoint = async () => {
    setBusy('sync');
    try {
      await adminApi.syncFabricWebhooks();
      toast.success('Managed numbers and resources re-pointed');
      await afterChange();
    } catch (err: any) {
      toast.error(err.response?.data?.error || 'Re-point failed');
    } finally {
      setBusy(null);
    }
  };

  const rehost = async (fromHost: string, apply: boolean) => {
    if (!inv?.current_host) return;
    setBusy(`rehost:${fromHost}`);
    try {
      const resp = await adminApi.rehostFabric(fromHost, inv.current_host, !apply);
      if (!apply) {
        setRehostPlan({ host: fromHost, count: resp.data.change_count });
      } else {
        toast.success(`Re-hosted ${resp.data.applied.length} resource${resp.data.applied.length === 1 ? '' : 's'} from ${fromHost}`);
        setRehostPlan(null);
        await afterChange();
      }
    } catch (err: any) {
      if (!(await partialFailure(err, 'Re-host'))) {
        toast.error(err.response?.data?.error || 'Re-host failed');
      }
      setRehostPlan(null);
    } finally {
      setBusy(null);
    }
  };

  const prune = async () => {
    setBusy('prune');
    try {
      const resp = await adminApi.pruneFabric(false);
      toast.success(`Deleted ${resp.data.deleted.length} stale resource${resp.data.deleted.length === 1 ? '' : 's'}`);
      setConfirmPrune(false);
      await afterChange();
    } catch (err: any) {
      if (!(await partialFailure(err, 'Prune'))) {
        toast.error(err.response?.data?.error || 'Prune failed');
      }
      setConfirmPrune(false);
    } finally {
      setBusy(null);
    }
  };

  if (loading) {
    return (
      <div className="panel rounded-md p-4 mb-5 flex items-center gap-2 text-[12.5px] text-ink-muted">
        <Loader2 className="w-3.5 h-3.5 animate-spin" /> Checking where SignalWire reaches this stack…
      </div>
    );
  }
  if (!inv) return null;

  const stale = inv.managed_numbers.filter((m) => !m.current).length;
  const ngrokOptions = ngrokCandidates(inv);

  return (
    <div className="panel rounded-md p-4 mb-5">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2 min-w-0">
          <Globe className="w-3.5 h-3.5 text-ink-dim flex-shrink-0" />
          <span className="kicker">Public URL</span>
          {inv.url ? (
            <code className="mono text-[12px] text-sw-turquoise truncate">{inv.url}</code>
          ) : (
            <span className="text-[12px] text-urgent-soft">not set</span>
          )}
          {inv.source && (
            <span className="chip chip-muted" title={inv.source === 'config' ? 'Set at runtime; wins over .env until .env changes' : 'From PUBLIC_URL in .env'}>
              {inv.source === 'config' ? 'runtime' : 'env'}
            </span>
          )}
        </div>
        <button
          onClick={repoint}
          disabled={!!busy || !inv.url}
          className="btn-secondary !py-1.5 !px-2.5 !text-[12px] flex-shrink-0"
          title="Point every number and resource this app manages at the public URL"
        >
          {busy === 'sync' ? <Loader2 className="w-3 h-3 animate-spin" /> : <RefreshCw className="w-3 h-3" />}
          <span>Re-point everything</span>
        </button>
      </div>

      {signalwireError && (
        <p className="text-[11.5px] text-urgent-soft mt-2">
          {signalwireError}. Check SIGNALWIRE_SPACE, SIGNALWIRE_PROJECT_ID and SIGNALWIRE_API_TOKEN in .env.
        </p>
      )}

      <p className="text-[11.5px] text-ink-dim mt-2">
        The origin SignalWire calls back into. {signalwireError
          // No inventory: the numbers weren't read, so whether they point
          // here is unknown (an empty list would read as "all on it").
          ? "Which numbers point at it can't be checked until SignalWire answers."
          : stale > 0
            ? `${stale} managed number${stale === 1 ? '' : 's'} still point${stale === 1 ? 's' : ''} at an old host. Re-point fixes that.`
            : 'Every managed number is on it.'}
        {inv.stale_configured_url && (
          <> A runtime value ({inv.stale_configured_url}) was superseded because <span className="mono">.env</span> changed afterwards.</>
        )}
      </p>

      {ngrokOptions.map((u) => (
        <div key={u} className="mt-3 flex items-center justify-between gap-3 bg-canvas-raised rounded p-2.5">
          <div className="text-[12.5px] text-ink min-w-0 flex items-center gap-2">
            <AlertCircle className="w-3.5 h-3.5 text-urgent-soft flex-shrink-0" />
            <span>{ngrokOptions.length > 1 ? 'An ngrok agent' : 'ngrok'} is serving <code className="mono text-[12px] truncate">{u}</code></span>
          </div>
          <button
            onClick={() => setUrl(u)}
            disabled={!!busy}
            className="btn-primary !py-1.5 !px-2.5 !text-[12px] flex-shrink-0"
          >
            {busy === 'set' ? <Loader2 className="w-3 h-3 animate-spin" /> : <Check className="w-3 h-3" />}
            <span>Use this URL</span>
          </button>
        </div>
      ))}
      {ngrokOptions.length > 1 && (
        <p className="text-[11.5px] text-ink-dim mt-1">
          Several ngrok agents are running; the one you just started is usually the last in the list. Stop the old agent to keep only one.
        </p>
      )}

      <form
        className="mt-3 flex items-center gap-2"
        onSubmit={(e) => { e.preventDefault(); if (draft.trim()) setUrl(draft.trim()); }}
      >
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="https://new-host.ngrok-free.app"
          className="input flex-1 !py-1.5 !text-[12.5px] mono"
          aria-label="New public URL"
        />
        <button type="submit" disabled={!!busy || !draft.trim()} className="btn-secondary !py-1.5 !px-2.5 !text-[12px]">
          Set URL
        </button>
      </form>

      {inv.pending_rehost_from.length > 0 && (
        <p className="text-[11.5px] text-urgent-soft mt-2">
          A previous re-host did not finish for {inv.pending_rehost_from.join(', ')}. Setting the URL again (even the same one) retries it.
        </p>
      )}

      {inv.other_hosts.length > 0 && inv.current_host && (
        <div className="mt-4">
          <div className="flex items-center justify-between mb-1.5">
            <div className="kicker">Other hosts still referenced</div>
            {inv.other_hosts.length > OTHER_HOSTS_PREVIEW && (
              <button onClick={() => setShowAllHosts((v) => !v)} className="text-[11.5px] text-ink-muted hover:text-ink">
                {showAllHosts ? 'Show fewer' : `Show all ${inv.other_hosts.length}`}
              </button>
            )}
          </div>
          <ul className="space-y-1">
            {(showAllHosts ? inv.other_hosts : inv.other_hosts.slice(0, OTHER_HOSTS_PREVIEW)).map((h) => {
              const planned = rehostPlan?.host === h.host;
              const k = `rehost:${h.host}`;
              return (
                <li key={h.host} className="flex items-center justify-between gap-3 text-[12.5px]">
                  <span className="min-w-0 truncate">
                    <code className="mono text-[12px]">{h.host}</code>
                    <span className="text-ink-dim"> · {h.numbers} number{h.numbers === 1 ? '' : 's'}, {h.resources} resource{h.resources === 1 ? '' : 's'}</span>
                  </span>
                  {planned ? (
                    <span className="flex items-center gap-2 flex-shrink-0">
                      <span className="text-ink-muted">{rehostPlan!.count} change{rehostPlan!.count === 1 ? '' : 's'}</span>
                      <button onClick={() => rehost(h.host, true)} disabled={!!busy || rehostPlan!.count === 0} className="btn-primary !py-1 !px-2 !text-[12px]">
                        {busy === k ? <Loader2 className="w-3 h-3 animate-spin" /> : null}<span>Apply</span>
                      </button>
                      <button onClick={() => setRehostPlan(null)} disabled={!!busy} className="btn-secondary !py-1 !px-2 !text-[12px]">Cancel</button>
                    </span>
                  ) : (
                    <button onClick={() => rehost(h.host, false)} disabled={!!busy} className="btn-secondary !py-1 !px-2 !text-[12px] flex-shrink-0" title={`Preview moving everything on ${h.host} to ${inv.current_host}`}>
                      {busy === k ? <Loader2 className="w-3 h-3 animate-spin" /> : null}<span>Re-host → current</span>
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {inv.prune_candidates.length > 0 && (
        <div className="mt-4 flex items-center justify-between gap-3">
          <p className="text-[12.5px] text-ink-muted min-w-0">
            {inv.prune_candidates.length} webhook resource{inv.prune_candidates.length === 1 ? '' : 's'} created under old URLs that no number or address uses any more.
          </p>
          {confirmPrune ? (
            <span className="flex items-center gap-2 flex-shrink-0">
              <button onClick={prune} disabled={!!busy} className="btn-danger !py-1 !px-2 !text-[12px]">
                {busy === 'prune' ? <Loader2 className="w-3 h-3 animate-spin" /> : <Trash2 className="w-3 h-3" />}
                <span>Delete {inv.prune_candidates.length}</span>
              </button>
              <button onClick={() => setConfirmPrune(false)} disabled={!!busy} className="btn-secondary !py-1 !px-2 !text-[12px]">Cancel</button>
            </span>
          ) : (
            <button onClick={() => setConfirmPrune(true)} disabled={!!busy} className="btn-secondary !py-1 !px-2 !text-[12px] flex-shrink-0">
              <Trash2 className="w-3 h-3" /><span>Prune</span>
            </button>
          )}
        </div>
      )}
    </div>
  );
}

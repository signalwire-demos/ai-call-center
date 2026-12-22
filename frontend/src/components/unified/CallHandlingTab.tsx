import { useEffect, useState } from 'react';
import { Loader2, Save } from 'lucide-react';
import toast from 'react-hot-toast';
import { adminApi, CallHandlingSettings } from '../../services/api';
import { Checkbox } from '../restraint';

// =============================================================================
// Call Handling Tab: how this workspace's calls are connected. Saved per
// workspace; see backend/app/services/call_handling_settings.py.
// =============================================================================

// Offered by a browser too old to list its own (Safari before 15.4).
const COMMON_ZONES = [
  'America/New_York', 'America/Chicago', 'America/Denver', 'America/Phoenix',
  'America/Los_Angeles', 'America/Anchorage', 'Pacific/Honolulu', 'America/Toronto',
  'America/Mexico_City', 'America/Sao_Paulo', 'Europe/London', 'Europe/Paris',
  'Europe/Madrid', 'Asia/Dubai', 'Asia/Kolkata', 'Asia/Singapore', 'Asia/Tokyo',
  'Australia/Sydney',
];

/** Every zone the browser knows, and the saved one whether it does or not. */
function timeZones(saved: string): string[] {
  const known = typeof Intl.supportedValuesOf === 'function'
    ? Intl.supportedValuesOf('timeZone') : COMMON_ZONES;
  return Array.from(new Set([saved, 'UTC', ...known])).sort();
}

export function CallHandlingTab() {
  const [saved, setSaved] = useState<CallHandlingSettings | null>(null);
  const [defaults, setDefaults] = useState<CallHandlingSettings | null>(null);
  const [form, setForm] = useState<CallHandlingSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const load = (settings: CallHandlingSettings) => {
    setSaved(settings);
    setForm(settings);
  };

  useEffect(() => {
    adminApi.getCallHandlingSettings()
      .then((res) => {
        load(res.data.settings);
        setDefaults(res.data.defaults);
      })
      .catch(() => toast.error('Failed to load the call handling settings'))
      .finally(() => setLoading(false));
  }, []);

  // Only what changed is sent, so a value the admin never touched keeps
  // following the default.
  const changes: Partial<CallHandlingSettings> = {};
  if (form && saved && form.agent_whisper !== saved.agent_whisper) {
    changes.agent_whisper = form.agent_whisper;
  }
  if (form && saved && form.time_zone !== saved.time_zone) {
    changes.time_zone = form.time_zone;
  }
  const dirty = Object.keys(changes).length > 0;

  const save = async () => {
    if (!dirty) return;
    setSaving(true);
    try {
      const res = await adminApi.updateCallHandlingSettings(changes);
      load(res.data.settings);
      toast.success('Call handling settings saved');
    } catch (e: any) {
      toast.error(e.response?.data?.error || 'Failed to save the call handling settings');
    } finally {
      setSaving(false);
    }
  };

  if (loading || !form) {
    return (
      <div className="flex items-center gap-2 text-ink-muted text-[13px]">
        {loading && <Loader2 className="w-4 h-4 animate-spin" />}
        {loading ? 'Loading call handling…' : 'The call handling settings could not be loaded.'}
      </div>
    );
  }

  return (
    <div className="max-w-2xl">
      <div className="mb-6">
        <h2 className="font-display text-[22px] text-ink leading-none mb-2">Call Handling</h2>
        <p className="text-[13px] text-ink-muted leading-relaxed">
          How calls are connected to your agents. These settings apply to every queue in this
          workspace.
        </p>
      </div>

      <div className="panel rounded-md p-6 space-y-6">
        <section className="space-y-3">
          <h3 className="text-[14px] font-semibold text-ink">Agent whisper</h3>
          <div>
            <Checkbox
              checked={form.agent_whisper}
              onChange={(value) => setForm({ ...form, agent_whisper: value })}
              label="Read the AI's summary to the agent before they join"
            />
            <p className="text-[11.5px] text-ink-dim mt-1 ml-6">
              The agent hears who is calling and why before they are connected. The caller waits
              while it plays, usually 10 to 25 seconds. The same details are on the agent's
              screen either way.
              {defaults && (
                <span className="text-ink-faint"> Default: {defaults.agent_whisper ? 'on' : 'off'}.</span>
              )}
            </p>
          </div>
        </section>

        <section className="space-y-3">
          <h3 className="text-[14px] font-semibold text-ink">Time zone</h3>
          <div>
            <select
              aria-label="Time zone"
              value={form.time_zone}
              onChange={(e) => setForm({ ...form, time_zone: e.target.value })}
              className="input w-72 text-[13px]"
            >
              {timeZones(form.time_zone).map((zone) => (
                <option key={zone} value={zone}>{zone.replace(/_/g, ' ')}</option>
              ))}
            </select>
            <p className="text-[11.5px] text-ink-dim mt-1">
              When a caller asks to be called back at three, this is whose three o'clock it is.
              The receptionist says the time zone when it confirms the time.
              {defaults && (
                <span className="text-ink-faint"> Default: {defaults.time_zone.replace(/_/g, ' ')}.</span>
              )}
            </p>
          </div>
        </section>

        <div className="flex items-center gap-3 pt-2 border-t border-rule">
          <button onClick={save} disabled={saving || !dirty} className="btn-primary disabled:opacity-50">
            {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
            Save
          </button>
          {dirty && !saving && (
            <button onClick={() => saved && load(saved)} className="btn-secondary">
              Discard changes
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

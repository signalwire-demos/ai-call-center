import { useEffect, useMemo, useState } from 'react';
import { Info, Loader2, Save } from 'lucide-react';
import toast from 'react-hot-toast';
import { adminApi, AssistSettings, CoachMode } from '../../services/api';
import { useAuthStore } from '../../stores/authStore';
import { isFullAdmin } from '../../lib/roles';
import { Checkbox, SegmentedControl } from '../restraint';
import { AssistSidecars } from './AssistSidecars';

// =============================================================================
// Agent Assist Tab: how the AI coach (SignalWire ai_sidecar) and the Assist
// rail behave on this workspace's calls. Saved per workspace; see
// backend/app/services/assist_settings.py. What Assist pays attention to and
// which tools it may use is set per sidecar, below these (AssistSidecars.tsx).
// =============================================================================

const MODE_OPTIONS: Array<{ value: CoachMode; label: string; hint: string }> = [
  { value: 'off', label: 'Off', hint: 'Agents turn Assist on when they want it.' },
  { value: 'on_request', label: 'On request', hint: 'Assist listens and answers when the agent asks.' },
  {
    value: 'auto',
    label: 'Auto',
    hint: 'Assist also speaks up on its own when the customer asks something, objects, or mentions a deadline.',
  },
];

// Seconds as typed, checked on save; the API takes whole milliseconds.
const SECONDS_FIELDS = {
  react_after_ms: { label: 'React after', min: 0.5, max: 10 },
  min_gap_ms: { label: 'Minimum gap', min: 0, max: 60 },
} as const;
type SecondsField = keyof typeof SECONDS_FIELDS;

// Exact, so loading a value like 1550 ms doesn't turn into a change on save.
const toSeconds = (ms: number) => String(ms / 1000);

function secondsError(field: SecondsField, text: string): string | null {
  const { label, min, max } = SECONDS_FIELDS[field];
  const value = Number(text);
  if (text.trim() === '' || !Number.isFinite(value) || value < min || value > max) {
    return `${label} must be from ${min} to ${max} seconds.`;
  }
  return null;
}

export function AgentAssistTab() {
  const { user, runtimeConfig } = useAuthStore();
  const coachOnHere = !!runtimeConfig?.coach_enabled;
  const canChangeModel = isFullAdmin(user?.role);

  const [saved, setSaved] = useState<AssistSettings | null>(null);
  const [defaults, setDefaults] = useState<AssistSettings | null>(null);
  const [form, setForm] = useState<AssistSettings | null>(null);
  const [seconds, setSeconds] = useState<Record<SecondsField, string>>({ react_after_ms: '', min_gap_ms: '' });
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const load = (settings: AssistSettings) => {
    setSaved(settings);
    setForm(settings);
    setSeconds({
      react_after_ms: toSeconds(settings.react_after_ms),
      min_gap_ms: toSeconds(settings.min_gap_ms),
    });
  };

  useEffect(() => {
    adminApi.getAssistSettings()
      .then((res) => {
        load(res.data.settings);
        setDefaults(res.data.defaults);
      })
      .catch(() => toast.error('Failed to load the Agent Assist settings'))
      .finally(() => setLoading(false));
  }, []);

  const errors = useMemo(() => {
    const found = (Object.keys(SECONDS_FIELDS) as SecondsField[])
      .map((field) => secondsError(field, seconds[field]))
      .filter((e): e is string => !!e);
    if (form && !form.model.trim()) found.push('Model is required.');
    return found;
  }, [seconds, form]);

  // Only what changed is sent, so a value the admin never touched keeps
  // following the deployment's default.
  const changes = useMemo(() => {
    if (!form || !saved) return {};
    const next: Partial<AssistSettings> = {};
    for (const field of Object.keys(SECONDS_FIELDS) as SecondsField[]) {
      if (!secondsError(field, seconds[field])) {
        const ms = Math.round(Number(seconds[field]) * 1000);
        if (ms !== saved[field]) next[field] = ms;
      }
    }
    if (form.default_mode !== saved.default_mode) next.default_mode = form.default_mode;
    if (form.agents_can_change_mode !== saved.agents_can_change_mode) {
      next.agents_can_change_mode = form.agents_can_change_mode;
    }
    if (form.react_to_agent !== saved.react_to_agent) next.react_to_agent = form.react_to_agent;
    if (form.any_language !== saved.any_language) next.any_language = form.any_language;
    if (form.rail_display !== saved.rail_display) next.rail_display = form.rail_display;
    if (form.kb_search !== saved.kb_search) next.kb_search = form.kb_search;
    if (form.model.trim() !== saved.model) next.model = form.model.trim();
    return next;
  }, [form, saved, seconds]);
  const dirty = Object.keys(changes).length > 0;

  const save = async () => {
    if (!dirty || errors.length) return;
    setSaving(true);
    try {
      const res = await adminApi.updateAssistSettings(changes);
      load(res.data.settings);
      toast.success('Agent Assist settings saved');
    } catch (e: any) {
      toast.error(e.response?.data?.error || 'Failed to save the Agent Assist settings');
    } finally {
      setSaving(false);
    }
  };

  if (loading || !form) {
    return (
      <div className="flex items-center gap-2 text-ink-muted text-[13px]">
        {loading && <Loader2 className="w-4 h-4 animate-spin" />}
        {loading ? 'Loading Agent Assist…' : 'The Agent Assist settings could not be loaded.'}
      </div>
    );
  }

  const set = <K extends keyof AssistSettings>(field: K, value: AssistSettings[K]) =>
    setForm({ ...form, [field]: value });
  const modeHint = MODE_OPTIONS.find((m) => m.value === form.default_mode)?.hint;
  const defaultNote = (text: string) => <span className="text-ink-faint"> Default: {text}.</span>;

  return (
    <div className="max-w-2xl">
      <div className="mb-6">
        <h2 className="font-display text-[22px] text-ink leading-none mb-2">Agent Assist</h2>
        <p className="text-[13px] text-ink-muted leading-relaxed">
          How Assist behaves on your agents' calls. Assist is an AI assistant that listens to
          both sides of a call, suggests what to say next and looks things up. These settings
          apply to everyone in this workspace.
        </p>
      </div>

      {!coachOnHere && (
        <div className="mb-4 flex items-start gap-2 rounded-md border border-rule p-3 text-[12.5px] text-ink-muted">
          <Info className="w-4 h-4 mt-0.5 shrink-0 text-ink-dim" />
          <span>
            The AI assistant is off on this deployment, so its settings take effect once it is
            turned on. Knowledge base search and the rail settings work now.
          </span>
        </div>
      )}

      <div className="panel rounded-md p-6 space-y-6">
        <section className="space-y-3">
          <h3 className="text-[14px] font-semibold text-ink">Assist on each call</h3>
          <div>
            <label className="block kicker mb-1.5">Starts in</label>
            <SegmentedControl
              options={MODE_OPTIONS.map(({ value, label }) => ({ value, label }))}
              value={form.default_mode}
              onChange={(value) => set('default_mode', value)}
              className="max-w-sm"
            />
            <p className="text-[11.5px] text-ink-dim mt-1.5">
              {modeHint} Assist is billed per minute while it is on.
              {defaults && defaultNote(MODE_OPTIONS.find((m) => m.value === defaults.default_mode)?.label || defaults.default_mode)}
            </p>
          </div>
          <div>
            <Checkbox
              checked={form.agents_can_change_mode}
              onChange={(value) => set('agents_can_change_mode', value)}
              label="Agents can change the mode during a call"
            />
            <p className="text-[11.5px] text-ink-dim mt-1 ml-6">
              When this is off, only admins can change it; agents keep the mode above.
            </p>
          </div>
          <div>
            <Checkbox
              checked={form.react_to_agent}
              onChange={(value) => set('react_to_agent', value)}
              label="In Auto, also react when the agent speaks"
            />
            <p className="text-[11.5px] text-ink-dim mt-1 ml-6">
              Assist normally looks at the call when the customer finishes speaking. Turn this on
              if your agents say things it should act on, such as "let me check that order": it
              then looks after the agent's lines too, to run a tool, not to suggest what to say.
              It looks at the call about twice as often.
            </p>
          </div>
          <div>
            <Checkbox
              checked={form.any_language}
              onChange={(value) => set('any_language', value)}
              label="Follow whatever language is spoken"
            />
            <p className="text-[11.5px] text-ink-dim mt-1 ml-6">
              Assist normally listens in the call's language only, and hears nothing of any other.
              Turn this on and it follows the caller into Spanish, German and others, so it can
              offer to translate when a caller is not speaking your agent's language. The live
              transcript on these calls comes from the same listening.
            </p>
          </div>
        </section>

        <section className="space-y-3 pt-5 border-t border-rule">
          <h3 className="text-[14px] font-semibold text-ink">Assist rail</h3>
          <div>
            <label className="block kicker mb-1.5">Opens</label>
            <SegmentedControl
              options={[
                { value: 'expanded' as const, label: 'Expanded' },
                { value: 'collapsed' as const, label: 'Collapsed' },
              ]}
              value={form.rail_display}
              onChange={(value) => set('rail_display', value)}
              className="max-w-[16rem]"
            />
            <p className="text-[11.5px] text-ink-dim mt-1.5">
              Agents can still open or hide it, and their browser remembers their choice.
            </p>
          </div>
          <div>
            <Checkbox
              checked={form.kb_search}
              onChange={(value) => set('kb_search', value)}
              label="Knowledge base search"
            />
            <p className="text-[11.5px] text-ink-dim mt-1 ml-6">
              Agents can search the call's knowledge base from the rail. Each agent's own setting
              in User Management still applies.
            </p>
          </div>
        </section>

        <section className="space-y-3 pt-5 border-t border-rule">
          <div>
            <h3 className="text-[14px] font-semibold text-ink">Pacing</h3>
            <p className="text-[11.5px] text-ink-dim mt-1">
              Changes apply the next time Assist starts on a call; one already running keeps
              its settings.
            </p>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {(Object.keys(SECONDS_FIELDS) as SecondsField[]).map((field) => (
              <div key={field}>
                <label htmlFor={`assist-${field}`} className="block kicker mb-1.5">
                  {SECONDS_FIELDS[field].label}
                </label>
                <div className="flex items-center gap-2">
                  <input
                    id={`assist-${field}`}
                    type="number"
                    inputMode="decimal"
                    step="any"
                    min={SECONDS_FIELDS[field].min}
                    max={SECONDS_FIELDS[field].max}
                    value={seconds[field]}
                    onChange={(e) => setSeconds({ ...seconds, [field]: e.target.value })}
                    className="input w-24 mono text-[12px]"
                  />
                  <span className="text-[12px] text-ink-dim">seconds</span>
                </div>
                <p className="text-[11.5px] text-ink-dim mt-1">
                  {field === 'react_after_ms'
                    ? 'How long Assist waits after someone finishes speaking. Longer lets a full thought land first.'
                    : 'The shortest time between two looks at the call.'}
                  {defaults && defaultNote(`${toSeconds(defaults[field])} s`)}
                </p>
              </div>
            ))}
          </div>
          <div>
            <label htmlFor="assist-model" className="block kicker mb-1.5">Model</label>
            <input
              id="assist-model"
              value={form.model}
              onChange={(e) => set('model', e.target.value)}
              disabled={!canChangeModel}
              maxLength={64}
              className="input w-64 mono text-[12px] disabled:opacity-60"
            />
            <p className="text-[11.5px] text-ink-dim mt-1">
              {canChangeModel
                ? 'The model Assist runs on.'
                : 'Set by the deployment.'}
              {canChangeModel && defaults && defaultNote(defaults.model)}
            </p>
          </div>
          {errors.map((e) => (
            <p key={e} className="text-[11.5px] text-urgent-soft">{e}</p>
          ))}
        </section>

        <div className="flex items-center gap-3 pt-2 border-t border-rule">
          <button onClick={save} disabled={saving || !dirty || errors.length > 0} className="btn-primary disabled:opacity-50">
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

      <AssistSidecars />
    </div>
  );
}

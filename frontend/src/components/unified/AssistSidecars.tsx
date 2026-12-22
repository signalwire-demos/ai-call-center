import { useEffect, useState } from 'react';
import { Loader2, Pencil, Plus, Save, Trash2 } from 'lucide-react';
import toast from 'react-hot-toast';
import { adminApi, AssistSidecar, AssistSidecarOptions, AssistToolMode } from '../../services/api';
import { Checkbox, Chip, SegmentedControl } from '../restraint';
import { ConfirmModal } from '../shared/ConfirmModal';

// Sidecars: versions of Assist an admin sets up (Settings > Agent Assist,
// "Scope and tools"). Each has a scope in the admin's words and a choice per
// tool. The screen leads with one for every call; a queue can be given its
// own, which is the less common need. Backend: app/services/assist_sidecars.py.
// With none, every call gets Assist as it comes: no scope of its own, every
// tool bound to it, lookups run at once and anything else waits for the agent.

const TOOL_MODES: Array<{ value: AssistToolMode; label: string }> = [
  { value: 'off', label: 'Off' },
  { value: 'auto', label: 'Runs at once' },
  { value: 'confirm', label: 'Needs confirm' },
];

const toolLabel = (name: string) => {
  const text = name.replace(/[_-]+/g, ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
};

interface Draft {
  id: number | null;
  name: string;
  scope: string;
  tools: Record<string, AssistToolMode>;
  queue_slugs: string[];
  is_default: boolean;
}

const draftOf = (sidecar: AssistSidecar | null): Draft => ({
  id: sidecar?.id ?? null,
  name: sidecar?.name ?? '',
  scope: sidecar?.scope ?? '',
  tools: { ...(sidecar?.tools ?? {}) },
  queue_slugs: [...(sidecar?.queue_slugs ?? [])],
  is_default: sidecar?.is_default ?? false,
});

/** The first one an admin makes: for every call, until a queue gets its own. */
const firstDraft = (): Draft => ({ ...draftOf(null), name: 'Every call', is_default: true });

export function AssistSidecars() {
  const [options, setOptions] = useState<AssistSidecarOptions | null>(null);
  const [sidecars, setSidecars] = useState<AssistSidecar[]>([]);
  const [loading, setLoading] = useState(true);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState<AssistSidecar | null>(null);

  useEffect(() => {
    adminApi.listAssistSidecars()
      .then((res) => {
        setOptions(res.data);
        setSidecars(res.data.sidecars);
      })
      .catch(() => toast.error('Failed to load the sidecars'))
      .finally(() => setLoading(false));
  }, []);

  const queueName = (slug: string) => options?.queues.find((q) => q.slug === slug)?.name || slug;
  // Which other sidecar a queue belongs to now: saving takes it from there.
  const ownerOf = (slug: string) =>
    sidecars.find((s) => s.id !== draft?.id && s.queue_slugs.includes(slug))?.name;
  const currentDefault = sidecars.find((s) => s.is_default && s.id !== draft?.id)?.name;

  const save = async () => {
    if (!draft || !draft.name.trim()) return;
    setSaving(true);
    const body = {
      name: draft.name.trim(), scope: draft.scope, tools: draft.tools,
      queue_slugs: draft.queue_slugs, is_default: draft.is_default,
    };
    try {
      const res = draft.id === null
        ? await adminApi.createAssistSidecar(body)
        : await adminApi.updateAssistSidecar(draft.id, body);
      setSidecars(res.data.sidecars);
      setDraft(null);
      toast.success(`${body.name} saved`);
    } catch (e: any) {
      toast.error(e.response?.data?.error || 'Failed to save the sidecar');
    } finally {
      setSaving(false);
    }
  };

  const remove = async (sidecar: AssistSidecar) => {
    setDeleting(null);
    try {
      const res = await adminApi.deleteAssistSidecar(sidecar.id);
      setSidecars(res.data.sidecars);
      if (draft?.id === sidecar.id) setDraft(null);
      toast.success(`${sidecar.name} deleted`);
    } catch (e: any) {
      toast.error(e.response?.data?.error || 'Failed to delete the sidecar');
    }
  };

  if (loading) {
    return (
      <div className="mt-8 flex items-center gap-2 text-ink-muted text-[13px]">
        <Loader2 className="w-4 h-4 animate-spin" />
        Loading scope and tools…
      </div>
    );
  }
  if (!options) return null;
  const scopeLimit = options.limits.scope;

  return (
    <div className="mt-10">
      <div className="mb-4">
        <h2 className="font-display text-[19px] text-ink leading-none mb-2">Scope and tools</h2>
        <p className="text-[13px] text-ink-muted leading-relaxed">
          What Assist should pay attention to on a call, and which of your tools it may use.
          Each set of these is a sidecar. One covers every call; a queue can have its own.
        </p>
      </div>

      {sidecars.length === 0 && !draft && (
        <div className="panel rounded-md flex items-center gap-3 px-4 py-3">
          <div className="min-w-0 flex-1">
            <div className="text-[14px] font-medium text-ink">Every call</div>
            <p className="mt-0.5 text-[12.5px] text-ink-muted">
              No scope written. {options.tools.length > 0
                ? `All ${options.tools.length} tools on: lookups run at once, anything else needs the agent's confirm.`
                : 'No tools bound to Assist yet.'}
            </p>
          </div>
          <button onClick={() => setDraft(firstDraft())} className="btn-primary shrink-0">
            <Pencil className="w-3.5 h-3.5" />
            Set scope and tools
          </button>
        </div>
      )}

      {sidecars.length > 0 && (
        <ul className="panel rounded-md divide-y divide-rule">
          {sidecars.map((sidecar) => {
            const off = Object.values(sidecar.tools).filter((mode) => mode === 'off').length;
            const available = options.tools.length;
            return (
              <li key={sidecar.id} className="flex items-center gap-3 px-4 py-3">
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[14px] font-medium text-ink">{sidecar.name}</span>
                    {sidecar.is_default && <Chip>Default</Chip>}
                    {sidecar.queue_slugs.map((slug) => <Chip key={slug}>{queueName(slug)}</Chip>)}
                    {!sidecar.is_default && sidecar.queue_slugs.length === 0 && (
                      <span className="text-[12px] text-ink-dim">Not in use</span>
                    )}
                  </div>
                  <p className="mt-0.5 text-[12.5px] text-ink-muted truncate">
                    {sidecar.scope || 'No scope written.'}
                    {available > 0 && <span className="text-ink-dim"> {available - Math.min(off, available)} of {available} tools on.</span>}
                  </p>
                </div>
                <button
                  onClick={() => setDraft(draftOf(sidecar))}
                  className="btn-secondary !px-2"
                  aria-label={`Edit ${sidecar.name}`}
                  title="Edit"
                >
                  <Pencil className="w-3.5 h-3.5" />
                </button>
                <button
                  onClick={() => setDeleting(sidecar)}
                  className="btn-secondary !px-2"
                  aria-label={`Delete ${sidecar.name}`}
                  title="Delete"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </li>
            );
          })}
        </ul>
      )}

      {sidecars.length > 0 && !draft && (
        <button onClick={() => setDraft(draftOf(null))} className="btn-secondary mt-3">
          <Plus className="w-3.5 h-3.5" />
          Add another for a specific queue
        </button>
      )}

      {draft && (
        <div className="panel rounded-md p-6 mt-4 space-y-6">
          <h3 className="text-[14px] font-semibold text-ink">
            {draft.id === null ? (sidecars.length === 0 ? 'Scope and tools for every call' : 'A sidecar for a specific queue') : `Edit ${sidecars.find((s) => s.id === draft.id)?.name || 'sidecar'}`}
          </h3>

          <div>
            <label htmlFor="sidecar-name" className="block kicker mb-1.5">Name</label>
            <input
              id="sidecar-name"
              value={draft.name}
              maxLength={options.limits.name}
              onChange={(e) => setDraft({ ...draft, name: e.target.value })}
              placeholder="Support desk"
              className="input max-w-sm"
            />
          </div>

          <div>
            <label htmlFor="sidecar-scope" className="block kicker mb-1.5">Scope</label>
            <textarea
              id="sidecar-scope"
              value={draft.scope}
              maxLength={scopeLimit}
              rows={5}
              onChange={(e) => setDraft({ ...draft, scope: e.target.value })}
              placeholder="What this sidecar is for, in your own words. For example: Help with orders, deliveries and returns. Look up the order as soon as the customer gives a number. Do not suggest other products."
              className="input w-full leading-relaxed"
            />
            <p className="text-[11.5px] text-ink-dim mt-1">
              Assist follows this on its calls, on top of its ground rules (it never speaks on
              the call, and only the agent sees it). {draft.scope.length} of {scopeLimit} characters.
            </p>
          </div>

          <div>
            <span className="block kicker mb-1.5">Used by</span>
            <div className="space-y-1.5">
              {options.queues.map((queue) => {
                const owner = ownerOf(queue.slug);
                const on = draft.queue_slugs.includes(queue.slug);
                return (
                  <div key={queue.slug}>
                    <Checkbox
                      checked={on}
                      onChange={(value) => setDraft({
                        ...draft,
                        queue_slugs: value
                          ? [...draft.queue_slugs, queue.slug]
                          : draft.queue_slugs.filter((s) => s !== queue.slug),
                      })}
                      label={`Calls in ${queue.name}`}
                    />
                    {on && owner && (
                      <p className="text-[11.5px] text-ink-dim ml-6">Now using {owner}. Saving moves it here.</p>
                    )}
                  </div>
                );
              })}
              <Checkbox
                checked={draft.is_default}
                onChange={(value) => setDraft({ ...draft, is_default: value })}
                label="Every other call (the default)"
              />
              {draft.is_default && currentDefault && (
                <p className="text-[11.5px] text-ink-dim ml-6">The default is {currentDefault} now. Saving makes it this one.</p>
              )}
            </div>
          </div>

          <div>
            <span className="block kicker mb-1.5">Tools</span>
            {options.tools.length === 0 ? (
              <p className="text-[12.5px] text-ink-dim">
                No tools are bound to Assist. In External Tools, edit a gateway and tick Agent
                Assist; its tools then show here.
              </p>
            ) : (
              <>
                <p className="text-[11.5px] text-ink-dim mb-2">
                  A tool that runs at once opens its result in the agent's widget. One that needs
                  a confirm is prepared there and runs when the agent clicks.
                </p>
                <ul className="divide-y divide-rule border-y border-rule">
                  {options.tools.map((tool) => (
                    <li key={tool.name} className="flex items-center gap-4 py-2.5">
                      <div className="min-w-0 flex-1">
                        <div className="text-[13px] font-medium text-ink">{toolLabel(tool.name)}</div>
                        <p className="text-[12px] text-ink-muted line-clamp-2" title={tool.description}>{tool.description}</p>
                      </div>
                      <SegmentedControl
                        options={TOOL_MODES}
                        value={draft.tools[tool.name] || tool.default}
                        onChange={(mode) => setDraft({ ...draft, tools: { ...draft.tools, [tool.name]: mode } })}
                        className="shrink-0 w-[330px] max-sm:w-full"
                      />
                    </li>
                  ))}
                </ul>
              </>
            )}
          </div>

          <div className="flex items-center gap-3 pt-2 border-t border-rule">
            <button onClick={save} disabled={saving || !draft.name.trim()} className="btn-primary disabled:opacity-50">
              {saving ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
              Save scope and tools
            </button>
            <button onClick={() => setDraft(null)} disabled={saving} className="btn-secondary">Cancel</button>
            <span className="text-[11.5px] text-ink-dim">Applies the next time Assist starts on a call.</span>
          </div>
        </div>
      )}

      {deleting && (
        <ConfirmModal
          title={`Delete ${deleting.name}?`}
          message={
            deleting.is_default || deleting.queue_slugs.length
              ? 'The calls that use it go back to the default, or to Assist as it comes.'
              : 'No calls use it.'
          }
          onConfirm={() => remove(deleting)}
          onCancel={() => setDeleting(null)}
        />
      )}
    </div>
  );
}

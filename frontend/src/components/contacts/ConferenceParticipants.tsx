import { MicOff, Phone, Shield, Headphones, UserPlus } from 'lucide-react';
import { ConferenceParticipant } from '../../types/callcenter';
import { AI_GLYPH } from '../restraint';

interface ConferenceParticipantsProps {
  participants: ConferenceParticipant[];
  className?: string;
}

// Roles are words, not colors: the only hue here is the AI glyph.
const typeConfig: Record<string, { label: string; icon: typeof Phone | null }> = {
  customer: { label: 'caller', icon: Phone },
  agent: { label: 'agent', icon: Headphones },
  ai: { label: 'AI', icon: null },
  supervisor: { label: 'supervisor', icon: Shield },
  backup: { label: 'backup', icon: UserPlus },
};

export function ConferenceParticipants({ participants, className = '' }: ConferenceParticipantsProps) {
  const activeParticipants = participants.filter(p => p.status === 'active' || p.status === 'joining');

  if (activeParticipants.length === 0) return null;

  return (
    <div className={`bg-canvas-raised border border-rule rounded-md p-3 ${className}`}>
      <div className="flex items-center gap-2 mb-1.5">
        <span className="text-[12px] font-medium text-ink">On the call</span>
        <span className="text-[12px] text-ink-muted">{activeParticipants.length}</span>
      </div>
      <div className="space-y-0.5">
        {activeParticipants.map((p) => {
          const config = typeConfig[p.participantType] || typeConfig.agent;
          const Icon = config.icon;
          return (
            <div key={p.id} className="flex items-center gap-2.5 py-1">
              <span className="w-6 h-6 rounded-full bg-canvas-elevated flex items-center justify-center flex-shrink-0">
                {Icon
                  ? <Icon className="w-3 h-3 text-ink-muted" />
                  : <span aria-hidden className="text-[11px] text-ai">{AI_GLYPH}</span>}
              </span>
              <span className="text-[13px] text-ink truncate min-w-0">
                {p.displayName || p.participantId || `Participant ${p.id}`}
                <span className="text-ink-muted"> · {config.label}</span>
              </span>
              <span className="ml-auto flex items-center gap-1.5 flex-shrink-0 text-[12px] text-ink-muted">
                {p.status === 'joining' && <span>Joining…</span>}
                {p.isMuted && (
                  <span title="Muted" className="inline-flex items-center gap-1">
                    <MicOff className="w-3.5 h-3.5" />
                    Muted
                  </span>
                )}
              </span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

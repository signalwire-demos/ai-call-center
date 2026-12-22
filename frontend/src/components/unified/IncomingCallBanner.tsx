import { useState, useEffect } from 'react';
import { Phone, PhoneOff, Star, Building2, UserPlus, Shield } from 'lucide-react';
import { contactsApi } from '../../services/api';
import { AgentContextCard, AgentCollectedData, hasContext } from '../shared/AgentContextCard';

interface IncomingCallBannerProps {
  phoneNumber: string;
  callerName?: string;
  queueId?: string;
  aiContext?: AgentCollectedData;
  onAnswer: () => void;
  onDecline: () => void;
  assignmentType?: 'normal' | 'backup' | 'escalation' | 'transfer';
  requestingAgent?: { id: number; name: string; email?: string };
  /** A transfer's note from the agent handing the call over. */
  transferNote?: string;
  whisperMode?: boolean;
}

interface DigestEntry {
  ended_at?: string;
  reason?: string;
  summary?: string;
  disposition?: string;
}

interface ContactInfo {
  displayName: string;
  company?: string;
  isVip?: boolean;
  accountTier?: string;
  totalCalls?: number;
  interactionDigest?: DigestEntry[];
}

// "2d ago" style age for the last-interaction chip; empty when unparseable.
function ageLabel(iso?: string): string {
  if (!iso) return '';
  const then = Date.parse(iso);
  if (Number.isNaN(then)) return '';
  const days = Math.floor((Date.now() - then) / 86_400_000);
  if (days <= 0) return 'today';
  if (days < 7) return `${days}d ago`;
  if (days < 30) return `${Math.floor(days / 7)}w ago`;
  return `${Math.floor(days / 30)}mo ago`;
}

export function IncomingCallBanner({
  phoneNumber,
  callerName,
  queueId,
  aiContext,
  onAnswer,
  onDecline,
  assignmentType = 'normal',
  requestingAgent,
  transferNote,
  whisperMode,
}: IncomingCallBannerProps) {
  const [contactInfo, setContactInfo] = useState<ContactInfo | null>(null);
  const [isLookingUp, setIsLookingUp] = useState(!callerName);

  useEffect(() => {
    // Always look the contact up. Queue assignments pass the AI-collected
    // name as callerName, and skipping the lookup for those known callers
    // would lose the VIP star, tier and Returning/history line on the path
    // most likely to have history.
    // callerName still wins for display; the lookup only adds context.
    const lookupContact = async () => {
      try {
        const response = await contactsApi.lookup(phoneNumber);
        const data = response.data;
        if (data && 'displayName' in data) {
          setContactInfo({
            displayName: data.displayName,
            company: data.company,
            isVip: data.isVip,
            accountTier: data.accountTier,
            totalCalls: data.totalCalls,
            interactionDigest: data.interactionDigest,
          });
        }
      } catch {
        // Contact not found - that's okay
      } finally {
        setIsLookingUp(false);
      }
    };
    lookupContact();
  }, [phoneNumber, callerName]);

  const displayName = callerName || contactInfo?.displayName || 'Unknown caller';
  const isKnown = !!contactInfo || !!callerName;
  const wasAI = hasContext(aiContext);
  const isFromQueue = !!queueId;
  const isBackup = assignmentType === 'backup';
  const isEscalation = assignmentType === 'escalation';
  const isTransfer = assignmentType === 'transfer';
  const isMultiAgent = isBackup || isEscalation;

  // Left rail color: single thin vertical accent, no full-width tint background
  const railColor = isEscalation
    ? 'bg-wait'
    : isBackup
      ? 'bg-sw-turquoise'
      : 'bg-live';

  const answerLabel = isEscalation
    ? (whisperMode ? 'Join · whisper' : 'Join call')
    : isBackup
    ? 'Join as backup'
    : 'Answer';

  const formatPhone = (phone: string) => {
    if (phone.length === 11 && phone.startsWith('1')) {
      return `+1 (${phone.slice(1, 4)}) ${phone.slice(4, 7)}-${phone.slice(7)}`;
    }
    return phone;
  };

  const kind = isEscalation ? 'Escalation' : isBackup ? 'Backup requested' : isTransfer ? 'Transfer' : 'Incoming call';
  const last = contactInfo?.interactionDigest?.[0];
  const lastTopic = (last?.reason || last?.summary || '').slice(0, 48);
  const lastAge = ageLabel(last?.ended_at);
  // The quiet facts about the caller, in one line.
  const facts: React.ReactNode[] = [<span key="phone" className="mono">{formatPhone(phoneNumber)}</span>];
  if (contactInfo?.company) {
    facts.push(<span key="company" className="inline-flex items-center gap-1"><Building2 className="w-3 h-3" />{contactInfo.company}</span>);
  }
  if (contactInfo?.accountTier && contactInfo.accountTier !== 'prospect') {
    facts.push(<span key="tier" className="capitalize">{contactInfo.accountTier}</span>);
  }
  // Returning-caller recognition at answer time: the digest holds terminal
  // calls only, so it never counts the call that's ringing right now.
  if (last) {
    facts.push(
      <span key="returning">
        Returning{lastTopic && <>, last: {lastTopic}</>}{lastAge && <span className="text-ink-dim"> ({lastAge})</span>}
      </span>,
    );
  }
  if (isFromQueue && !(wasAI && aiContext?.department)) {
    facts.push(<span key="queue" className="mono text-[11px]">{queueId}</span>);
  }

  return (
    // Renders inline at the top of the page flex container (UnifiedAgentDesktop
    // mounts it before the header), not `fixed`: an overlay would cover the
    // header and tabs, and agents couldn't navigate while a call was
    // assigned. Inline-flow placement pushes header/content down.
    //
    // Two short lines and the buttons, the full width of the page: who is
    // calling and what about on the first, the quiet facts on the second.
    <div className="relative w-full z-40 animate-slide-down">
      <div className="relative bg-canvas-raised border-b border-rule">
        {/* Thin colored left rail: single accent, no full-width tint */}
        <div className={`absolute left-0 top-0 bottom-0 w-[3px] ${railColor}`} />

        <div className="flex items-center gap-3.5 pl-6 pr-4 py-2 max-md:flex-wrap">
          {/* Pulse dot instead of icon box: less visual weight */}
          <div className="relative flex items-center justify-center w-2.5 h-2.5 shrink-0">
            <span className={`absolute inset-0 rounded-full ${railColor} animate-pulse`} />
            <span className={`absolute inset-0 rounded-full ${railColor} opacity-40 animate-ping`} />
          </div>

          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-2 min-w-0">
              <span className="text-[12px] text-ink-muted shrink-0">
                {kind}
                {(isMultiAgent || isTransfer) && requestingAgent && (
                  <> from <span className="text-ink">{requestingAgent.name}</span>{whisperMode && ', whisper'}</>
                )}
              </span>
              <span className="font-semibold text-[15px] text-ink leading-tight truncate shrink-0 max-w-[40%]">
                {isLookingUp ? 'Looking up…' : displayName}
              </span>
              {contactInfo?.isVip && (
                <Star className="w-3.5 h-3.5 text-wait fill-wait flex-shrink-0" />
              )}
              {!isKnown && !isLookingUp && (
                <span className="text-[11.5px] text-ink-muted shrink-0">New</span>
              )}
              {/* What the AI learned before handing the call on */}
              {wasAI && aiContext && (
                <AgentContextCard context={aiContext} variant="inline" className="text-[13px]" />
              )}
            </div>

            <div className="flex items-center gap-x-2 text-[12px] text-ink-muted mt-0.5 min-w-0 whitespace-nowrap overflow-hidden">
              {facts.map((fact, index) => (
                <span key={index} className="inline-flex items-center gap-2 shrink-0 last:shrink last:min-w-0 last:truncate">
                  {index > 0 && <span className="text-ink-faint" aria-hidden>/</span>}
                  {fact}
                </span>
              ))}
            </div>

            {isTransfer && transferNote && (
              <p className="m-0 mt-1 text-[12.5px] text-ink truncate" title={transferNote}>
                <span className="text-ink-muted">{requestingAgent ? `${requestingAgent.name}: ` : 'Note: '}</span>
                {transferNote}
              </p>
            )}
          </div>

          {/* Actions. Solid fills, white text, no tints. */}
          <div className="flex items-center gap-2 shrink-0">
            <button
              onClick={onDecline}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-urgent hover:bg-urgent/90 text-white font-semibold text-[13px] transition-colors"
            >
              <PhoneOff className="w-3.5 h-3.5" />
              Decline
            </button>
            <button
              onClick={onAnswer}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg bg-live hover:bg-live/90 text-white font-semibold text-[13px] transition-colors"
            >
              {isEscalation ? <Shield className="w-3.5 h-3.5" /> :
               isBackup ? <UserPlus className="w-3.5 h-3.5" /> :
               <Phone className="w-3.5 h-3.5" />}
              {answerLabel}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export default IncomingCallBanner;

import { useState, useEffect } from 'react';
import { Phone, PhoneOff, Star, UserPlus, Shield } from 'lucide-react';
import { contactsApi } from '../../services/api';
import { AgentCollectedData, UrgencyChip, hasContext } from '../shared/AgentContextCard';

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
  const isBackup = assignmentType === 'backup';
  const isEscalation = assignmentType === 'escalation';
  const isTransfer = assignmentType === 'transfer';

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

  // What the person about to answer needs: who, which team, what about,
  // and why it is ringing them when that is not just a call from the queue.
  // The rest of what is known (number, company, tier, an earlier call) is
  // on the caller's page the moment they answer, and in the hover text here.
  const kind = isEscalation ? 'Escalation' : isBackup ? 'Backup' : isTransfer ? 'Transfer' : null;
  const about = wasAI && aiContext
    ? (aiContext.issue || aiContext.issue_description || aiContext.reason || aiContext.additional_info || '')
    : '';
  const team = (wasAI && aiContext?.department) || queueId || '';
  const last = contactInfo?.interactionDigest?.[0];
  const details = [
    formatPhone(phoneNumber),
    contactInfo?.company,
    contactInfo?.accountTier && contactInfo.accountTier !== 'prospect' ? contactInfo.accountTier : null,
    last ? `Returning${last.reason || last.summary ? `, last: ${(last.reason || last.summary || '').slice(0, 60)}` : ''}${ageLabel(last.ended_at) ? ` (${ageLabel(last.ended_at)})` : ''}` : null,
    about || null,
    wasAI && aiContext?.urgency && aiContext.urgency !== 'normal' ? `Urgency: ${aiContext.urgency}${aiContext.urgency_reason ? ` (${aiContext.urgency_reason})` : ''}` : null,
  ].filter(Boolean).join('\n');
  // An unknown caller has no name: their number is who they are.
  const shownName = isLookingUp ? 'Looking up…' : isKnown ? displayName : formatPhone(phoneNumber);

  return (
    // A pill at the top of the page, over it and not in it: the page does
    // not jump when a call rings, and the tabs under it stay usable either
    // side. It carries only what is needed to decide to answer.
    // Centred by the row, not by a transform: the slide-in animates one.
    // Mounted straight after the page header, as a zero-height anchor: the
    // pill hangs just under the header, so the tabs stay clickable.
    <div className="relative h-0 z-50">
    <div className="absolute inset-x-0 top-2 flex justify-center px-2 pointer-events-none">
      <div
        className="pointer-events-auto flex flex-col w-fit max-w-[680px] min-w-0 rounded-2xl bg-canvas-elevated border border-rule-strong shadow-lg animate-slide-down"
        title={details}
      >
        <div className="flex items-center gap-3 pl-4 pr-2 py-2">
          <div className="relative flex items-center justify-center w-2.5 h-2.5 shrink-0">
            <span className={`absolute inset-0 rounded-full ${railColor} animate-pulse`} />
            <span className={`absolute inset-0 rounded-full ${railColor} opacity-40 animate-ping`} />
          </div>

          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5 min-w-0">
              <span className="font-semibold text-[14.5px] text-ink leading-tight truncate">{shownName}</span>
              {contactInfo?.isVip && <Star className="w-3.5 h-3.5 text-wait fill-wait shrink-0" />}
              {!isKnown && !isLookingUp && <span className="text-[11.5px] text-ink-muted shrink-0">New</span>}
            </div>
            <div className="flex items-center gap-1.5 text-[12px] text-ink-muted min-w-0">
              {kind && (
                <span className="min-w-0 truncate text-ink">
                  {kind}{requestingAgent && <> from {requestingAgent.name}</>}{whisperMode && ', whisper'}
                </span>
              )}
              {team && <span className="shrink-0 capitalize">{team}</span>}
              {/* Known before answering, as it always was. */}
              {wasAI && <UrgencyChip urgency={aiContext?.urgency} reason={aiContext?.urgency_reason} />}
              {about && <span className="truncate">{about}</span>}
            </div>
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            <button
              onClick={onDecline}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full bg-urgent hover:bg-urgent/90 text-white font-semibold text-[13px] transition-colors"
            >
              <PhoneOff className="w-3.5 h-3.5" />
              Decline
            </button>
            <button
              onClick={onAnswer}
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-full bg-live hover:bg-live/90 text-white font-semibold text-[13px] transition-colors"
            >
              {isEscalation ? <Shield className="w-3.5 h-3.5" /> :
               isBackup ? <UserPlus className="w-3.5 h-3.5" /> :
               <Phone className="w-3.5 h-3.5" />}
              {answerLabel}
            </button>
          </div>
        </div>

        {/* What the agent handing the call over wrote: theirs to read first. */}
        {isTransfer && transferNote && (
          <p className="m-0 px-4 pb-2.5 text-[12.5px] text-ink leading-snug">
            <span className="text-ink-muted">{requestingAgent ? `${requestingAgent.name}: ` : 'Note: '}</span>
            {transferNote}
          </p>
        )}
      </div>
    </div>
    </div>
  );
}

export default IncomingCallBanner;

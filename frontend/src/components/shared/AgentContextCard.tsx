import {
  User,
  Building2,
  AlertTriangle,
  MessageSquare,
  Tag,
  DollarSign,
  Headphones,
  ChevronDown,
  ChevronUp,
} from 'lucide-react';
import { useState, type ReactNode } from 'react';
import { Chip, AI_GLYPH } from '../restraint';

export interface AgentCollectedData {
  customer_name?: string;
  account_number?: string;
  reason?: string;
  issue?: string;
  issue_description?: string;
  urgency?: string;
  urgency_reason?: string;
  priority?: number;
  department?: string;
  interest?: string;
  company?: string;
  budget?: string;
  error_message?: string;
  additional_info?: string;
  ai_summary?: string;
  source_agent?: string;
  preferred_handling?: 'ai' | 'human';
  queue?: string;
  escalated_from?: string;
  escalation_reason?: string;
  global_data?: Record<string, any>;
}

interface AgentContextCardProps {
  context: AgentCollectedData;
  /** 'inline': no box, for a line of other facts (the incoming call
   *  banner): the team and urgency as chips, then what it is about. */
  variant?: 'compact' | 'full' | 'inline';
  collapsible?: boolean;
  className?: string;
  /** Something to sit in the collapsible header beside the toggle, with
   * room of its own (a link, a badge). */
  headerExtra?: ReactNode;
  /** Opens the conversation the hand-off came from (the AI's part of the
   * call). Shown as a link on the one-line hand-off. */
  onReadConversation?: () => void;
  /** The AI that gathered this still has the call, so it is not a hand-off
   * yet: the line reads as what is known so far. */
  inProgress?: boolean;
}

function formatAgentName(raw?: string): string {
  if (!raw) return 'AI Agent';
  return raw.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
}

/** Only an urgency the AI judged high gets a chip (color marks deviation,
 *  never decoration). 'medium' is the AI's "nothing stood out", which it says
 *  on nearly every call, and a priority number alone is the queue's default:
 *  showing either would flag every call. */
export function UrgencyChip({ urgency, reason }: { urgency?: string; reason?: string }) {
  if (urgency !== 'high') return null;
  return <Chip dot="error" title={reason || undefined}>High urgency</Chip>;
}

function AiLabel({ children }: { children: React.ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-ink">
      <span aria-hidden className="text-ai">{AI_GLYPH}</span>
      {children}
    </span>
  );
}

function CompactView({ context }: { context: AgentCollectedData }) {
  const issueText = context.issue || context.issue_description || context.reason || context.additional_info;

  return (
    <div className="flex items-start gap-2 text-[12px]">
      <span aria-hidden className="text-ai mt-px flex-shrink-0">{AI_GLYPH}</span>
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-1.5 flex-wrap">
          {context.customer_name && (
            <span className="font-medium text-ink">{context.customer_name}</span>
          )}
          {context.company && (
            <span className="text-ink-dim">({context.company})</span>
          )}
          {context.department && (
            <Chip className="capitalize">{context.department}</Chip>
          )}
          <UrgencyChip urgency={context.urgency} reason={context.urgency_reason} />
        </div>
        {issueText && (
          <p className="text-ink-dim mt-0.5 line-clamp-1">{issueText}</p>
        )}
      </div>
    </div>
  );
}

/** What the hand-off is about, in one sentence. */
function headlineOf(context: AgentCollectedData): string {
  return context.issue || context.issue_description || context.reason || context.additional_info || context.ai_summary || '';
}

/** Whether the AI collected anything the one-line hand-off does not say.
 *  Its prose summary does not count: it says the line again, longer. */
function hasMoreThanHeadline(context: AgentCollectedData): boolean {
  const headline = headlineOf(context);
  return !!(
    context.company || context.account_number || context.interest || context.budget
    || context.error_message || context.escalation_reason
    || (context.additional_info && context.additional_info !== headline)
    || ((context.urgency === 'high' || context.urgency === 'low') && context.urgency_reason)
  );
}

/** `brief`: under the one-line hand-off, which already says who is calling
 *  (the page header) and what about (the line itself). */
function FullView({ context, showHeader = true, brief = false }: { context: AgentCollectedData; showHeader?: boolean; brief?: boolean }) {
  const issueText = context.issue || context.issue_description || context.reason;

  const rows: { icon: React.ReactNode; label: string; value: string; highlight?: boolean }[] = [];

  if (context.customer_name && !brief) rows.push({ icon: <User className="w-3.5 h-3.5" />, label: 'Customer', value: context.customer_name });
  if (context.company) rows.push({ icon: <Building2 className="w-3.5 h-3.5" />, label: 'Company', value: context.company });
  if (context.account_number) rows.push({ icon: <Tag className="w-3.5 h-3.5" />, label: 'Account', value: context.account_number });
  // The collapsible header already shows the department as a chip.
  if (context.department && showHeader) rows.push({ icon: <Headphones className="w-3.5 h-3.5" />, label: 'Department', value: context.department });
  if (issueText && !brief) rows.push({ icon: <MessageSquare className="w-3.5 h-3.5" />, label: 'Issue', value: issueText, highlight: true });
  if (context.additional_info && context.additional_info !== issueText) rows.push({ icon: <MessageSquare className="w-3.5 h-3.5" />, label: 'Details', value: context.additional_info });
  if (context.interest) rows.push({ icon: <Tag className="w-3.5 h-3.5" />, label: 'Interest', value: context.interest });
  if (context.budget) rows.push({ icon: <DollarSign className="w-3.5 h-3.5" />, label: 'Budget', value: context.budget });
  if (context.error_message) rows.push({ icon: <AlertTriangle className="w-3.5 h-3.5" />, label: 'Error', value: context.error_message });
  if (context.escalation_reason) rows.push({ icon: <AlertTriangle className="w-3.5 h-3.5" />, label: 'Escalation', value: context.escalation_reason });
  // Why the AI judged it high or low, when it did.
  if ((context.urgency === 'high' || context.urgency === 'low') && context.urgency_reason) {
    rows.push({ icon: <AlertTriangle className="w-3.5 h-3.5" />, label: context.urgency === 'high' ? 'Urgent' : 'Not urgent', value: context.urgency_reason, highlight: context.urgency === 'high' });
  }

  return (
    <div className="space-y-3">
      {showHeader && (
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <AiLabel>{formatAgentName(context.source_agent || context.escalated_from)}</AiLabel>
            <span className="text-[12px] text-ink-dim">collected</span>
          </div>
          <UrgencyChip urgency={context.urgency} reason={context.urgency_reason} />
        </div>
      )}

      {rows.length > 0 && <div className="grid gap-1.5">
        {rows.map((row, idx) => (
          <div key={idx} className="flex items-start gap-2.5 text-[13px]">
            <span className="text-ink-dim mt-0.5">{row.icon}</span>
            <span className="text-ink-dim min-w-[88px] flex-shrink-0 text-[12px]">{row.label}</span>
            <span className={`${row.highlight ? 'text-ink font-medium' : 'text-ink-muted'}`}>
              {row.value}
            </span>
          </div>
        ))}
      </div>}

      {context.ai_summary && !brief && (
        <p className={`text-[12.5px] text-ink-muted leading-relaxed ${rows.length > 0 ? 'pt-2.5 border-t border-rule' : ''}`}>
          {context.ai_summary}
        </p>
      )}
    </div>
  );
}

export function hasContext(context?: AgentCollectedData | null): boolean {
  if (!context) return false;
  return !!(
    context.customer_name ||
    context.reason ||
    context.issue ||
    context.issue_description ||
    context.department ||
    context.urgency ||
    context.interest ||
    context.company ||
    context.budget ||
    context.error_message ||
    context.ai_summary ||
    context.additional_info
  );
}

export function AgentContextCard({
  context,
  variant = 'full',
  collapsible = false,
  className = '',
  headerExtra,
  onReadConversation,
  inProgress = false,
}: AgentContextCardProps) {
  const [isExpanded, setIsExpanded] = useState(variant === 'full' && !collapsible);

  if (!hasContext(context)) return null;

  if (variant === 'inline') {
    const about = headlineOf(context);
    return (
      <span className={`inline-flex items-center gap-1.5 min-w-0 ${className}`}>
        <span aria-hidden className="text-ai shrink-0">{AI_GLYPH}</span>
        {context.department && <Chip className="capitalize shrink-0">{context.department}</Chip>}
        <UrgencyChip urgency={context.urgency} reason={context.urgency_reason} />
        {about && <span className="truncate text-ink" title={about}>{about}</span>}
      </span>
    );
  }

  if (variant === 'compact' && !collapsible) {
    return (
      <div className={`p-2.5 bg-canvas-raised border border-rule rounded-md ${className}`}>
        <CompactView context={context} />
      </div>
    );
  }

  if (collapsible) {
    // One line. Once a person has the call it is the hand-off: who passed
    // it on, to which team, and what it is about. While the AI still has
    // the call (`inProgress`) it is what the AI has gathered so far. The caller's name is in the page header already.
    // Anything else the AI collected opens underneath.
    const headline = headlineOf(context);
    const more = hasMoreThanHeadline(context);
    return (
      <div className={className}>
        <div className="flex items-center gap-x-2.5 gap-y-1 flex-wrap">
          <span className="inline-flex items-center gap-1.5 text-[12px] text-ink-muted">
            <span aria-hidden className="text-ai">{AI_GLYPH}</span>
            {inProgress ? 'So far' : `From ${formatAgentName(context.source_agent || context.escalated_from)}`}
          </span>
          {context.department && <Chip className="capitalize">{context.department}</Chip>}
          <UrgencyChip urgency={context.urgency} reason={context.urgency_reason} />
          {headline && <span className="text-[13.5px] font-medium text-ink">{headline}</span>}
          {onReadConversation && (
            <button
              type="button"
              onClick={onReadConversation}
              className="text-[12px] text-ink-muted underline underline-offset-2 decoration-rule-strong hover:text-ink"
            >
              Read the conversation
            </button>
          )}
          {more && (
            <button
              type="button"
              onClick={() => setIsExpanded(!isExpanded)}
              aria-expanded={isExpanded}
              className="inline-flex items-center gap-1 text-[12px] text-ink-muted hover:text-ink"
            >
              {isExpanded ? 'Less' : 'More'}
              {isExpanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
            </button>
          )}
          {headerExtra && <span className="shrink-0 empty:hidden">{headerExtra}</span>}
        </div>
        {isExpanded && more && (
          <div className="mt-2.5 pl-3 border-l border-rule-strong">
            <FullView context={context} showHeader={false} brief />
          </div>
        )}
      </div>
    );
  }

  return (
    <div className={`p-3 bg-canvas-raised border border-rule rounded-md ${className}`}>
      <FullView context={context} />
    </div>
  );
}

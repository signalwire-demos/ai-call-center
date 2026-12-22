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
  variant?: 'compact' | 'full';
  collapsible?: boolean;
  className?: string;
  /** Something to sit in the collapsible header beside the toggle, with
   * room of its own (a link, a badge). */
  headerExtra?: ReactNode;
}

function formatAgentName(raw?: string): string {
  if (!raw) return 'AI Agent';
  return raw.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
}

/** Only an urgency the AI judged high gets a chip (color marks deviation,
 *  never decoration). 'medium' is the AI's "nothing stood out", which it says
 *  on nearly every call, and a priority number alone is the queue's default:
 *  showing either would flag every call. */
function UrgencyChip({ urgency, reason }: { urgency?: string; reason?: string }) {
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

function FullView({ context, showHeader = true }: { context: AgentCollectedData; showHeader?: boolean }) {
  const issueText = context.issue || context.issue_description || context.reason;

  const rows: { icon: React.ReactNode; label: string; value: string; highlight?: boolean }[] = [];

  if (context.customer_name) rows.push({ icon: <User className="w-3.5 h-3.5" />, label: 'Customer', value: context.customer_name });
  if (context.company) rows.push({ icon: <Building2 className="w-3.5 h-3.5" />, label: 'Company', value: context.company });
  if (context.account_number) rows.push({ icon: <Tag className="w-3.5 h-3.5" />, label: 'Account', value: context.account_number });
  // The collapsible header already shows the department as a chip.
  if (context.department && showHeader) rows.push({ icon: <Headphones className="w-3.5 h-3.5" />, label: 'Department', value: context.department });
  if (issueText) rows.push({ icon: <MessageSquare className="w-3.5 h-3.5" />, label: 'Issue', value: issueText, highlight: true });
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

      <div className="grid gap-1.5">
        {rows.map((row, idx) => (
          <div key={idx} className="flex items-start gap-2.5 text-[13px]">
            <span className="text-ink-dim mt-0.5">{row.icon}</span>
            <span className="text-ink-dim min-w-[88px] flex-shrink-0 text-[12px]">{row.label}</span>
            <span className={`${row.highlight ? 'text-ink font-medium' : 'text-ink-muted'}`}>
              {row.value}
            </span>
          </div>
        ))}
      </div>

      {context.ai_summary && (
        <p className="pt-2.5 border-t border-rule text-[12.5px] text-ink-muted leading-relaxed">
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
}: AgentContextCardProps) {
  const [isExpanded, setIsExpanded] = useState(variant === 'full');

  if (!hasContext(context)) return null;

  if (variant === 'compact' && !collapsible) {
    return (
      <div className={`p-2.5 bg-canvas-raised border border-rule rounded-md ${className}`}>
        <CompactView context={context} />
      </div>
    );
  }

  if (collapsible) {
    return (
      <div className={`bg-canvas-raised border border-rule rounded-md overflow-hidden ${className}`}>
        <div className="flex items-center">
        <button
          onClick={() => setIsExpanded(!isExpanded)}
          className="flex-1 min-w-0 flex items-center justify-between gap-2 px-3 py-2.5 hover:bg-canvas-hover transition-colors text-left"
        >
          <div className="flex items-center gap-2 flex-wrap">
            <AiLabel>Triage summary</AiLabel>
            <span className="text-[12px] text-ink-dim">
              from {formatAgentName(context.source_agent || context.escalated_from)}
            </span>
            {context.department && <Chip className="capitalize">{context.department}</Chip>}
            <UrgencyChip urgency={context.urgency} reason={context.urgency_reason} />
          </div>
          {isExpanded ? <ChevronUp className="w-3.5 h-3.5 text-ink-dim" /> : <ChevronDown className="w-3.5 h-3.5 text-ink-dim" />}
        </button>
        {headerExtra && <span className="shrink-0 empty:hidden pr-3">{headerExtra}</span>}
        </div>
        {isExpanded && (
          <div className="px-3 pb-3 border-t border-rule">
            <div className="pt-3">
              <FullView context={context} showHeader={false} />
            </div>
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

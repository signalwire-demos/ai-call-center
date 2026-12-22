// A call's AI summary as two lines for the call history: what the call was
// about (the headline) and one line of detail. Summaries are JSON from the
// AI agents, in a few shapes (the receptionist's reason/notes, the
// specialists' issue_summary/resolution...); a call that went through two
// AI sessions has the second appended after "\n\n[app_name]\n", which
// breaks plain JSON.parse; anything else is plain text.

const EMPTY = new Set(['', 'unknown', 'not specified', 'none', 'n/a', 'null']);
// Receptionist: reason/notes. Support and generic specialists:
// issue_summary/resolution. Outbound support: issue_discussed. Sales and
// outbound sales: products_discussed (a string or a list)/next_steps.
const HEADLINE_KEYS = ['reason', 'issue_summary', 'issue_discussed', 'issue', 'topic', 'purpose', 'summary', 'products_discussed'];
const DETAIL_KEYS = ['notes', 'resolution', 'recommendations_made', 'next_steps', 'post_mortem'];

function parseObject(text: string): Record<string, unknown> | null {
  try {
    const value = JSON.parse(text);
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

function pick(data: Record<string, unknown>, keys: string[]): string | undefined {
  for (const key of keys) {
    const raw = data[key];
    const value = Array.isArray(raw) ? raw.filter((item) => typeof item === 'string').join(', ') : raw;
    if (typeof value === 'string' && !EMPTY.has(value.trim().toLowerCase())) return value.trim();
  }
  return undefined;
}

const sentenceCase = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

export function summaryLines(
  summary?: string | null,
): { headline?: string; detail?: string; outcome?: string } {
  const text = (summary || '').trim();
  if (!text) return {};
  const data = parseObject(text) ?? parseObject(text.split(/\n\n\[/)[0]);
  if (data) {
    const headline = pick(data, HEADLINE_KEYS);
    const detail = pick(data, DETAIL_KEYS);
    return {
      headline: headline ? sentenceCase(headline) : undefined,
      detail: detail && detail !== headline ? sentenceCase(detail) : undefined,
      outcome: pick(data, ['outcome']),
    };
  }
  // Plain text: the first sentence leads.
  const match = text.match(/^(.{8,140}?[.!?])\s+([\s\S]+)$/);
  if (match) return { headline: match[1], detail: match[2] };
  return text.length <= 140 ? { headline: text } : { detail: text };
}

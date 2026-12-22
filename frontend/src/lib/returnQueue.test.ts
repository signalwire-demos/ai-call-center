import { describe, expect, it } from 'vitest';
import { returnQueueChoice } from './returnQueue';

const sales = { slug: 'sales', name: 'Sales' };
const support = { slug: 'support', name: 'Support' };

describe('returnQueueChoice', () => {
  it('leaves a call with a queue in it unless another is picked', () => {
    const targets = { agents: [], queues: [sales, support], current_queue: 'sales' };
    expect(returnQueueChoice(targets, '')).toEqual({ target: '', showPicker: true, needsChoice: false });
    expect(returnQueueChoice(targets, 'support').target).toBe('support');
  });

  it('shows no picker for a call in the only queue', () => {
    const targets = { agents: [], queues: [sales], current_queue: 'sales' };
    expect(returnQueueChoice(targets, '')).toEqual({ target: '', showPicker: false, needsChoice: false });
  });

  it('gives a call with no queue the only queue there is', () => {
    const targets = { agents: [], queues: [sales], current_queue: null };
    expect(returnQueueChoice(targets, '')).toEqual({ target: 'sales', showPicker: true, needsChoice: false });
  });

  it('asks which queue for a call with no queue when there are several', () => {
    const targets = { agents: [], queues: [sales, support], current_queue: null };
    expect(returnQueueChoice(targets, '')).toEqual({ target: '', showPicker: true, needsChoice: true });
    expect(returnQueueChoice(targets, 'support').needsChoice).toBe(false);
  });

  it('decides nothing before the targets have loaded', () => {
    expect(returnQueueChoice(null, '')).toEqual({ target: '', showPicker: false, needsChoice: false });
  });
});

"""The AI reports how urgent the caller is, and why; the backend ranks them.

The transfer tools give the AI criteria for urgency and ask for a reason the
agent sees; asked for "'high', 'medium', or 'low'" with nothing to go on, it
says 'medium' on nearly every call. The AI does not set the caller's
priority itself: the backend works out the place in line from the queue's
default (backend/app/services/call_priority.py).
"""
import os
import sys

import pytest

AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

main_agent = pytest.importorskip(
    'main_agent',
    reason='needs the signalwire SDK; runs in the agents image',
)


class _Triage(main_agent.CallCenterTriageAgent):
    def __init__(self):  # skip AgentBase construction
        self.queue_calls = []

    def _transfer_to_human_queue(self, **kwargs):
        self.queue_calls.append(kwargs)
        return 'QUEUE'


def _queued(args):
    triage = _Triage()
    # Why they are calling has been asked for already (_reason_first).
    main_agent.CallCenterTriageAgent._to_queue(
        triage, args, {'global_data': {'reason_asked': True}}, None, 'human')
    return triage.queue_calls[0]['context_data']


def test_the_hand_off_carries_the_urgency_and_why_but_no_priority():
    context = _queued({'department': 'billing', 'urgency': 'high',
                       'urgency_reason': 'charged twice today'})

    assert context['urgency'] == 'high'
    assert context['urgency_reason'] == 'charged twice today'
    assert 'priority' not in context


def test_no_urgency_given_is_medium():
    assert _queued({'department': 'billing'})['urgency'] == 'medium'


@pytest.mark.parametrize('tool', ['transfer_to_human', 'transfer_to_ai_specialist'])
def test_the_transfer_tools_say_what_counts_as_high_and_low(tool):
    params = getattr(main_agent.CallCenterTriageAgent, tool)._tool_params['parameters']

    assert 'down or broken right now' in params['urgency']['description']
    assert 'general question' in params['urgency']['description']
    assert 'urgency_reason' in params

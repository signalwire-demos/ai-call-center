"""Triage hands a caller on with three things: the team, their name if they
will give it, and why they are calling. Each is asked for at most once, and
never when it is already known.

A fixed list of intake questions cannot notice it has been answered: a
caller who asks for support and then explains "an order that was marked
delivered, but I never got it" would still be asked what is happening with
their order. So there is no list: the model says what the caller needs when
it routes or transfers them, and only when it cannot is the caller asked,
once (_reason_first).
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
import backend_link  # noqa: E402
import intake  # noqa: E402

from test_transfer_confirmation import _FakeTriage, _global_updates  # noqa: E402
from test_person_without_department import _Router  # noqa: E402


class _Triage(_FakeTriage):
    _intake_before_person = main_agent.CallCenterTriageAgent._intake_before_person


def _raw(*turns, **global_data):
    log = [{'role': 'assistant' if who == 'ai' else 'user', 'content': text} for who, text in turns]
    return {'call_log': log, 'global_data': {'call_db_id': 7, 'caller_language': 'en-US', **global_data}}


def _route(monkeypatch, raw, **args):
    monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: None)
    router = _Router()
    result = main_agent.CallCenterTriageAgent.route_to_department(
        router, {'department': 'support', 'product': '', 'problem': '', **args}, raw)
    return router, result


def _transfer(raw, **args):
    fake = _Triage()
    result = main_agent.CallCenterTriageAgent.transfer_to_human(
        fake, {'department': 'support', **args}, raw)
    return fake, result


def _changes(result):
    return [(key, action[key]) for action in result.action
            for key in ('change_context', 'change_step') if key in action]


GREETING = ('ai', 'Hello. This is Sam. Am I speaking with Nina Patel?')
WANTS_SUPPORT = ('caller', 'Hi, Sam. Could you please connect me to the support team?')
THE_REASON = ('caller', 'Help with an order that was marked delivered, but I never got it.')


# -- routing ------------------------------------------------------------------------

def test_a_caller_who_said_why_goes_straight_to_the_choice(monkeypatch):
    """Nothing is asked about what she has already said."""
    raw = _raw(GREETING, WANTS_SUPPORT, THE_REASON)
    router, result = _route(monkeypatch, raw, reason='order marked delivered but never received')

    assert router.queue_calls == []
    assert _changes(result) == [('change_context', 'support'), ('change_step', 'offer_transfer')]
    updates = _global_updates(result)
    assert updates['reason'] == 'order marked delivered but never received'
    assert updates['intake_given'] == {'issue_summary': 'order marked delivered but never received'}
    said = result.response.lower()
    assert 'do not ask for it again' in said and 'ask nothing else about it' in said


def test_the_models_own_words_for_the_reason_are_taken(monkeypatch):
    """Working out what a caller meant is the model's job. Held to their
    exact words, a caller who has said it would be asked again."""
    raw = _raw(GREETING, ('caller', "My earbuds won't hold a charge any more."))
    _, result = _route(monkeypatch, raw, reason='earbuds battery not charging')
    assert _changes(result)[-1] == ('change_step', 'offer_transfer')


def test_a_caller_who_only_named_the_team_is_asked_once(monkeypatch):
    raw = _raw(GREETING, WANTS_SUPPORT)
    router, result = _route(monkeypatch, raw, reason='wants to be connected to the support team')

    assert router.queue_calls == [] and _changes(result) == []
    assert _global_updates(result) == {'reason_asked': True}
    said = result.response
    assert 'What do you need help with today?' in said
    assert 'has ALREADY told you what they need, do not ask' in said
    assert 'Never ask this a second time' in said


def test_asked_once_they_go_on_without_it(monkeypatch):
    """They just want to be put through: fine."""
    raw = _raw(GREETING, WANTS_SUPPORT, ('ai', 'What do you need help with today?'),
               ('caller', 'Just put me through, please.'), reason_asked=True)
    _, result = _route(monkeypatch, raw, reason='')

    assert _changes(result) == [('change_context', 'support'), ('change_step', 'offer_transfer')]
    assert _global_updates(result)['intake_given'] == {}
    assert 'have been asked once' in result.response and 'Do not ask again' in result.response


def test_a_product_named_along_the_way_rides_with_the_reason(monkeypatch):
    raw = _raw(GREETING, ('caller', 'The wireless headphones I bought stopped charging.'))
    _, result = _route(monkeypatch, raw, reason='headphones stopped charging',
                       product='the wireless headphones')
    assert _global_updates(result)['intake_given'] == {
        'issue_summary': 'headphones stopped charging', 'product': 'the wireless headphones'}


@pytest.mark.parametrize('text, states', [
    ('an order that never arrived', True),
    ('charged twice for one order', True),
    ('pricing for the pro plan', True),
    ('wants to be connected to the support team', False),
    ('a billing question', False),
    ('a real person', False),
    ('needs help', False),
    ('help with a computer', True),                 # the machine is the subject
    ('the automated assistant', False),
    ('not stated yet', False),
    ('', False),
])
def test_what_counts_as_saying_why(text, states):
    queues = [{'slug': 'billing'}, {'slug': 'sales'}, {'slug': 'support'}]
    assert intake._states_a_need(text, queues) is states


def test_the_question_is_asked_in_the_callers_language(monkeypatch):
    raw = _raw(('caller', 'Soporte, por favor.'), caller_language='es-ES')
    _, result = _route(monkeypatch, raw, reason='')
    assert '¿Con qué necesita ayuda hoy?' in result.response


# -- a caller who asks for a person -------------------------------------------------

def test_a_person_request_with_the_reason_known_queues_at_once():
    raw = _raw(GREETING, THE_REASON, ('caller', 'Can I talk to a real person?'))
    fake, result = _transfer(raw, reason='order marked delivered but never received')
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['context_data']['reason'] == 'order marked delivered but never received'


def test_a_person_request_with_no_reason_is_asked_why_once():
    raw = _raw(GREETING, ('caller', 'Can I talk to a real person?'))
    fake, result = _transfer(raw, reason='wants a person')

    assert fake.queue_calls == []
    assert 'What do you need help with today?' in result.response
    updates = _global_updates(result)
    assert updates['reason_asked'] is True and updates['person_promised'] is True


@pytest.mark.parametrize('answer, reason', [
    ('My order never showed up.', 'order never arrived'),
    ('A real person, please.', ''),              # will not say: fine
])
def test_then_they_are_connected_whatever_they_answered(answer, reason):
    raw = _raw(GREETING, ('caller', 'Can I talk to a real person?'),
               ('ai', 'What do you need help with today?'), ('caller', answer),
               reason_asked=True, person_promised=True)
    fake, result = _transfer(raw, reason=reason)
    assert result == 'QUEUE' and fake.queue_calls[0]['evidence'] == 'PROMISED'


def test_a_person_request_routed_by_team_is_asked_why_once_too(monkeypatch):
    """Asked for a person, asked which team, said "Billing"."""
    request = 'A real person, please.'
    raw = _raw(GREETING, ('caller', request),
               ('ai', 'So I get you to the right team: is this about Billing, Sales or Support?'),
               ('caller', 'Billing.'), department_asked=True, person_request=request)
    router, result = _route(monkeypatch, raw, department='billing', reason='')
    assert router.queue_calls == []
    assert _global_updates(result) == {'reason_asked': True, 'person_promised': True,
                                       'department': 'billing', 'human_confirm_pending': False}

    turns = [(('ai' if e['role'] == 'assistant' else 'caller'), e['content']) for e in raw['call_log']]
    asked = _raw(*turns, ('ai', 'What do you need help with today?'), ('caller', 'I was charged twice.'),
                 department_asked=True, person_request=request, reason_asked=True,
                 person_promised=True, department='billing')
    router, result = _route(monkeypatch, asked, department='billing', reason='charged twice')
    assert result == 'QUEUE'
    assert router.queue_calls[0]['context_data']['reason'] == 'charged twice'

    # "No" to the reason question is not a no to the person they were promised.
    refused = _raw(*turns, ('ai', 'What do you need help with today?'), ('caller', 'No.'),
                   department_asked=True, person_request=request, reason_asked=True,
                   person_promised=True, department='billing')
    router, result = _route(monkeypatch, refused, department='billing', reason='')
    assert result == 'QUEUE' and router.queue_calls[0]['evidence'] == 'PROMISED'


def test_the_team_worked_out_for_a_promised_person_is_kept():
    raw = _raw(GREETING, ('caller', 'Can I talk to a real person in billing?'))
    fake, result = _transfer(raw, department='billing', reason='')
    assert _global_updates(result)['department'] == 'billing'


def test_sales_keeps_the_product_apart_from_the_reason(monkeypatch):
    raw = _raw(GREETING, ('caller', 'I want to compare monthly and annual pricing on the Pro plan.'))
    _, result = _route(monkeypatch, raw, department='sales',
                       reason='compare monthly and annual pricing', product='Pro plan')
    updates = _global_updates(result)
    assert updates['reason'] == 'compare monthly and annual pricing'
    assert updates['intake_given'] == {'interest': 'Pro plan'}


def test_the_summary_is_kept_over_a_fragment_of_a_quote(monkeypatch):
    raw = _raw(GREETING, THE_REASON)
    _, result = _route(monkeypatch, raw, reason='order marked delivered but never received',
                       problem='never got it')
    assert _global_updates(result)['reason'] == 'order marked delivered but never received'


def test_asked_why_once_whichever_way_it_was_asked(monkeypatch):
    """Asked by us, answered with only who they want: not asked again by
    the older need-unknown path."""
    raw = _raw(GREETING, WANTS_SUPPORT, ('ai', 'What do you need help with today?'),
               ('caller', 'Just the automated assistant, please.'), reason_asked=True)
    _, result = _route(monkeypatch, raw, reason='the automated assistant')
    assert 'NEED_UNKNOWN' not in result.response
    assert _changes(result)[-1] == ('change_step', 'offer_transfer')

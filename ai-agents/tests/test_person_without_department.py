"""A caller who asks for a person before naming a department.

A caller asked "billing, sales, or support?" may answer only "a real person,
please", as many times as they are asked. With route_to_department (which
needs a department) as the only way out of triage's first two steps, such a
caller loops, and then loops again in the department's intake.

So transfer_to_human is offered in those steps and works out the team: the
model's department if it names a live queue, otherwise one question, then
the queue that reads as general help. A request for a person that still
stands sends route_to_department to that queue instead of into intake.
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
import caller_speech  # noqa: E402

from test_transfer_confirmation import QUEUES, _FakeTriage, _global_updates  # noqa: E402

GREETING = 'Hello! This is Sam. May I have your name, please?'
ASKED_BY_MODEL = ('Can you tell me which area you need help with? '
                  'Is it billing, sales, or support?')
OUR_QUESTION = 'So I get you to the right team: is this about Billing, Sales or Support?'
REQUEST = 'A real person, please.'
OFFER = (
    'Would you like to speak with someone on our support team - that might '
    'mean a short wait - or would you like our automated assistant to start '
    'helping you right now?'
)


def _log(*turns, **global_data):
    """turns: ('ai', text) / ('caller', text). No department in global data
    unless given: the caller has not been routed."""
    log = [{'role': 'assistant' if who == 'ai' else 'user', 'content': text} for who, text in turns]
    return {'call_log': log, 'global_data': {'call_db_id': 270, **global_data}}


def _call(tool, raw, fake=None, **args):
    fake = fake or _FakeTriage()
    result = getattr(main_agent.CallCenterTriageAgent, tool)(fake, args, raw)
    return fake, result


# -- before any department ------------------------------------------------------

def test_a_request_with_no_department_is_asked_which_team_once():
    raw = _log(('ai', GREETING), ('caller', 'Hi. I have a prob'), ('ai', GREETING),
               ('caller', REQUEST))
    fake, result = _call('transfer_to_human', raw, department='')
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert isinstance(result, main_agent.FunctionResult)
    assert 'Billing, Sales or Support' in caller_speech.question_put(result)
    assert _global_updates(result) == {'department_asked': True, 'person_request': REQUEST}


def test_after_our_question_a_caller_naming_no_department_goes_to_general_help():
    """Not billing, which is first in display order: the queue that reads as
    general help (_pick_fallback_queue)."""
    raw = _log(('ai', GREETING), ('caller', REQUEST), ('ai', OUR_QUESTION), ('caller', REQUEST),
               department_asked=True, person_request=REQUEST)
    fake, result = _call('transfer_to_human', raw, department='')
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['department'] == 'support'
    assert fake.queue_calls[0]['evidence'] == 'CONFIRMED'


def test_a_department_answer_is_not_taken_for_a_new_question_about_a_person():
    """"Billing." names neither option. The request recorded when we asked
    decides; the caller is not asked whether they want a person."""
    raw = _log(('ai', GREETING), ('caller', REQUEST), ('ai', OUR_QUESTION), ('caller', 'Billing.'),
               department_asked=True, person_request=REQUEST)
    fake, result = _call('transfer_to_human', raw, department='billing')
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['department'] == 'billing'
    assert fake.queue_calls[0]['evidence'] == 'EARLIER_REQUEST'


def test_call_270_the_model_already_asked_so_we_do_not_ask_again():
    raw = _log(('ai', GREETING), ('caller', REQUEST), ('ai', ASKED_BY_MODEL),
               ('caller', 'I real person, please.'))
    fake, result = _call('transfer_to_human', raw, department='')
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['department'] == 'support'


@pytest.mark.parametrize('department, expected', [
    ('billing', 'billing'),
    ('Billing', 'billing'),
    ('technical support desk', 'support'),
])
def test_a_department_the_model_names_is_used_without_asking(department, expected):
    raw = _log(('ai', GREETING), ('caller', 'My bill is wrong, get me a person.'))
    fake, result = _call('transfer_to_human', raw, department=department)
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['department'] == expected


def test_a_department_that_is_not_a_queue_is_asked_about():
    raw = _log(('ai', GREETING), ('caller', REQUEST))
    fake, result = _call('transfer_to_human', raw, department='ventas')
    assert fake.queue_calls == []
    assert 'Billing, Sales or Support' in caller_speech.question_put(result)


def test_a_floor_with_one_queue_needs_no_question():
    fake = _FakeTriage(queues=[QUEUES[2]])
    raw = _log(('ai', GREETING), ('caller', REQUEST))
    fake, result = _call('transfer_to_human', raw, fake=fake, department='')
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['department'] == 'support'


def test_a_recorded_request_the_caller_took_back_is_asked_about():
    raw = _log(('ai', GREETING), ('caller', REQUEST), ('ai', OUR_QUESTION),
               ('caller', 'Actually the assistant is fine.'),
               department_asked=True, person_request=REQUEST)
    fake, result = _call('transfer_to_human', raw, department='support')
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'say yes for a person' in caller_speech.question_put(result).lower()


def test_a_model_citation_is_recorded_when_the_latest_turn_names_nobody():
    raw = _log(('ai', GREETING), ('caller', REQUEST), ('ai', 'Sure, one moment.'), ('caller', 'Sure.'))
    fake, result = _call('transfer_to_human', raw, department='', caller_words='a real person')
    assert _global_updates(result) == {'department_asked': True, 'person_request': 'a real person'}


def test_the_department_question_is_seen_only_when_it_names_two_departments():
    assert main_agent._department_was_asked(_log(('ai', ASKED_BY_MODEL)), QUEUES)
    assert main_agent._department_was_asked(_log(('ai', OUR_QUESTION)), QUEUES)
    assert not main_agent._department_was_asked(
        _log(('ai', 'Is this about your billing?')), QUEUES)
    assert not main_agent._department_was_asked(
        _log(('ai', 'I can connect you to billing or support.')), QUEUES)
    assert not main_agent._department_was_asked(_log(('caller', ASKED_BY_MODEL)), QUEUES)


# -- inside a department flow: the model's department stands, an empty one is the flow's --

def test_inside_a_department_flow_the_model_department_stands():
    raw = _log(('ai', OFFER), ('caller', 'A person please'), department='support')
    fake, result = _call('transfer_to_human', raw, department='support')
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['department'] == 'support'


def test_an_empty_department_inside_a_flow_is_the_flow_department():
    raw = _log(('ai', OFFER), ('caller', 'The assistant, please.'), department='support')
    fake, result = _call('transfer_to_ai_specialist', raw, department='')
    assert result == 'AI'
    assert fake.ai_args[0]['department'] == 'support'


# -- route_to_department ----------------------------------------------------------

class _Router(main_agent.CallCenterAgent):
    def __init__(self):  # skip AgentBase construction
        self._queue_ai_map = {'sales': '/sales-ai', 'support': '/support-ai', 'billing': '/support-ai'}
        self.queue_calls = []

    def _require_caller_language(self, raw_data):
        return None

    def _transfer_to_human_queue(self, **kwargs):
        self.queue_calls.append(kwargs)
        return 'QUEUE'


def _route(monkeypatch, raw, **args):
    monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: None)
    router = _Router()
    result = main_agent.CallCenterTriageAgent.route_to_department(router, args, raw)
    return router, result


def test_routing_a_caller_who_asked_for_a_person_queues_them_instead_of_intake(monkeypatch):
    raw = _log(('ai', ASKED_BY_MODEL), ('caller', REQUEST), caller_language='en-US',
               reason_asked=True)
    router, result = _route(monkeypatch, raw, department='support', reason='wants a person',
                            caller_words=REQUEST)
    assert result == 'QUEUE'
    call = router.queue_calls[0]
    assert call['department'] == 'support'
    assert call['tool_name'] == 'route_to_department'
    assert call['evidence'] == 'EARLIER_REQUEST'


def test_routing_after_our_question_uses_the_recorded_request(monkeypatch):
    raw = _log(('ai', GREETING), ('caller', REQUEST), ('ai', OUR_QUESTION), ('caller', 'Billing.'),
               department_asked=True, person_request=REQUEST)
    router, result = _route(monkeypatch, raw, department='billing', reason='a charge')
    assert result == 'QUEUE'
    assert router.queue_calls[0]['department'] == 'billing'


def test_an_open_yes_no_question_decides_over_an_earlier_request(monkeypatch):
    """A caller who asked for a person and then answered "No." to our
    yes/no question does not want one; _connect_caller reads it that way,
    and so must the shortcut."""
    asked = caller_speech.CONFIRM_QUESTION
    raw = _log(('caller', REQUEST), ('ai', asked), ('caller', 'No.'), reason_asked=True,
               human_confirm_pending=True, human_confirm_attempts=1, person_request=REQUEST)
    router, result = _route(monkeypatch, raw, department='support', reason='help',
                            caller_words=REQUEST)
    assert router.queue_calls == []
    assert 'ROUTED to support' in str(caller_speech.question_put(result))
    # Answered, so closed: left open, the next reply in the department flow
    # would be read as its answer.
    assert _global_updates(result)['human_confirm_pending'] is False

    # An answer we cannot read (a garbled "A real a") leaves the earlier
    # request standing, as in _connect_caller.
    raw = _log(('caller', REQUEST), ('ai', asked), ('caller', 'A real a'), reason_asked=True,
               human_confirm_pending=True, human_confirm_attempts=1)
    router, result = _route(monkeypatch, raw, department='support', reason='help',
                            caller_words=REQUEST)
    assert result == 'QUEUE'
    assert router.queue_calls[0]['evidence'] == 'EARLIER_REQUEST'

    raw = _log(('caller', REQUEST), ('ai', asked), ('caller', 'Yes, please.'), reason_asked=True,
               human_confirm_pending=True, human_confirm_attempts=1)
    router, result = _route(monkeypatch, raw, department='support', reason='help')
    assert result == 'QUEUE'
    assert router.queue_calls[0]['evidence'] == 'CONFIRMED_BY_ANSWER'


def test_a_request_declined_before_routing_stays_declined_in_the_department_flow(monkeypatch):
    """Routing closes our yes/no; it must keep its answer. Later, the choice
    answered without naming an option must not revive the request the
    caller declined, whether the model cites it or not."""
    asked = caller_speech.CONFIRM_QUESTION
    before = (('caller', REQUEST), ('ai', asked), ('caller', 'No.'))
    raw = _log(*before, human_confirm_pending=True, human_confirm_attempts=1, person_request=REQUEST,
               reason_asked=True)
    router, result = _route(monkeypatch, raw, department='support', reason='help', caller_words=REQUEST)
    routed = _global_updates(result)
    assert routed['person_request'] == '' and routed['person_declined_after'] == 2

    later = _log(*before, ('ai', OFFER), ('caller', 'Sure.'), **{**raw['global_data'], **routed})
    for tool in ('transfer_to_ai_specialist', 'transfer_to_human'):
        fake, result = _call(tool, later, department='support', caller_words=REQUEST)
        assert fake.queue_calls == [], tool
        assert fake.ai_calls == ['CONFIRM_UNRESOLVED'], tool

    # A request made after the "no" still counts.
    again = _log(*before, ('caller', 'Actually, a real person please.'), ('ai', OFFER), ('caller', 'Sure.'),
                 **{**raw['global_data'], **routed})
    fake, result = _call('transfer_to_human', again, department='support',
                         caller_words='a real person please')
    assert result == 'QUEUE'


def test_the_shortcut_keeps_a_known_name_and_never_sends_an_empty_one(monkeypatch):
    raw = _log(('caller', REQUEST), reason_asked=True)
    router, _ = _route(monkeypatch, raw, department='support', reason='help',
                       caller_words=REQUEST, customer_name='Dana')
    assert router.queue_calls[0]['context_data']['customer_name'] == 'Dana'

    raw = _log(('caller', REQUEST), customer_name='Dana Lee', reason_asked=True)
    router, _ = _route(monkeypatch, raw, department='support', reason='help', caller_words=REQUEST)
    assert router.queue_calls[0]['context_data']['customer_name'] == 'Dana Lee'

    raw = _log(('caller', REQUEST), reason_asked=True)
    router, _ = _route(monkeypatch, raw, department='support', reason='help', caller_words=REQUEST)
    assert 'customer_name' not in router.queue_calls[0]['context_data']


@pytest.mark.parametrize('turns, cited', [
    # No request at all.
    ((('caller', 'My thermostat will not connect.'),), ''),
    # A quote the transcript does not bear out.
    ((('caller', 'My thermostat will not connect.'),), REQUEST),
    # A request the caller has since taken back.
    ((('caller', REQUEST), ('caller', 'Actually the assistant is fine.')), REQUEST),
])
def test_routing_without_a_standing_request_enters_intake(monkeypatch, turns, cited):
    raw = _log(*turns, caller_language='en-US')
    router, result = _route(monkeypatch, raw, department='support', reason='thermostat',
                            caller_words=cited)
    assert router.queue_calls == []
    assert 'ROUTED to support' in str(caller_speech.question_put(result))


# -- what the model is offered ------------------------------------------------------

def _steps(agent):
    contexts = agent._contexts_builder.to_dict()
    return {step['name']: step for step in contexts['default']['steps']}


def test_triage_offers_transfer_to_human_before_a_department_is_chosen():
    agent = main_agent.CallCenterTriageAgent()
    main_agent.configure_triage_queues(agent, QUEUES)
    steps = _steps(agent)
    for name in ('greeting', 'route_department'):
        assert 'transfer_to_human' in steps[name]['functions'], name
        assert 'route_to_department' in steps[name]['functions'], name


def test_transfer_to_human_department_names_no_example_slugs():
    params = main_agent.CallCenterTriageAgent.transfer_to_human._tool_params['parameters']
    desc = params['department']['description'].lower()
    for slug in ("'sales'", "'support'", "'billing'"):
        assert slug not in desc
    assert 'leave it empty' in desc

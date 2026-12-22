"""A caller whose first answer names who they want, not what they need.

Asked how we can help, a caller may answer "El asistente automático, por
favor.", and the model then routes with that as the reason
(route_to_department('support', reason='asistente automático')), so the
specialist asks about "your problem with the automated assistant". The
helper's name is never the reason: route_to_department asks once what the
call is about, and after that (or when the caller asked for a person)
routes with no reason rather than that one.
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
import caller_speech  # noqa: E402

from test_person_without_department import REQUEST, _call, _log, _route  # noqa: E402
from test_transfer_confirmation import _global_updates  # noqa: E402

HOW_CAN_I_HELP = '¿En qué puedo ayudarle hoy?'
ASSISTANT_PLEASE = 'El asistente automático, por favor.'


@pytest.mark.parametrize('text', [
    'El asistente automático, por favor.',
    'asistente automático',
    'the automated assistant please',
    "I'd like to talk to the AI",
    'a real person',
    'una persona por favor',
    "je voudrais parler à quelqu'un",
    'caller wants the assistant',
    'needs a person',
    # The model's own paraphrases.
    'Solicita usar el asistente automático',
    'Solicita hablar con un asistente automático',
    'Requests to use the AI assistant',
    "souhaite utiliser l'assistant",
    # The assistant's full name.
    'La inteligencia artificial, por favor',
    'the artificial intelligence assistant please',
    "l'intelligence artificielle, s'il vous plaît",
])
def test_a_request_that_names_only_a_helper(text):
    assert main_agent._names_only_a_helper(text)


@pytest.mark.parametrize('text', [
    '',
    'my order has not arrived',
    'price of the most popular product',
    'billing question for the assistant',
    'help with my account',
    'assistance with a refund',
    'quiero hablar de una factura',
    # Machines a caller needs help with are a need, not a helper.
    'I need help using a computer',
    'help using AI',
    'my robot vacuum will not charge',
    'ayuda con mi computadora',
    'my computer keeps crashing',
    'help using artificial intelligence',
    'artificial grass delivery',
])
def test_a_request_with_a_need_in_it(text):
    assert not main_agent._names_only_a_helper(text)


def _not_routed(result):
    actions = str(getattr(result, 'action', ''))
    return 'change_context' not in actions and 'ROUTED' not in str(result.response)


def test_call_260_the_helper_is_not_routed_as_the_need(monkeypatch):
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', ASSISTANT_PLEASE), caller_language='es-ES')
    router, result = _route(monkeypatch, raw, department='support', reason='asistente automático')
    assert router.queue_calls == []
    assert str(result.response).startswith('NEED_UNKNOWN')
    assert _not_routed(result)
    assert _global_updates(result) == {'need_asked': True}


def test_asked_once_then_routed_without_the_helper_as_the_reason(monkeypatch):
    """A caller who still doesn't say is not asked again; the department
    flow gets no reason rather than the helper's name."""
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', ASSISTANT_PLEASE),
               ('ai', '¿De qué se trata su llamada?'), ('caller', 'El asistente, por favor.'),
               caller_language='es-ES', need_asked=True)
    router, result = _route(monkeypatch, raw, department='support', reason='asistente')
    assert router.queue_calls == []
    assert 'ROUTED to support' in str(result.response)
    assert 'not stated yet' in str(result.response)
    assert _global_updates(result)['reason'] == ''


def test_a_stated_need_routes_at_once(monkeypatch):
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', 'Mi pedido no ha llegado.'), caller_language='es-ES')
    router, result = _route(monkeypatch, raw, department='support', reason='pedido no ha llegado')
    assert 'ROUTED to support' in str(result.response)
    assert _global_updates(result)['reason'] == 'pedido no ha llegado'


def test_a_caller_who_asked_for_a_person_is_queued_without_being_asked(monkeypatch):
    """The person path still works out the team; the helper's name just
    doesn't ride along as the reason."""
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', REQUEST), caller_language='en-US',
               reason_asked=True)
    router, result = _route(monkeypatch, raw, department='support', reason='a real person',
                            caller_words=REQUEST)
    assert result == 'QUEUE'
    assert router.queue_calls[0]['context_data']['reason'] == ''


def test_a_no_to_a_person_is_kept_while_the_need_is_asked(monkeypatch):
    """Their "no" to our yes/no question has been read; asking what the call is
    about must keep it and close the question, or their next words would be
    taken for its answer."""
    asked = caller_speech.CONFIRM_QUESTION
    raw = _log(('caller', REQUEST), ('ai', asked), ('caller', 'No, the assistant.'),
               human_confirm_pending=True, human_confirm_attempts=1, person_request=REQUEST)
    router, result = _route(monkeypatch, raw, department='support', reason='the assistant')
    assert router.queue_calls == []
    assert str(result.response).startswith('NEED_UNKNOWN')
    assert _global_updates(result) == {
        'need_asked': True, 'person_request': '', 'person_declined_after': 2,
        'human_confirm_pending': False,
    }


# -- the connect tools before a department ------------------------------------------

def test_call_297_asking_for_the_assistant_is_not_run_as_a_request_for_a_person():
    """Before any department the model may call transfer_to_human for "the
    automated assistant, please". The caller is not asked which team, then
    whether to wait for a person: they are asked what the call is about."""
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', ASSISTANT_PLEASE), caller_language='es-ES')
    for tool in ('transfer_to_human', 'transfer_to_ai_specialist'):
        fake, result = _call(tool, raw, department='', caller_words=ASSISTANT_PLEASE)
        assert fake.queue_calls == [] and fake.ai_calls == [], tool
        assert str(result.response).startswith('NEED_UNKNOWN'), tool
        assert 'Billing, Sales or Support' not in str(result.response), tool
        assert _global_updates(result) == {'need_asked': True}, tool


def test_asked_once_the_connect_tools_go_on_as_before():
    """No loop: once asked, the caller's next "the assistant" takes the
    usual path (which team, asked once)."""
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', ASSISTANT_PLEASE),
               ('ai', '¿De qué se trata su llamada?'), ('caller', ASSISTANT_PLEASE),
               caller_language='es-ES', need_asked=True)
    fake, result = _call('transfer_to_human', raw, department='')
    assert not str(result.response).startswith('NEED_UNKNOWN')
    assert 'Billing, Sales or Support' in str(result.response)


def test_a_request_for_a_person_or_a_stated_need_is_untouched():
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', REQUEST), caller_language='en-US')
    fake, result = _call('transfer_to_human', raw, department='')
    assert not str(result.response).startswith('NEED_UNKNOWN')

    # Naming the machine inside a need ("my computer keeps crashing") asks for nobody.
    raw = _log(('ai', HOW_CAN_I_HELP), ('caller', 'My computer keeps crashing.'), caller_language='en-US')
    fake, result = _call('transfer_to_human', raw, department='')
    assert not str(result.response).startswith('NEED_UNKNOWN')

    # Inside a department flow the offer's answer takes its usual path.
    raw = _log(('caller', ASSISTANT_PLEASE), caller_language='es-ES', routed_department='sales')
    fake, result = _call('transfer_to_ai_specialist', raw, department='sales')
    assert not str(getattr(result, 'response', result)).startswith('NEED_UNKNOWN')


def test_call_298_asking_for_the_assistant_during_intake_reaches_it():
    """In the department flow, before the choice is put, the caller says
    only "the automated assistant, please" and the model calls
    transfer_to_human: the words choose, so no "wait for a person?"."""
    raw = _log(('ai', '¿Eres cliente con nosotros?'), ('caller', ASSISTANT_PLEASE),
               caller_language='es-ES', routed_department='sales', department='sales')
    for tool in ('transfer_to_human', 'transfer_to_ai_specialist'):
        fake, result = _call(tool, raw, department='sales')
        assert result == 'AI', tool
        assert fake.ai_calls == ['NAMED_ASSISTANT'] and fake.queue_calls == [], tool


def test_help_using_a_machine_during_intake_chooses_nothing():
    """"I need help using a computer" names only filler and an AI term, so a
    word list would read it as choosing the assistant. It is the need."""
    raw = _log(('ai', 'In one sentence, what is going on?'), ('caller', 'I need help using a computer.'),
               caller_language='en-US', routed_department='support', department='support')
    fake, result = _call('transfer_to_human', raw, department='support')
    assert fake.ai_calls == []


def test_help_using_a_machine_is_kept_as_the_reason(monkeypatch):
    raw = _log(('ai', 'How can I help?'), ('caller', 'I need help using a computer.'), caller_language='en-US')
    router, result = _route(monkeypatch, raw, department='support', reason='I need help using a computer')
    assert 'ROUTED to support' in str(result.response)
    assert _global_updates(result)['reason'] == 'I need help using a computer'


def test_the_assistants_full_name_during_intake_chooses_it():
    raw = _log(('ai', '¿Eres cliente con nosotros?'), ('caller', 'La inteligencia artificial, por favor.'),
               caller_language='es-ES', routed_department='sales', department='sales')
    fake, result = _call('transfer_to_human', raw, department='sales')
    assert fake.ai_calls == ['NAMED_ASSISTANT'] and fake.queue_calls == []

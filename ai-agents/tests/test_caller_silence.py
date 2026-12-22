"""A caller's silence chooses nothing and moves nobody.

When a caller says nothing, the platform prompts the model after the wait
("The user has not responded..."), and the model may answer with a tool
call: a transfer, with no reply for the router to read. Taking the model's
word there would transfer the caller on their own silence.

A silent caller is asked whether they are still there, twice, and then told
goodbye and hung up on (caller_silent, _silence_step). A transfer called
with our question unanswered gets the same, after one "Take your time".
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

from test_transfer_confirmation import OFFER, _FakeTriage  # noqa: E402

@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Each look at the time is ten seconds on: every tool call in these
    tests comes a fresh attention timeout after the last, unless a test
    holds the clock still."""
    now = {'t': 1_000_000.0, 'step': 10.0}

    def tick():
        now['t'] += now['step']
        return now['t']
    monkeypatch.setattr(main_agent.time, 'time', tick)
    return now


REASON = {'role': 'user', 'content': 'I want to know how long delivery takes'}
PUT = {'role': 'assistant', 'content': OFFER}


def _raw(log, **global_data):
    return {'call_log': list(log), 'global_data': {'call_db_id': 7, **global_data}}


def _updates(result):
    merged = {}
    for action in result.action:
        merged.update(action.get('set_global_data') or {})
    return merged


def _hangs_up(result):
    return any('hangup' in action for action in result.action)


def _transfer(tool, raw):
    fake = _FakeTriage()
    result = getattr(main_agent.CallCenterTriageAgent, tool)(
        fake, {'department': 'sales', 'reason': 'delivery times'}, raw)
    return fake, result


@pytest.mark.parametrize('tool', ['transfer_to_ai_specialist', 'transfer_to_human'])
def test_a_transfer_called_on_silence_after_the_choice_moves_nobody(tool):
    fake, result = _transfer(tool, _raw([REASON, PUT]))
    assert fake.ai_calls == [] and fake.queue_calls == []
    assert 'Take your time.' in caller_speech.question_put(result) and not _hangs_up(result)


def test_a_check_in_does_not_count_as_the_callers_answer():
    """The model's own "are you still there?" after the choice leaves the
    choice unanswered."""
    log = [REASON, PUT, {'role': 'assistant', 'content': 'Are you still there?'}]
    fake, result = _transfer('transfer_to_ai_specialist', _raw(log))
    assert fake.ai_calls == [] and fake.queue_calls == []


def test_silence_after_our_own_yes_or_no_question_moves_nobody():
    """The caller's last words came before the question; they are not its
    answer."""
    log = [{'role': 'user', 'content': 'Yes, a person would be great, or the assistant'},
           {'role': 'assistant', 'content': caller_speech.CONFIRM_QUESTION}]
    fake, result = _transfer('transfer_to_human', _raw(log, human_confirm_pending=True))
    assert fake.ai_calls == [] and fake.queue_calls == []


def test_an_answer_followed_by_a_filler_is_still_an_answer():
    log = [REASON, PUT, {'role': 'user', 'content': 'The assistant is fine'},
           {'role': 'assistant', 'content': 'One moment.'}]
    fake, result = _transfer('transfer_to_ai_specialist', _raw(log))
    assert result == 'AI' and fake.ai_calls == ['NAMED_ASSISTANT']


def test_repeated_transfers_on_silence_end_in_a_goodbye_not_a_transfer():
    fake = _FakeTriage()
    data, said = {}, []
    for _ in range(4):
        result = main_agent.CallCenterTriageAgent.transfer_to_ai_specialist(
            fake, {'department': 'sales'}, _raw([REASON, PUT], **data))
        said.append(caller_speech.question_put(result))
        data.update(_updates(result))
        if _hangs_up(result):
            break
    assert fake.ai_calls == [] and fake.queue_calls == []
    assert 'Take your time.' in said[0]
    assert 'Are you still there?' in said[1] and 'Are you still there?' in said[2]
    assert 'Goodbye' in said[3] and _hangs_up(result)


def test_two_check_ins_then_goodbye_and_hangup():
    log = [REASON, PUT]
    first = main_agent._silence_step(_raw(log))
    assert 'Are you still there?' in caller_speech.question_put(first) and not _hangs_up(first)
    second = main_agent._silence_step(_raw(log, **_updates(first)))
    assert "I can't hear you" in caller_speech.question_put(second) and not _hangs_up(second)
    third = main_agent._silence_step(_raw(log, **_updates(second)))
    assert 'Goodbye' in caller_speech.question_put(third) and _hangs_up(third)
    assert third.post_process is True   # the goodbye is spoken before the hangup


def test_a_caller_who_answers_a_check_in_starts_again_from_none():
    log = [REASON, PUT]
    first = main_agent._silence_step(_raw(log))
    second = main_agent._silence_step(_raw(log, **_updates(first)))
    later = log + [{'role': 'user', 'content': 'Sorry, yes, I am here'},
                   {'role': 'assistant', 'content': 'No problem. Person or assistant?'}]
    again = main_agent._silence_step(_raw(later, **_updates(second)))
    assert 'Are you still there?' in caller_speech.question_put(again) and not _hangs_up(again)
    assert _updates(again)['silence']['checks'] == 1


def test_the_check_in_and_goodbye_are_in_the_callers_language():
    log = [REASON, PUT]
    first = main_agent._silence_step(_raw(log, caller_language='es-ES'))
    assert '¿Sigue ahí?' in caller_speech.question_put(first)
    data = {'caller_language': 'es-ES', 'silence': {'spoken': 1, 'checks': 2}}
    assert 'Adiós' in main_agent._silence_step(_raw(log, **data)).response


def test_every_agent_has_the_tool_and_the_platform_prompt_points_at_it():
    # The six agents the server registers.
    for cls in (main_agent.CallCenterTriageAgent, main_agent.SalesAISpecialist,
                main_agent.SupportAISpecialist, main_agent.GenericAISpecialist,
                main_agent.OutboundSalesAgent, main_agent.OutboundSupportAgent):
        agent = cls()
        assert 'caller_silent' in agent._tool_registry._swaig_functions, cls.__name__
        params = agent._params
        assert params['attention_timeout'] == main_agent.ATTENTION_TIMEOUT_MS, cls.__name__
        assert 'caller_silent' in params['attention_timeout_prompt'], cls.__name__
        assert params['swaig_post_conversation'] is True, cls.__name__


def test_a_tool_called_between_check_ins_is_the_next_check_in_not_an_action():
    """After two check-ins the model may call route_to_department; the absent
    caller must not be routed and offered the choice before the goodbye."""
    log = [REASON, {'role': 'assistant', 'content': 'Is this about delivery times?'},
           {'role': 'assistant', 'content': 'Are you still there?'}]
    data = {'silence': {'spoken': 1, 'checks': 2}}
    fake = _FakeTriage()
    result = main_agent.CallCenterTriageAgent.route_to_department(
        fake, {'department': 'sales', 'reason': 'delivery times'}, _raw(log, **data))
    assert 'Goodbye' in caller_speech.question_put(result) and _hangs_up(result)
    fake, result = _transfer('transfer_to_human', _raw(log, silence={'spoken': 1, 'checks': 1}))
    assert fake.queue_calls == [] and "I can't hear you" in caller_speech.question_put(result)


def test_a_caller_who_spoke_since_the_check_in_is_routed_as_usual():
    log = [REASON, PUT, {'role': 'assistant', 'content': 'Are you still there?'},
           {'role': 'user', 'content': 'Yes, a person please'}]
    fake, result = _transfer('transfer_to_human', _raw(log, silence={'spoken': 1, 'checks': 1}))
    assert result == 'QUEUE'


def test_a_tool_called_again_at_once_does_not_use_up_a_check_in(clock):
    """Check-ins are spent by silences, not by tool calls: a model that
    calls the transfer three times in a second has not waited three times."""
    clock['step'] = 0.0
    fake = _FakeTriage()
    data = {}
    for _ in range(5):
        result = main_agent.CallCenterTriageAgent.transfer_to_ai_specialist(
            fake, {'department': 'sales'}, _raw([REASON, PUT], **data))
        data.update(_updates(result))
        assert not _hangs_up(result)
    assert fake.ai_calls == [] and data['silence']['checks'] == 0


def test_silence_after_our_question_is_seen_without_a_question_mark():
    """The re-ask is an instruction, not a question, and a transcript can
    drop the mark: where the caller's words stood when we asked decides."""
    log = [{'role': 'user', 'content': 'Yes please'},
           {'role': 'assistant', 'content': 'Say person, or say assistant.'}]
    fake, result = _transfer('transfer_to_human', _raw(
        log, human_confirm_pending=True, human_confirm_spoken=1))
    assert fake.queue_calls == [] and fake.ai_calls == []
    offer = PUT['content'].rstrip('?')
    fake, result = _transfer('transfer_to_ai_specialist', _raw(
        [REASON, {'role': 'assistant', 'content': offer}]))
    assert fake.queue_calls == [] and fake.ai_calls == []


def test_yes_to_are_you_still_there_is_not_an_answer_to_the_choice():
    log = [REASON, PUT, {'role': 'assistant', 'content': 'Are you still there?'},
           {'role': 'user', 'content': 'Yes'}]
    fake, result = _transfer('transfer_to_ai_specialist', _raw(
        log, silence={'spoken': 1, 'checks': 1}))
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'Say yes for a person' in caller_speech.question_put(result)
    assert _updates(result)['human_confirm_pending'] is True


def test_routing_waits_while_our_question_is_unanswered():
    log = [{'role': 'user', 'content': 'Yes, billing'},
           {'role': 'assistant', 'content': caller_speech.CONFIRM_QUESTION}]
    result = main_agent.CallCenterTriageAgent.route_to_department(
        _FakeTriage(), {'department': 'billing'}, _raw(
            log, human_confirm_pending=True, human_confirm_spoken=1))
    assert 'Take your time.' in caller_speech.question_put(result)


def test_a_specialists_hand_off_between_check_ins_is_the_next_check_in():
    log = [REASON, {'role': 'assistant', 'content': 'Are you still there?'}]
    result = main_agent.CallCenterAgent._transfer_to_human_queue(
        object(), department='sales', spoken_response='Connecting you.',
        context_data={}, raw_data=_raw(log, silence={'spoken': 1, 'checks': 1}),
        tool_name='escalate_to_human')
    assert "I can't hear you" in caller_speech.question_put(result)

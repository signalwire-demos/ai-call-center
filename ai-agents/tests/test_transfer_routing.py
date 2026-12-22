"""Where a caller leaving triage goes: _connect_caller.

A caller who asked for a real person at the start may answer the later
either/or offer with just "Yeah.", which names no option. Reading only that
turn, a router would override the model's transfer_to_human and send them to
the assistant.

Both transfer tools go through one router, so the caller's words decide and
the tool the model picked only fills what they leave open. An earlier
request the model quotes counts once the transcript confirms it; an answer
to the choice that names nobody gets a person, the default for a caller we
cannot read; a question back or a correction gets a yes/no question whose
answer can be read.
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

from test_transfer_confirmation import _FakeTriage, _global_updates  # noqa: E402

OFFER = (
    'Would you like to speak with someone on our support team - that might '
    'mean a short wait - or would you like our automated assistant to start '
    'helping you right now?'
)
OPENING = "Hello. I hi, Sam. I'm looking to talk to a real person about an issue I'm having with my headphones."
PROBLEM = "I have wireless over ear headphones, but I'm experiencing a crackling sound in the left ear cup."


def _log(*turns, pending=None):
    """turns: ('ai', text) / ('caller', text)."""
    log = [{'role': 'assistant' if who == 'ai' else 'user', 'content': text} for who, text in turns]
    global_data = {'call_db_id': 7, 'department': 'support', 'caller_language': 'en-US'}
    if pending is not None:
        global_data.update(human_confirm_pending=True, human_confirm_attempts=pending)
    return {'call_log': log, 'global_data': global_data}


def _call(tool, raw, **args):
    fake = _FakeTriage()
    method = getattr(main_agent.CallCenterTriageAgent, tool)
    result = method(fake, {'department': 'support', 'reason': 'crackling', **args}, raw)
    return fake, result


def _asked(result):
    assert isinstance(result, main_agent.FunctionResult), result
    return caller_speech.question_put(result).lower()


# -- an earlier request, cited and checked ----------------------------------------

def test_an_earlier_request_the_model_quotes_is_honoured():
    raw = _log(('ai', 'Hello. This is Sam.'), ('caller', OPENING),
               ('ai', 'Can you tell me the model?'), ('caller', "I'm not sure about the model right now."),
               ('caller', PROBLEM))
    fake, result = _call('transfer_to_human', raw, caller_words="I'm looking to talk to a real person")
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['evidence'] == 'EARLIER_REQUEST'


def test_without_the_quote_the_models_reading_stands():
    raw = _log(('caller', OPENING), ('ai', 'What is the problem?'), ('caller', PROBLEM))
    fake, result = _call('transfer_to_human', raw)
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['evidence'] == 'MODEL_READ'


# -- a request in words we don't list is not asked to be confirmed ----------------

@pytest.mark.parametrize('said', [
    'I need to speak with support, please.',     # no word on our list
    'Put me through to the billing team',
    'My computer keeps crashing, get me somebody who can fix it',
    'Necesito hablar con soporte, por favor',
    'Could you put me in the support queue?',
    'Could you connect me, please?',
    'Could you put me in the technical support queue?',
    'Pongame con soporte, por favor',
    'Je voudrais parler au service client',
])
def test_a_request_in_words_we_do_not_list_is_not_asked_about(said):
    raw = _log(('ai', 'Which product or service is this about?'), ('caller', said))
    fake, result = _call('transfer_to_human', raw)
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['fell_through'] is False


@pytest.mark.parametrize('earlier', [
    "I don't need a real person, just the hours.",   # against a person
    'Actually the assistant is fine.',               # for the assistant
])
def test_a_caller_who_spoke_for_the_assistant_is_still_asked(earlier):
    raw = _log(('caller', earlier), ('ai', 'Sure.'), ('caller', 'I need to speak with support, please.'))
    fake, result = _call('transfer_to_human', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'wait for a person' in _asked(result)
    assert _global_updates(result) == {'human_confirm_pending': True, 'human_confirm_attempts': 1}


@pytest.mark.parametrize('cited', [
    'I want to talk to a manager right now',   # never said
    'real person',                              # said, but in a turn that rejects it
])
def test_a_quote_the_transcript_does_not_back_up_does_not_count(cited):
    raw = _log(('caller', "I don't need a real person, just the hours."), ('caller', PROBLEM))
    fake, result = _call('transfer_to_human', raw, caller_words=cited)
    assert fake.queue_calls == []
    assert 'wait for a person' in _asked(result)


def test_a_later_word_on_it_supersedes_the_earlier_request():
    raw = _log(('caller', OPENING), ('caller', 'actually the automated assistant is fine'), ('caller', PROBLEM))
    assert not caller_speech._cited_request_stands(raw, "I'm looking to talk to a real person")


# -- the either/or answered "yeah" ------------------------------------------------

@pytest.mark.parametrize('tool', ['transfer_to_human', 'transfer_to_ai_specialist'])
def test_yeah_to_the_either_or_gets_a_person_not_another_question(tool):
    raw = _log(('caller', PROBLEM), ('ai', OFFER), ('caller', 'Yeah.'))
    fake, result = _call(tool, raw)
    assert result == 'QUEUE' and fake.ai_calls == []
    assert fake.queue_calls[0]['evidence'] == 'UNCLEAR_DEFAULT'


def test_a_question_back_is_met_with_the_choice_again():
    raw = _log(('caller', PROBLEM), ('ai', OFFER), ('caller', 'What is the difference?'))
    fake, result = _call('transfer_to_human', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    spoken = _asked(result)
    assert 'say yes for a person' in spoken and 'automated assistant' in spoken
    assert _global_updates(result) == {'human_confirm_pending': True, 'human_confirm_attempts': 2}


def test_a_question_back_to_our_own_offer_is_met_with_the_choice_again_once():
    offer = main_agent._offer_question({'department': 'support'})
    raw = _log(('caller', PROBLEM), ('ai', offer), ('caller', 'What is the difference?'), pending=1)
    fake, result = _call('transfer_to_human', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert _global_updates(result) == {'human_confirm_pending': True, 'human_confirm_attempts': 2}

    raw = _log(('caller', PROBLEM), ('ai', caller_speech.CONFIRM_QUESTION), ('caller', 'But why?'), pending=2)
    fake, result = _call('transfer_to_human', raw)
    assert result == 'QUEUE' and fake.queue_calls[0]['evidence'] == 'UNCLEAR_DEFAULT'


def test_a_second_unclear_answer_about_the_assistant_goes_to_the_assistant():
    raw = _log(('ai', 'Do you want the automated assistant right now?'), ('caller', 'hmm'), pending=1)
    fake, result = _call('transfer_to_human', raw)
    assert _global_updates(result)['assistant_reask'] is True

    raw = _log(('ai', caller_speech.CONFIRM_REASK), ('caller', 'hmm'), pending=2)
    raw['global_data']['assistant_reask'] = True
    fake, result = _call('transfer_to_human', raw)
    assert result == 'AI' and fake.ai_calls == ['CONFIRM_UNRESOLVED']


def test_yes_to_a_question_about_the_person_alone_queues_them():
    raw = _log(('caller', PROBLEM), ('ai', main_agent._offer_question({'department': 'support'})),
               ('caller', 'Yes.'))
    fake, result = _call('transfer_to_ai_specialist', raw)
    assert result == 'QUEUE' and fake.queue_calls[0]['evidence'] == 'CHOICE_ACCEPTED'


@pytest.mark.parametrize('tool', ['transfer_to_human', 'transfer_to_ai_specialist'])
def test_yes_to_our_question_queues_them_whichever_tool_the_model_calls(tool):
    raw = _log(('ai', OFFER), ('caller', 'Yeah.'), ('ai', caller_speech.CONFIRM_QUESTION),
               ('caller', 'Sure. No problem.'), pending=2)
    fake, result = _call(tool, raw)
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['evidence'] == 'CONFIRMED_BY_ANSWER'
    assert fake.queue_calls[0]['fell_through'] is (tool != 'transfer_to_human')


def test_an_unclear_answer_to_our_question_gets_a_person():
    raw = _log(('ai', caller_speech.CONFIRM_QUESTION), ('caller', 'hmm'), pending=2)
    fake, result = _call('transfer_to_human', raw)
    assert result == 'QUEUE' and fake.queue_calls[0]['evidence'] == 'UNCLEAR_DEFAULT'


# -- the named option decides, whichever tool the model called -------------------

def test_a_person_named_after_a_barge_in_is_the_answer():
    raw = _log(('ai', OFFER), ('caller', 'Yeah.'), ('ai', 'Or would you prefer'), ('caller', 'a person please'))
    fake, result = _call('transfer_to_ai_specialist', raw)
    assert result == 'QUEUE'
    assert fake.queue_calls[0]['evidence'] == 'CONFIRMED'
    assert fake.queue_calls[0]['tool_name'] == 'transfer_to_ai_specialist'


def test_the_assistant_named_goes_to_the_assistant_even_from_transfer_to_human():
    raw = _log(('ai', OFFER), ('caller', 'the automated assistant is fine'))
    fake, result = _call('transfer_to_human', raw)
    assert result == 'AI' and fake.ai_calls == ['NAMED_ASSISTANT']


def test_an_option_picked_by_position():
    raw = _log(('ai', OFFER), ('caller', 'the second one please'))
    fake, result = _call('transfer_to_human', raw)
    assert result == 'AI' and fake.ai_calls == ['CHOSE_BY_POSITION']


def test_a_correction_shaped_answer_is_asked_about():
    raw = _log(('ai', OFFER), ('caller', "I don't want to wait for a person, the assistant is fine"))
    fake, result = _call('transfer_to_ai_specialist', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert _global_updates(result) == {'human_confirm_pending': True, 'human_confirm_attempts': 1}


# -- the assistant without the choice ever being put ------------------------------

def test_the_choice_is_put_before_anyone_goes_to_the_assistant():
    raw = _log(('caller', 'I need help with my bill'))
    fake, result = _call('transfer_to_ai_specialist', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    spoken = _asked(result)
    assert 'speak with someone on our support team' in spoken
    assert 'say yes for a person' in spoken and 'to start helping you right now' in spoken
    assert _global_updates(result) == {'human_confirm_pending': True, 'human_confirm_attempts': 1}


def test_no_transcript_defers_to_the_model():
    fake, result = _call('transfer_to_ai_specialist', {'call_log': [], 'global_data': {}})
    assert result == 'AI' and fake.ai_calls == ['UNAVAILABLE']
    fake, result = _call('transfer_to_human', {'call_log': [], 'global_data': {}})
    assert result == 'QUEUE' and fake.queue_calls[0]['evidence'] == 'UNAVAILABLE'


# -- words that aren't a choice ---------------------------------------------------

@pytest.mark.parametrize('said', [
    'First, how long would I have to wait?',     # an ordinal in a question back
    'Can someone explain the difference?',       # a person named in a question back
])
def test_a_question_back_is_not_a_choice(said):
    raw = _log(('ai', OFFER), ('caller', said))
    fake, result = _call('transfer_to_ai_specialist', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'wait for a person' in _asked(result)


@pytest.mark.parametrize('said', [
    'This is the first time I have called',
    'My computer keeps crashing',
])
def test_before_the_choice_is_put_problem_words_choose_nothing(said):
    raw = _log(('caller', said))
    fake, result = _call('transfer_to_ai_specialist', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'say yes for a person' in _asked(result)        # the choice, put as a yes/no
    # The model fetching a person for someone who asked for nobody: they are
    # put the same choice, not asked what they meant.
    fake, result = _call('transfer_to_human', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'say yes for a person' in _asked(result)
    assert 'just to be sure' not in _asked(result)


@pytest.mark.parametrize('said', [
    'The upgrade put me on the wrong plan',
    "My headphones won't connect to my phone",
    'The bank transfer went through twice',
])
def test_describing_a_problem_is_not_asking_to_be_put_through(said):
    assert not main_agent._asked_to_be_put_through(_log(('caller', said)))


@pytest.mark.parametrize('said, named', [
    ("I'd prefer the robot over a human", 'AMBIGUOUS'),         # both options
    ('the robot is fine', 'MACHINE'),
    ('my robot vacuum died, I need a person', 'PERSON'),       # theirs: the problem
    ('My new computer keeps crashing. Can I get a person?', 'PERSON'),
    ('mi computadora no funciona', 'NOTHING'),
])
def test_a_device_is_discounted_only_when_it_is_the_callers_own(said, named):
    assert main_agent._turn_names(said) == named


def test_the_assistant_called_a_robot_still_counts_against_the_models_reading():
    raw = _log(('caller', 'the robot is fine'), ('ai', 'Sure.'),
               ('caller', 'I need to speak with support, please.'))
    fake, result = _call('transfer_to_human', raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'wait for a person' in _asked(result)


def test_before_the_choice_a_request_for_a_person_agreeing_with_the_model_queues():
    fake, result = _call('transfer_to_human', _log(('caller', 'Can I talk to a real person?')))
    assert result == 'QUEUE' and fake.queue_calls[0]['evidence'] == 'CONFIRMED'


def test_before_the_choice_a_person_mentioned_while_the_model_wants_the_assistant_gets_the_choice():
    fake, result = _call('transfer_to_ai_specialist', _log(('caller', 'someone told me to call you about this')))
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'say yes for a person' in _asked(result)


@pytest.mark.parametrize('tool', ['transfer_to_human', 'transfer_to_ai_specialist'])
def test_a_newer_reply_we_cannot_read_does_not_revive_an_older_choice(tool):
    """Review of 3f6c5a2: the newer turn may be a correction."""
    raw = _log(('ai', OFFER), ('caller', 'a person please'),
               ('caller', 'Actually I would prefer the second one'))
    fake, result = _call(tool, raw)
    assert fake.queue_calls == [] and fake.ai_calls == []
    assert 'wait for a person' in _asked(result)


# -- the questions are asked in the caller's language ----------------------------
# A Spanish or French caller hears the yes/no question (and its re-ask) in
# their own language, not English.

def _in(language, raw):
    raw['global_data']['caller_language'] = language
    return raw


@pytest.mark.parametrize('language, words', [
    ('es-ES', ('persona', 'asistente', 'diga sí')),
    ('fr-FR', ('personne', 'assistant', 'dites oui')),
])
def test_the_confirmation_question_is_asked_in_the_callers_language(language, words):
    raw = _in(language, _log(('ai', OFFER), ('caller', '¿Y eso qué significa?')))
    fake, result = _call('transfer_to_human', raw)
    spoken = _asked(result)
    assert all(word in spoken for word in words), spoken
    assert 'wait for a person' not in spoken


@pytest.mark.parametrize('language, words', [
    ('es-ES', ('nuestro equipo de soporte', 'diga sí', 'asistente')),
    ('fr-FR', ("notre équipe d'assistance", 'dites oui', 'assistant')),
])
def test_the_offer_is_put_in_the_callers_language(language, words):
    raw = _in(language, _log(('caller', 'Mis auriculares hacen ruido')))
    fake, result = _call('transfer_to_ai_specialist', raw)
    spoken = _asked(result)
    assert all(word in spoken for word in words), spoken
    # Still seen as the choice once the model has said it.
    assert caller_speech._puts_the_choice(caller_speech.question_put(result))


@pytest.mark.parametrize('language, words', [
    ('es-ES', ('palabra persona', 'palabra asistente')),
    ('fr-FR', ('mot personne', 'mot assistant')),
])
def test_the_reask_is_in_the_callers_language(language, words):
    # Asked again only after a question that was about the assistant alone.
    raw = _in(language, _log(('ai', 'Do you want the automated assistant right now?'),
                             ('caller', 'hmm'), pending=1))
    fake, result = _call('transfer_to_human', raw)
    spoken = _asked(result)
    assert all(word in spoken for word in words), spoken


@pytest.mark.parametrize('language, answer, routed', [
    ('es-ES', 'Sí, por favor.', 'QUEUE'),
    ('es-ES', 'No, el asistente.', 'AI'),
    ('fr-FR', 'Oui.', 'QUEUE'),
    ('fr-FR', 'Non merci.', 'AI'),
])
def test_an_answer_to_the_question_in_their_language_is_read(language, answer, routed):
    question = main_agent._confirm_question({'caller_language': language})
    raw = _in(language, _log(('ai', question), ('caller', answer), pending=1))
    fake, result = _call('transfer_to_human', raw)
    assert result == routed


def test_a_language_we_do_not_speak_gets_english():
    assert main_agent._confirm_question({'caller_language': 'de-DE'}) == caller_speech.CONFIRM_QUESTION
    assert main_agent._confirm_question({}) == caller_speech.CONFIRM_QUESTION

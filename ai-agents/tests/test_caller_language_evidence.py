"""set_caller_language records the language the caller is actually speaking.

The model can ask for the language a caller's records name rather than the
one they speak (records say Spanish, the caller speaks only English), and
then speaks it for the whole call. The tool corrects an unmistakable
mismatch and leaves every weaker case alone.
"""
import os
import sys

import pytest

AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

main_agent = pytest.importorskip('main_agent', reason='needs the signalwire SDK; runs in the agents image')


def _raw(*caller_turns, assistant='Hola, ¿cómo puedo ayudarte?'):
    log = [{'role': 'assistant', 'content': assistant}]
    for t in caller_turns:
        log.append({'role': 'user', 'content': t})
    return {'call_log': log, 'global_data': {}}


def _set(requested, raw):
    result = main_agent.CallCenterAgent.set_caller_language(object(), {'language': requested}, raw)
    merged = {}
    for action in result.action:
        merged.update(action.get('set_global_data') or {})
    return str(result.response), merged.get('caller_language')


# ------------------------------------------------------------- the records disagree

def test_maria_call_3_english_speaker_is_not_recorded_as_spanish():
    raw = _raw('Hello, thank you for taking my call.', 'Great. Yes.', 'My name is María Delgado.')
    text, recorded = _set('es-ES', raw)
    assert recorded == 'en-US'
    assert text.startswith('CORRECTED') and 'English' in text


# ------------------------------------------------------------- left alone

@pytest.mark.parametrize('turns,requested', [
    (('Hola, buenas.', 'Quiero hablar con una persona, por favor.'), 'es-ES'),     # agrees
    (("Bonjour, je voudrais parler avec quelqu'un.",), 'fr-FR'),                   # agrees
    (('Can we continue in Spanish please?',), 'es-ES'),                            # named in English
    (('Hello there, I need help with my order.', 'Actually - podemos continuar en espanol, por favor?'), 'es-ES'),  # asks to switch
    (('persona for Favor',), 'es-ES'),                                             # en-US ASR of Spanish
    (('Hi.',), 'es-ES'),                                                           # too little to judge
    (('Hello, thank you for taking my call, my name is Fred.',), 'de-DE'),         # outside the three
    (('Hello, thank you for taking my call.',), 'en-US'),                          # agrees
])
def test_weak_or_agreeing_evidence_leaves_the_request(turns, requested):
    text, recorded = _set(requested, _raw(*turns))
    assert recorded == requested and text == 'ok'


def test_no_transcript_leaves_the_request():
    text, recorded = _set('es-ES', {'global_data': {}})
    assert recorded == 'es-ES' and text == 'ok'


def test_spanish_speaker_recorded_as_english_is_corrected_too():
    raw = _raw('Hola, buenas tardes.', 'Necesito ayuda con mi factura, por favor.')
    text, recorded = _set('en-US', raw)
    assert recorded == 'es-ES' and 'Spanish' in text


def test_newest_turns_decide_a_mid_call_switch():
    """Earlier English, newest turns Spanish: a request for English is corrected
    to Spanish, because the caller has switched."""
    raw = _raw('Hello, I need help with my order please.',
               'Bueno, prefiero hablar en otra lengua.', 'Necesito ayuda con mi pedido, por favor, gracias.')
    text, recorded = _set('en-US', raw)
    assert recorded == 'es-ES'


# ------------------------------------------------------------- negations and switches

def test_a_rejected_language_name_is_not_a_request_for_it():
    raw = _raw("I don't speak Spanish; I need help in English.")
    text, recorded = _set('es-ES', raw)
    assert recorded == 'en-US' and text.startswith('CORRECTED')


def test_no_hablo_ingles_is_not_a_request_for_english():
    raw = _raw('No hablo inglés, necesito ayuda con mi factura por favor.')
    text, recorded = _set('en-US', raw)
    assert recorded == 'es-ES'


def test_a_clear_newest_turn_establishes_a_switch_over_older_turns():
    raw = _raw('Hola, necesito ayuda con mi factura, por favor.', 'I need help with billing.')
    text, recorded = _set('es-ES', raw)
    assert recorded == 'en-US'


def test_a_thin_newest_turn_falls_back_to_the_window():
    """'Yes.' alone proves nothing; the older English turns decide."""
    raw = _raw('Hello, thank you for taking my call, my name is Maria.', 'Yes.')
    text, recorded = _set('es-ES', raw)
    assert recorded == 'en-US'


# ------------------------------------------------------------- where a negation stops

def test_negation_stops_at_the_language_it_rejects():
    raw = _raw("I don't speak English, Spanish please.")
    text, recorded = _set('es-ES', raw)
    assert recorded == 'es-ES' and text == 'ok'


def test_negation_stops_at_the_next_language_name_even_without_a_comma():
    raw = _raw("I don't speak English Spanish please")
    text, recorded = _set('es-ES', raw)
    assert recorded == 'es-ES' and text == 'ok'


def test_a_rejected_language_is_never_the_correction():
    raw = _raw('Hola, necesito ayuda con mi factura, por favor.', "I don't speak English.")
    text, recorded = _set('es-ES', raw)
    assert recorded == 'es-ES' and text == 'ok'


# ------------------------------------------------------------- "no" as an answer

@pytest.mark.parametrize('said', [
    'No I want English please',
    'No I want to speak English please',
    'no we can do this in English',
])
def test_a_leading_no_then_a_request_for_english_asks_for_english(said):
    # The "no" answers whatever was asked. Read as rejecting English, it would
    # let a Spanish pick stand against a caller asking for English.
    raw = _raw('Hola, buenas tardes.', said)
    text, recorded = _set('es-ES', raw)
    assert recorded == 'en-US' and text.startswith('CORRECTED')


@pytest.mark.parametrize('said, requested', [
    ('No English please', 'es-ES'),               # "no" on the name itself
    ("No I don't want English", 'es-ES'),         # a negator after the subject
    ('No quiero inglés, gracias', 'es-ES'),       # "no" on the verb
    ('Non je ne parle pas anglais', 'fr-FR'),
])
def test_a_no_that_rejects_still_rejects(said, requested):
    text, recorded = _set(requested, _raw(said))
    assert recorded == requested and text == 'ok'


# ------------------------------------------------ read by the exit tools

def _heard(*turns):
    """The language read from a call: turns are (who, words), in order."""
    roles = {'us': 'assistant', 'caller': 'user'}
    return main_agent._language_heard(
        {'call_log': [{'role': roles[who], 'content': said} for who, said in turns]})


HELLO = ('us', 'Hello! This is Sam. May I have your name, please?')
HOLA = ('us', 'Hola, soy Sam. ¿Hablo con María? Or English, if you prefer?')


@pytest.mark.parametrize('turns,expected', [
    ([HELLO, ('caller', 'Hi, I need help with my order.')], 'en-US'),
    ([HELLO, ('caller', 'Hola, necesito ayuda con mi factura, por favor.')], 'es-ES'),
    ([HELLO, ('caller', "Bonjour, je voudrais parler avec quelqu'un pour une facture.")], 'fr-FR'),
    # Records say Spanish and we open in it; the caller speaks English.
    ([HOLA, ('caller', 'Yes. I was charged twice and I want my money back.')], 'en-US'),
    ([HOLA, ('caller', 'Yes.')], 'en-US'),
    # Spanish transcribed as English: what we answered in is what shows it.
    ([HELLO, ('caller', 'persona for Favor'),
      ('us', 'Claro, puedo ayudarle con una persona. ¿Cómo se llama usted?'),
      ('caller', 'Dana')], 'es-ES'),
    # Asked for in another language.
    ([HELLO, ('caller', 'Hi, can we do this in Spanish please?')], 'es-ES'),
    ([HELLO, ('caller', 'Spanish please')], 'es-ES'),
    # Names a language without asking to use it.
    ([HELLO, ('caller', 'My Spanish textbook never arrived and I want a refund.')], 'en-US'),
    ([HELLO, ('caller', "I don't speak Spanish, I need help with my bill.")], 'en-US'),
    # Too few words to tell: the language we are talking in.
    ([HELLO, ('caller', 'Billing.')], 'en-US'),
])
def test_the_language_of_the_conversation(turns, expected):
    assert _heard(*turns) == expected


@pytest.mark.parametrize('turns', [[], [HELLO], [HOLA]])
def test_a_caller_who_has_said_nothing_shows_no_language(turns):
    assert _heard(*turns) is None

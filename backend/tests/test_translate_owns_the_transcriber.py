"""A translated call's leg has one transcriber, and translation takes it over.

A translation started beside the leg's live transcription never runs: each
side hears the other untranslated while the transcript carries on in the
caller's language. So transcription is stopped first, translation is given
its webhook, and transcription comes back when translation stops or cannot
start.
"""
import pytest
import requests

from app.api import webhooks
from app.services.signalwire_api import SignalWireAPI

HOOK = 'https://example.test/api/webhooks/transcription'


class _Api(SignalWireAPI):
    def __init__(self, *, stop=None, start=None):
        self.calls = []
        self._stop, self._start = stop, start

    def stop_transcription(self, call_id, timeout=None):
        self.calls.append(('stop_transcription', call_id))
        if self._stop:
            raise self._stop

    def start_transcription(self, call_id, webhook_url, lang='en-US'):
        self.calls.append(('start_transcription', call_id, lang))

    def _call_command(self, call_id, command, params):
        self.calls.append((command, params))
        if self._start:
            raise self._start
        return {}


def test_transcription_is_stopped_before_translation_starts():
    api = _Api()

    api.translate_in_place_of_transcription('leg', 'es-ES', 'en-US', HOOK)

    assert api.calls[0] == ('stop_transcription', 'leg')
    command, params = api.calls[1]
    start = params['action']['start']
    assert command == 'calling.live_translate'
    # Her own line only: she speaks Spanish (to_lang, for a single side) and
    # is heard in English.
    assert start['direction'] == ['remote-caller']
    assert (start['to_lang'], start['from_lang']) == ('es-ES', 'en-US')
    # The transcript and the wrap-up summary now come from the translation.
    assert start['webhook'] == HOOK and start['live_events'] is True and start['ai_summary'] is True


def test_nothing_running_to_stop_does_not_hold_translation_back():
    api = _Api(stop=Exception('Failed to stop transcription: 404'))

    api.translate_in_place_of_transcription('leg', 'es-ES', 'en-US', HOOK)

    assert api.calls[-1][0] == 'calling.live_translate'


def test_a_stop_that_got_no_answer_does_not_start_translation():
    api = _Api(stop=requests.Timeout('no answer'))

    with pytest.raises(requests.Timeout):
        api.translate_in_place_of_transcription('leg', 'es-ES', 'en-US', HOOK)

    assert [c[0] for c in api.calls] == ['stop_transcription']


def test_a_translation_that_cannot_start_puts_transcription_back_as_it_was():
    api = _Api(start=RuntimeError('unsupported language pair'))

    with pytest.raises(RuntimeError):
        api.translate_in_place_of_transcription('leg', 'fr-FR', 'xx-XX', HOOK, restore_lang='es-ES')

    assert api.calls[-1] == ('start_transcription', 'leg', 'es-ES')


def test_a_translated_utterance_is_shown_in_the_agents_language():
    spanish = {'role': 'remote-caller', 'lang': 'es-ES', 'content': 'Necesito ayuda.'}
    english = {'role': 'remote-caller', 'lang': 'en-US', 'content': 'I need help.'}

    # Whichever slot the agent's language is in, and whatever SignalWire put
    # in "utterance" itself.
    for event in ({'primary_utterance': spanish, 'secondary_utterance': english},
                  {'primary_utterance': english, 'secondary_utterance': spanish, 'utterance': spanish}):
        assert webhooks._translated_utterance(event, 'es-ES')['utterance']['content'] == 'I need help.'
    assert webhooks._translated_utterance({'primary_utterance': spanish})['utterance'] == spanish


def test_an_agents_line_is_translated_on_that_line():
    api = _Api()

    api.translate_speaker('agent-leg', speaks='en-US', heard_as='es-ES', webhook=HOOK)

    command, params = api.calls[0]
    start = params['action']['start']
    assert command == 'calling.live_translate' and start['direction'] == ['remote-caller']
    assert (start['to_lang'], start['from_lang']) == ('en-US', 'es-ES')
    assert 'ai_summary' not in start     # the wrap-up is the caller's session's


def test_an_agents_line_speaks_for_our_side_of_its_call():
    event = {'utterance': {'role': 'remote-caller', 'content': 'How can I help?'},
             'channel_data': {'call_id': 'agent-leg', 'call_end_date': 1795540000}}

    moved = webhooks._agent_line_utterance(event, 'caller-leg')

    assert moved['utterance']['role'] == 'local-caller'
    assert moved['channel_data']['call_id'] == 'caller-leg' and moved['call_info']['call_id'] == 'caller-leg'
    assert moved['channel_data']['call_end_date'] == 0


def test_a_transcription_utterance_is_left_alone():
    event = {'utterance': {'role': 'remote-caller', 'content': 'Hello.'}}

    assert webhooks._translated_utterance(event) is event
    assert webhooks._translated_utterance({'metrics': {}}) == {'metrics': {}}


def test_a_translation_sessions_summary_is_read_for_the_wrap_up():
    assert webhooks._extract_conversation_summary(
        {'primary_conversation_summary': 'Resumen.', 'secondary_conversation_summary': 'Summary.'}
    ) == 'Summary.'

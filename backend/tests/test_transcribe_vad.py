"""One end-of-utterance silence for every transcriber we start.

SignalWire's default (300 ms) splits one sentence across transcript lines on
a breath, and with the AI coach on each fragment becomes a new input; 800 ms
still splits. So the AI-leg start, the human-leg start and the coach's
sidecar all set the same, longer value.
"""
import pytest

from app.services import call_language


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv('TRANSCRIBE_VAD_SILENCE_MS', raising=False)


def test_default_keeps_a_sentence_whole():
    assert call_language.transcribe_vad_silence_ms() == 1200


@pytest.mark.parametrize('raw,expected', [
    ('1500', 1500),
    ('  900 ', 900),
    ('not-a-number', 1200),
    ('0', 1200),
    ('-5', 1200),
    ('999999', 1200),
])
def test_environment_override(monkeypatch, raw, expected):
    monkeypatch.setenv('TRANSCRIBE_VAD_SILENCE_MS', raw)
    assert call_language.transcribe_vad_silence_ms() == expected


def test_the_ai_leg_start_uses_it(monkeypatch):
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url, **_k: url)
    monkeypatch.setenv('TRANSCRIBE_VAD_SILENCE_MS', '1400')
    params = call_language.ai_leg_transcribe_start_params('https://host.example', 'en-US')
    assert params['vad_silence_ms'] == 1400

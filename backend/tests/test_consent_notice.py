"""The recording consent notice in the caller's language (answer-time SWML)."""
from app.services.consent_notice import DEFAULT_NOTICES, notice_language, swml_play


def test_the_first_language_with_a_notice_is_used():
    assert notice_language('es-MX') == 'es'
    assert notice_language(None, 'fr-CA') == 'fr'
    assert notice_language('en-US', 'es-ES') == 'en'
    assert notice_language('de-DE', 'es-ES') == 'es'
    assert notice_language(None, '') == 'en'
    assert notice_language() == 'en'


def test_the_swml_play_carries_a_voice_only_for_spanish_and_french():
    english = {'text': DEFAULT_NOTICES['en'], 'voice': None, 'tts_language': 'en-US'}
    assert swml_play(english) == {'play': {'url': f"say:{DEFAULT_NOTICES['en']}"}}
    spanish = {'text': DEFAULT_NOTICES['es'], 'voice': 'amazon.Lucia:standard:es-ES', 'tts_language': 'es-ES'}
    assert swml_play(spanish) == {'play': {
        'url': f"say:{DEFAULT_NOTICES['es']}",
        'say_voice': 'amazon.Lucia:standard:es-ES',
        'say_language': 'es-ES',
    }}

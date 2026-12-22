"""The recording consent notice, in the caller's language when we know it.

Played before recording starts: at answer for whole-call recording
(api/swml.py) and when an agent presses Record (api/call_control.py). A
caller whose language is on record (the contact's documented language, or
this call's) hears it in English, Spanish or French, the languages the AI
agents speak; anyone else hears English.

The English text is ``recording.consent_message``; Spanish and
French are ``recording.consent_message.es`` / ``.fr``, with defaults below.
An install that rewrote the English notice should set those too, or Spanish
and French callers hear the stock wording.
"""
from __future__ import annotations

ENGLISH = 'en'

DEFAULT_NOTICES = {
    'en': 'This call may be recorded for quality and training purposes.',
    'es': 'Esta llamada puede ser grabada con fines de calidad y capacitación.',
    'fr': 'Cet appel peut être enregistré à des fins de qualité et de formation.',
}

# A voice that speaks the language (SignalWire voice ids: vendor.voice:model:
# language). English keeps the platform's default TTS voice.
_VOICES = {
    'es': 'amazon.Lucia:standard:es-ES',
    'fr': 'amazon.Lea:standard:fr-FR',
}
_TTS_LANGUAGES = {'en': 'en-US', 'es': 'es-ES', 'fr': 'fr-FR'}


def notice_language(*codes: str | None) -> str:
    """The first code we have a notice for ('es-MX' counts as Spanish),
    else English."""
    for code in codes:
        primary = (code or '').strip().split('-')[0].split('_')[0].lower()
        if primary in DEFAULT_NOTICES:
            return primary
    return ENGLISH


def consent_notice(language: str, *, workspace_id=None) -> dict:
    """``{'text', 'voice', 'tts_language'}`` for a notice_language() result;
    ``voice`` is None for English (the default voice)."""
    from app.models.system_config import SystemConfig

    lang = language if language in DEFAULT_NOTICES else ENGLISH
    key = 'recording.consent_message' if lang == ENGLISH else f'recording.consent_message.{lang}'
    kwargs = {'workspace_id': workspace_id} if workspace_id is not None else {}
    text = (SystemConfig.get(key, DEFAULT_NOTICES[lang], **kwargs) or '').strip() or DEFAULT_NOTICES[lang]
    return {'text': text, 'voice': _VOICES.get(lang), 'tts_language': _TTS_LANGUAGES[lang]}


def swml_play(notice: dict) -> dict:
    """The SWML ``play`` verb for a notice."""
    play = {'url': f"say:{notice['text']}"}
    if notice['voice']:
        play['say_voice'] = notice['voice']
        play['say_language'] = notice['tts_language']
    return {'play': play}

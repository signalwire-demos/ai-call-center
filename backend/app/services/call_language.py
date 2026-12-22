"""Caller-language helpers: the one place that decides what language a call
is conducted in, and keeps live transcription in that language.

SignalWire ``live_transcribe`` takes exactly one ``lang`` (there is no
auto-detect or multi-language mode), so a Spanish call transcribed as en-US
stores phonetic garbage ("Cuelis Son Los Productos Cafreson"), which spoils
search, summaries, the interaction digest and the agent-desktop transcript.
So:

  1. Start transcription in the best language known at that moment: the
     per-call fact (``Call.caller_language``) first, else the contact's
     documented language (``Contact.preferred_language``), else en-US.
     Every live_transcribe start site derives through
     :func:`derive_call_language` so they cannot drift.
  2. Restart the session in the new language when the AI's
     ``set_caller_language`` tool reports a different one mid-call
     (:func:`restart_ai_leg_transcription`, driven by the internal
     ``POST /api/calls/<id>/caller-language`` write-through).

Model-emitted language values (SWAIG tool args, post-prompt summaries) are
unverified input: :func:`normalize_language` turns them into a real BCP-47
shape or rejects them (prompts propose, code decides).
"""

import logging

logger = logging.getLogger(__name__)

DEFAULT_LANGUAGE = 'en-US'

# Bare primary subtags the model might emit ('es') expanded to the regional
# codes the rest of the system keys on (queue language-matching and the ai
# verb's language list both compare full codes like 'es-ES'). Unknown bare
# primaries are rejected rather than guessed: 'en' -> 'en-EN' would be a
# made-up locale, and a wrong region here mislabels transcription for the
# whole call.
_PRIMARY_TO_REGIONAL = {
    'en': 'en-US',
    'es': 'es-ES',
    'fr': 'fr-FR',
    'de': 'de-DE',
    'pt': 'pt-BR',
    'it': 'it-IT',
    'nl': 'nl-NL',
    'ja': 'ja-JP',
    'ko': 'ko-KR',
    'zh': 'zh-CN',
    'pl': 'pl-PL',
    'ru': 'ru-RU',
    'hi': 'hi-IN',
    'ar': 'ar-SA',
}


def normalize_language(value):
    """Coerce a (possibly model-emitted) language value to BCP-47, or None.

    Accepts 'es-ES', 'es-es', 'ES', 'es_ES', 'es'; returns the canonical
    'xx-YY' spelling. Anything that isn't language-code-shaped ('Spanish',
    'null', '') returns None so callers can treat it as absent instead of
    persisting junk.
    """
    if not value or not isinstance(value, str):
        return None
    raw = value.strip().replace('_', '-')
    if not raw:
        return None
    parts = raw.split('-')
    primary = parts[0].lower()
    if not (2 <= len(primary) <= 3 and primary.isalpha()):
        return None
    if len(parts) == 1:
        return _PRIMARY_TO_REGIONAL.get(primary)
    region = parts[1].upper()
    if not (len(region) == 2 and region.isalpha()):
        return None
    return f"{primary}-{region}"


def derive_call_language(call, contact=None):
    """Best-known language this call is conducted in (always returns a code).

    Priority: the per-call fact (set by the AI's set_caller_language
    write-through, the queue handoff, or a human starting live-translate),
    then the contact's documented language, then en-US. The contact's
    language is also the one the agent opens the call in for known callers
    (see internal._caller_memory), so transcribing in it from the first
    second is consistent, not a guess.
    """
    lang = normalize_language(getattr(call, 'caller_language', None))
    if lang:
        return lang

    if contact is None and getattr(call, 'contact_id', None):
        from app import db
        from app.models import Contact
        contact = db.session.get(Contact, call.contact_id)
        # Same cross-workspace refusal as the post-prompt enrichment path:
        # a mis-bound contact must not leak another tenant's data into this
        # call's behavior.
        if contact is not None and contact.workspace_id != call.workspace_id:
            contact = None

    if contact is not None:
        lang = normalize_language(getattr(contact, 'preferred_language', None))
        if lang:
            return lang

    return DEFAULT_LANGUAGE


# Silence (ms) before the transcriber ends an utterance. One value for every
# transcriber we start: the AI-leg and human-leg live_transcribe, the REST
# start, the SWML start route and the AI coach's sidecar. SignalWire's default
# (300 ms) splits on a breath or an "um", which breaks one sentence across
# transcript lines and, with the coach on, makes each fragment a new input.
# 800 still splits; 1200 keeps a sentence whole at the cost of each line
# landing about a second after the speaker stops.
TRANSCRIBE_VAD_SILENCE_MS_DEFAULT = 1200


def transcribe_vad_silence_ms() -> int:
    """``TRANSCRIBE_VAD_SILENCE_MS`` from the environment, else the default."""
    import os
    raw = (os.getenv('TRANSCRIBE_VAD_SILENCE_MS') or '').strip()
    try:
        value = int(raw) if raw else TRANSCRIBE_VAD_SILENCE_MS_DEFAULT
    except ValueError:
        return TRANSCRIBE_VAD_SILENCE_MS_DEFAULT
    return value if 0 < value <= 60000 else TRANSCRIBE_VAD_SILENCE_MS_DEFAULT


def ai_leg_transcribe_start_params(base_url, lang):
    """live_transcribe ``action.start`` params for the caller's A-leg while
    the AI is handling the call. Shared by the initial-call SWML and the
    mid-call language restart so the two can never drift.

    No ai_summary here: the AI post-prompt already summarizes the AI phase,
    and the end-of-call summary belongs to the conference / human leg's
    session (queue_dispatch.py). A second ai_summary on this leg would
    produce a duplicate AI-phase fragment that overwrites the whole-call
    note (last write wins).
    """
    from app.utils.url_utils import signed_webhook_url
    return {
        "webhook": signed_webhook_url(f"{base_url}/api/webhooks/transcription"),
        "lang": lang,
        "live_events": True,
        "direction": ["remote-caller", "local-caller"],
        # Silence before an utterance is finalized; see
        # transcribe_vad_silence_ms.
        "vad_silence_ms": transcribe_vad_silence_ms(),
    }


def restart_ai_leg_transcription(call, base_url):
    """Stop + start live transcription on the caller leg in the call's
    (newly learned) language. Returns True if a start was issued.

    Restart is the only way to change language: SignalWire has no
    in-session language switch, and a second ``start`` while one is running
    is a no-op (see queues.py /route). Best-effort: transcription must never
    take a call down.

    Only runs during the AI phase (``handler_type == 'ai'``). After the
    human handoff the running session carries ``ai_summary: true``, whose
    teardown summary feeds the wrap-up note; replacing that session would
    lose the end-of-call summary.

    Off by default, behind ``transcription.language_restart_enabled``. On a
    leg running the ``ai`` verb, a stop and start makes transcription events
    stop entirely (no rows in any language after the restart), and the call
    dies early with its post-prompt never delivered (call row stuck in
    ai_active, no summary, no enrichment). Until SignalWire confirms a safe
    way to swap transcription language mid-``ai``-verb, the cost of leaving
    it off is a wrong-language transcript for the first call from an unknown
    non-English caller only: the language gate still captures
    caller_language mid-call, the contact still gets seeded, and every later
    call transcribes correctly from the start.
    """
    from app.models.system_config import SystemConfig

    if SystemConfig.get(
            'transcription.language_restart_enabled', 'false'
    ).strip().lower() != 'true':
        logger.info(
            "restart_ai_leg_transcription: disabled "
            "(transcription.language_restart_enabled != true): call %s "
            "keeps its current transcription language", call.id,
        )
        return False

    # Same diagnostic kill-switch as the initial-call start: when
    # live_transcribe is disabled, don't start one through the language path.
    if SystemConfig.get(
            'diagnostics.live_transcribe_enabled', 'true'
    ).strip().lower() != 'true':
        logger.info(
            "restart_ai_leg_transcription: live_transcribe disabled by "
            "diagnostics kill-switch: skipping (call %s)", call.id,
        )
        return False

    if call.handler_type != 'ai':
        logger.info(
            "restart_ai_leg_transcription: call %s is in the human phase: "
            "leaving the ai_summary-bearing session alone", call.id,
        )
        return False

    sid = call.signalwire_call_sid
    if not sid:
        return False

    from app.services.signalwire_api import get_signalwire_api
    api = get_signalwire_api()
    lang = derive_call_language(call)
    params = ai_leg_transcribe_start_params(base_url, lang)

    try:
        # Stop failure is expected when nothing is running (coach.py has the
        # same tolerance); the start below then simply begins a session.
        api.stop_transcription(sid)
    except Exception as e:
        logger.info(
            "restart_ai_leg_transcription: stop on %s failed (probably not "
            "running): %s", sid, e,
        )

    try:
        api.live_transcribe_start(sid, params)
        logger.info(
            "restart_ai_leg_transcription: call %s now transcribing as %s",
            call.id, lang,
        )
        return True
    except Exception as e:
        logger.warning(
            "restart_ai_leg_transcription: start on %s failed (non-fatal: "
            "transcript stays in the previous language): %s", sid, e,
        )
        return False


def flag_translation_if_mismatched(call, agent) -> bool:
    """Decide live translation for the agent the call now goes to: on when
    they can't speak the caller's language, off when they can. Returns True
    when this turned it on.

    Called at every point a human agent is claimed: immediate dispatch at
    arrival, the delayed push-dispatch when someone later goes available,
    Take, a transfer (and its hand-back) and a takeover. Both arrival paths
    matter: the delayed one is the common one when no language-matched
    agent was free, which is the case this exists for. The decision is
    made again for each new agent, so after a return or a transfer an agent
    who speaks the caller's language does not get the translation notice
    and a translated line.

    ``select_agent`` prefers agents who speak the caller's language and
    silently widens to the whole pool when none do;
    ``conferences._maybe_start_live_translate`` starts translation at
    conference join for anything flagged here. This is the wire between them.

    Reads ``agent.languages`` off the User row rather than a passed-in map on
    purpose. The map that production builds
    (``QueueService.get_languages_for_agents``) substitutes ``['en-US']`` for
    an agent who has declared nothing, which would read as an explicit English
    declaration and start a paid translation stream against a Spanish caller
    on no evidence at all. Undeclared is not English.
    """
    if call is None or agent is None:
        return False

    caller_language = derive_call_language(call)
    spoken = getattr(agent, 'languages', None)
    # Undeclared -> no evidence of a mismatch, so no translation.
    mismatched = bool(caller_language and spoken) and normalize_language(caller_language) not in {
        normalize_language(code) for code in spoken if code
    }
    if not mismatched:
        call.needs_translation = False
        return False
    if call.needs_translation:
        return False  # already on, for this agent too

    call.needs_translation = True
    logger.info(
        "Language fallback on call %s: caller speaks %s, agent %s speaks %s "
        "(flagged for live translation)",
        call.id, caller_language, agent.id, spoken,
    )
    return True


# Spoken in the caller's language, not the agent's: announcing a translated
# line in English to a Spanish speaker tells the one person who cannot read it.
# Only the languages this product's agents actually answer in (see
# main_agent.add_language) are worth carrying; anything else falls back to
# English, which is still better than silence.
_TRANSLATION_NOTICE = {
    'en': (
        "Connecting you to an agent now. They speak a different language, so "
        "this call will be translated for you both. You are speaking with a "
        "real person. Each reply takes a few seconds to translate, so "
        "please wait for the answer before speaking again."
    ),
    'es': (
        "Le estamos comunicando con un agente. Habla otro idioma, así que "
        "esta llamada se traducirá para ambos. Está hablando con una persona "
        "real. Cada respuesta tarda unos segundos en traducirse, así que "
        "espere la respuesta antes de volver a hablar."
    ),
    'fr': (
        "Nous vous mettons en relation avec un conseiller. Il parle une autre "
        "langue, donc cet appel sera traduit pour vous deux. Vous parlez avec "
        "une personne réelle. Chaque réponse met quelques secondes à être "
        "traduite : attendez la réponse avant de reparler."
    ),
}


def translation_notice(caller_language):
    """What to tell a caller who is about to be connected through translation.

    Three things, deliberately, because the alternative is a caller who thinks
    the line is broken: that translation is happening, that the delay is
    expected, and that the other party is a real person rather than a machine.
    """
    code = normalize_language(caller_language) or 'en-US'
    return _TRANSLATION_NOTICE.get(code.split('-')[0].lower(),
                                   _TRANSLATION_NOTICE['en'])


def queue_has_speaker(queue, caller_language) -> bool:
    """Whether anyone signed up to ``queue`` could take a call in
    ``caller_language``, busy or off duty included. The same match dispatch
    makes (the full tag: es-MX is not offered an es-ES caller as a speaker),
    and only people a call can be sent to: active, with a line. True when it
    cannot be told: the caller of this holds out for a speaker only if one
    could turn up."""
    wanted = caller_language
    if queue is None or not wanted:
        return True
    try:
        from app import db
        from app.models import QueueAgentAssignment, User
        from app.tenancy import workspace_context
        # Unscoped: a platform user serving this queue is invisible inside
        # the call's workspace scope.
        with workspace_context(None):
            members = (db.session.query(User)
                       .join(QueueAgentAssignment, QueueAgentAssignment.user_id == User.id)
                       .filter(QueueAgentAssignment.queue_id == queue.id,
                               QueueAgentAssignment.is_activated.is_(True),
                               User.is_active.is_(True))
                       .all())
        return any(wanted in (member.languages or [])
                   for member in members if member.signalwire_address)
    except Exception:
        return True


def language_fallback_allowed(queue, waited_seconds=None, caller_language=None) -> bool:
    """Whether routing may settle for an agent who does not speak the caller's
    language, given the queue's policy and how long the caller has waited.

    A queue that holds out for a speaker does so only while one could turn
    up. With nobody on the queue who speaks the language (``caller_language``
    given), there is no one to wait for, and holding would only keep the
    caller from an agent who is free now.

    Shared by both dispatch paths (immediate and delayed) so they cannot
    drift apart.

    ``ask_caller`` behaves as ``wait_then_translate`` until the prompt
    exists: an unimplemented policy must degrade to a sane one rather than
    silently mean "never connect".
    """
    policy = getattr(queue, 'language_fallback_policy', None) or 'translate_now'

    if policy == 'translate_now':
        return True
    if policy == 'wait_only':
        return False
    # wait_then_translate / ask_caller: hold out, but only for a while, and
    # only for someone.
    if caller_language and not queue_has_speaker(queue, caller_language):
        return True
    threshold = getattr(queue, 'language_wait_seconds', None)
    if threshold is None:
        threshold = 60
    return (waited_seconds or 0) >= threshold

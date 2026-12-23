"""Reading what the caller said.

Tools decide from the platform's own transcript, not from the model's account
of it: whether the caller went quiet, which language they are speaking,
whether they asked for a person, and how they answered a question that was
put to them. English, Spanish and French are read throughout.
"""
import re
import time

from signalwire.core.function_result import FunctionResult


# A caller who goes quiet is asked whether they are still there, twice, and
# then told goodbye and hung up on. Nothing else happens on silence.
#
# The platform does not do this by itself: at attention_timeout it hands the
# model a prompt ("The user has not responded, try to get their attention")
# and leaves the rest to it, for up to inactivity_timeout (10 minutes). Left
# to the model, a caller who says nothing to the person-or-assistant choice
# can be transferred on their own silence: after the wait the model calls
# transfer_to_ai_specialist, and the router, with no answer to read, takes
# the model's word.
#
# So the prompt names one tool, and the tool decides what silence gets.
SILENCE_CHECKS = 2
SILENCE_MIN_GAP_S = 8   # under ATTENTION_TIMEOUT_MS: see _too_soon
ATTENTION_TIMEOUT_MS = 10000
_SILENCE_PROMPT = (
    "The caller has said nothing since you last spoke. Call the caller_silent "
    "tool now, with no filler, and say only what it tells you to say. Do not "
    "call any other tool, do not answer for the caller and do not move the "
    "conversation on."
)
_STILL_THERE = {
    'en': ["Are you still there?", "I can't hear you. Are you still there?"],
    'es': ["¿Sigue ahí?", "No le escucho. ¿Sigue ahí?"],
    'fr': ["Vous êtes toujours là ?", "Je ne vous entends pas. Vous êtes toujours là ?"],
}
_SILENT_GOODBYE = {
    'en': "I haven't heard from you, so I'll end the call here. Please call back whenever you're ready. Goodbye.",
    'es': "No he podido escucharle, así que voy a terminar la llamada. Vuelva a llamar cuando quiera. Adiós.",
    'fr': "Je ne vous entends pas, je vais donc mettre fin à l'appel. Rappelez-nous quand vous voulez. Au revoir.",
}


def _spoken_turns(raw_data) -> list:
    """The conversation's turns that have words, oldest first, as
    ``(role, text)``: tool calls and system entries are not turns."""
    log = (raw_data.get('call_log') or raw_data.get('raw_call_log') or []) \
        if isinstance(raw_data, dict) else []
    turns = []
    for entry in log if isinstance(log, list) else []:
        if not isinstance(entry, dict) or entry.get('role') not in ('user', 'assistant'):
            continue
        content = entry.get('content')
        if isinstance(content, str) and content.strip():
            turns.append((entry['role'], content.strip()))
    return turns


def _question_unanswered(raw_data) -> bool:
    """Whether the last question we asked has had no reply. A filler said
    after the reply ("One moment.") asks nothing and is passed over."""
    for role, text in reversed(_spoken_turns(raw_data)):
        if role == 'user':
            return False
        if '?' in text:
            return True
    return False


def _caller_turn_count(raw_data) -> int:
    return sum(1 for role, _ in _spoken_turns(raw_data) if role == 'user')


def _too_soon(state, spoken) -> bool:
    """Whether the caller was last spoken to about their silence too
    recently to have answered. The platform prompts once per
    attention_timeout; a tool the model calls again inside that is not a
    new silence and must not use up a check-in."""
    return (state.get('spoken') == spoken and
            time.time() - float(state.get('at') or 0) < SILENCE_MIN_GAP_S)


def _keep_waiting() -> FunctionResult:
    return FunctionResult(
        "The caller has not had time to answer yet. Say nothing and call no "
        "tool: wait for them.")


def _silence_step(raw_data) -> FunctionResult:
    """What a silent caller gets: the check-in, SILENCE_CHECKS times in a
    row, then the goodbye and the hangup. The count is of check-ins since
    the caller last spoke, so one who answers starts again from none."""
    global_data = (raw_data.get('global_data') or {}) if isinstance(raw_data, dict) else {}
    spoken = _caller_turn_count(raw_data)
    state = global_data.get('silence') or {}
    if _too_soon(state, spoken):
        return _keep_waiting()
    checks = int(state.get('checks') or 0) if state.get('spoken') == spoken else 0
    language = _callers_language(global_data)
    if checks >= SILENCE_CHECKS:
        print(f"silence: no reply to {checks} check-ins - ending the call", flush=True)
        result = FunctionResult(
            f'The caller is not there and the call is ending. Say only this, '
            f'and nothing after it: "{_SILENT_GOODBYE[language]}"',
            post_process=True)
        result.hangup()
        return result
    print(f"silence: check-in {checks + 1} of {SILENCE_CHECKS}", flush=True)
    result = FunctionResult(
        f'The caller has not answered. Say only this, then wait for them: '
        f'"{_STILL_THERE[language][checks]}"')
    result.update_global_data(
        {'silence': {'spoken': spoken, 'checks': checks + 1, 'at': time.time()}})
    return result


def _mid_silence(raw_data) -> bool:
    """Whether the caller has been checked on and has not spoken since. A
    tool the model calls then is called on silence: after two check-ins the
    model may call route_to_department instead of caller_silent, which would
    route a caller who is not there and put the connection choice to them
    before the goodbye."""
    global_data = (raw_data.get('global_data') or {}) if isinstance(raw_data, dict) else {}
    state = global_data.get('silence') or {}
    return int(state.get('checks') or 0) > 0 and state.get('spoken') == _caller_turn_count(raw_data)


def _confirmation_unanswered(raw_data) -> bool:
    """Whether our own yes/no question (_ask_the_caller) is open and the
    caller has not spoken since it was put. What they said before it is
    not its answer: an earlier "Yes" would otherwise queue a caller who
    met the question with silence."""
    global_data = (raw_data.get('global_data') or {}) if isinstance(raw_data, dict) else {}
    if not global_data.get('human_confirm_pending'):
        return False
    put_at = global_data.get('human_confirm_spoken')
    if put_at is None:
        return _question_unanswered(raw_data)
    return _caller_turn_count(raw_data) <= int(put_at)


def _answers_only_a_check_in(raw_data) -> bool:
    """Whether the caller's newest turn replies to "Are you still there?"
    and names neither option. "Yes" there says they are present; it is not
    an answer to the choice that was put before it."""
    asked = (_said_before_answer(raw_data) or '').strip()
    lines = [line for options in _STILL_THERE.values() for line in options]
    lines += list(_TAKE_YOUR_TIME.values())
    if not asked.endswith(tuple(lines)):
        return False
    latest = _last_caller_utterance(raw_data)
    return _turn_names(latest) == 'NOTHING' and not _names_a_position(latest)


_TAKE_YOUR_TIME = {'en': "Take your time.", 'es': "Tómese su tiempo.", 'fr': "Prenez votre temps."}


def _wait_for_answer(raw_data) -> FunctionResult:
    """For a tool the model called before the caller answered our question.
    The first time it may only have run ahead of them, a breath after
    asking, so they are given room rather than asked if they are there.
    After that it is silence."""
    global_data = (raw_data.get('global_data') or {}) if isinstance(raw_data, dict) else {}
    spoken = _caller_turn_count(raw_data)
    state = global_data.get('silence') or {}
    if state.get('spoken') == spoken:
        return _silence_step(raw_data)
    result = FunctionResult(
        f'The caller has not answered your question, so nothing is decided. '
        f'Say only this, then wait for them: '
        f'"{_TAKE_YOUR_TIME[_callers_language(global_data)]}"')
    result.update_global_data({'silence': {'spoken': spoken, 'checks': 0, 'at': time.time()}})
    return result


# ---------------------------------------------------------------------------
# "Did the caller actually ask for a person?" is checked in code, from the
# platform's own transcript, because the prompt version of this rule does not
# hold.
#
# The offer_transfer step tells the model that a caller who doesn't clearly
# name an option goes to the AI assistant and that transfer_to_human is only
# for someone who "clearly asked for a person". Even so, a caller cut off
# after "I would prefer" (three words, no choice in them yet) can hear "It
# sounds like you prefer to speak with a human specialist" and be sent to the
# hold queue.
#
# So the rule lives in the tool. `swaig_post_conversation` puts the real
# conversation in every tool's post_data, so this check reads what the
# caller said rather than what the model concluded they meant.
# ---------------------------------------------------------------------------

# This agent answers in English, Spanish and French (see add_language), so the
# gate has to read all three: an English-only word list would silently send
# every Spanish caller who asks for "una persona" to the AI.
_HUMAN_TERMS = frozenset({
    # English
    'human', 'humans', 'person', 'people', 'agent', 'agents',
    'representative', 'representatives', 'rep', 'someone', 'somebody',
    'operator', 'operators',
    # A common label for the human option. A caller who says "the
    # specialist, please" has named an option, and reading that as naming
    # nobody would override an explicit choice with an AI transfer.
    'specialist', 'specialists',
    # Deliberately not 'live'/'actual'/'real'. Those are adjectives, not
    # people, and standing alone they turn ordinary product questions
    # ("can you check live availability?", "is that the real price") into
    # option-naming turns. Every phrasing that matters carries a noun too:
    # "a real person", "an actual human".
    # Spanish
    'persona', 'personas', 'humano', 'humana', 'humanos', 'agente',
    'agentes', 'representante', 'representantes', 'alguien', 'operador',
    'operadora', 'especialista', 'especialistas',
    # French
    'humain', 'humaine', 'humains', 'personne', 'personnes', 'conseiller',
    'conseillere', 'conseillers', 'representant', 'representants',
    'quelquun', 'operateur', 'specialiste', 'specialistes',
})

# Naming the machine is a request for a person only when it's rejected: "I
# don't want a robot" wants a human, "the AI is fine" does not. Polarity does
# that work, so these live here rather than in the human list. 'ia' is the
# Spanish and French abbreviation and is what those callers actually say.
_AI_TERMS = frozenset({
    'ai', 'ia', 'bot', 'robot', 'machine', 'computer', 'automated',
    'assistant', 'asistente', 'automatico', 'automatica', 'maquina',
    'artificial', 'inteligencia', 'artificielle', 'virtuel', 'virtuelle',
    'ordinateur', 'automate',
})

_NEGATORS = frozenset({
    'not', 'no', 'never', 'nor', 'neither',
    # Contractions, post-fold (the apostrophe is gone by the time we look).
    'dont', 'doesnt', 'didnt', 'cant', 'cannot', 'wont', 'wouldnt',
    'shouldnt', 'couldnt', 'isnt', 'arent', 'wasnt', 'werent', 'havent',
    'hasnt', 'hadnt', 'aint',
    'sin', 'nunca', 'tampoco',
    'pas', 'ne', 'non', 'sans', 'jamais', 'aucun', 'aucune',
})

# Word-initial elision: l'agent, d'un, qu'il. Folding the apostrophe away
# glues these into "lagent", which matches nothing. English contractions are
# the opposite case ("don't" must become "dont" to read as a negator), and
# the two are told apart by position: the elided article is its own word.
_ELISION = re.compile(r"\b(l|d|j|n|m|t|s|c|qu)'")


# What speech-to-text writes for a run-together pair of words, and the pair.
# The model tidies them when it quotes the caller ("I wanna return a pair of
# earbuds" comes back as "want to return a pair of earbuds"), so both sides
# are read the same way and the quote is still found in the transcript.
_SPOKEN_FORMS = {
    'wanna': 'want to', 'gonna': 'going to', 'gotta': 'got to',
    'gimme': 'give me', 'lemme': 'let me', 'kinda': 'kind of',
}


def _fold(text: str) -> str:
    """Lowercase, strip accents, split elisions, drop punctuation."""
    import unicodedata
    decomposed = unicodedata.normalize('NFKD', text.lower())
    stripped = ''.join(c for c in decomposed if not unicodedata.combining(c))
    # The elided article goes (l'agent -> agent): no phrase list needs it.
    stripped = _ELISION.sub(' ', stripped)
    for apostrophe in ("'", '’', 'ʼ', '`'):
        stripped = stripped.replace(apostrophe, '')
    plain = ''.join(c if c.isalnum() else ' ' for c in stripped)
    return ' '.join(_SPOKEN_FORMS.get(w, w) for w in plain.split())


def _last_caller_utterance(raw_data) -> str:
    """The caller's most recent words per the platform's own call_log."""
    if not isinstance(raw_data, dict):
        return ''
    log = raw_data.get('call_log') or raw_data.get('raw_call_log') or []
    if not isinstance(log, list):
        return ''
    for entry in reversed(log):
        if not isinstance(entry, dict) or entry.get('role') != 'user':
            continue
        content = entry.get('content')
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ''


# Ordinals a caller uses to pick an option by position in our question,
# which always puts the person first and the assistant second.
_FIRST_TERMS = frozenset({'first', 'former', 'primero', 'primera', 'premier', 'premiere'})
_SECOND_TERMS = frozenset({'second', 'latter', 'segundo', 'segunda', 'deuxieme', 'seconde'})
# CONFIRM_QUESTION asks whether they want to wait for a person, and
# "I'll wait" ("Está bien, espero") answers it. Only the person means a
# wait, so these pick the person whatever was asked.
_WAIT_TERMS = frozenset({
    'wait', 'espero', 'esperar', 'esperare', 'espere', 'attends', 'attendre', 'attendrai',
})
_YES_TERMS = frozenset({
    'yes', 'yeah', 'yep', 'sure', 'please', 'ok', 'okay', 'si', 'oui', 'correct', 'right',
    # Spanish and French agreement: "claro", "vale", "está bien", "de acuerdo",
    # "d'accord", "bien sûr". (A negator anywhere still wins: "no está bien".)
    'claro', 'vale', 'bien', 'acuerdo', 'accord', 'daccord',
}) | _WAIT_TERMS
# Determiners that may sit between a negator and the option it rejects:
# "not a person", "not the assistant", "no una persona".
_ARTICLES = frozenset({'a', 'an', 'the', 'el', 'la', 'un', 'una', 'le', 'les', 'un', 'une', 'des'})

# ---------------------------------------------------------------------------
# Which of the three spoken languages the caller's own words are in.
#
# A returning caller whose records say Spanish may speak only English, and
# the model, though told to switch to English the moment they answer in
# English, can still call set_caller_language('es-ES') and carry on in
# Spanish. So the tool checks the request against the caller's recent words
# and records the language they are speaking when the evidence is clear.
#
# Deliberately conservative, correcting only an unmistakable mismatch:
#   * evidence is distinct function words from short lists, counted over the
#     last few caller turns (newest first), never a guess from one word;
#   * a language needs three or more distinct markers and the requested one
#     none at all; anything weaker leaves the model's choice alone;
#   * naming the requested language ("can we continue in Spanish?") always
#     wins, whatever language the request itself is spoken in;
#   * a first-time Spanish caller transcribed by en-US ASR comes through
#     mangled ("persona for Favor"): one stray English word, far below the
#     threshold, so that case is untouched.
# Words shared by the languages (a, no, me, si, de, la, en, es, que, un) are
# left out of every list.
# ---------------------------------------------------------------------------
_LANGUAGE_MARKERS = {
    'en': frozenset({
        'the', 'is', 'are', 'am', 'was', 'i', 'im', 'my', 'you', 'your', 'we',
        'what', 'and', 'please', 'can', 'could', 'would', 'to', 'with', 'about',
        'this', 'that', 'it', 'its', 'have', 'need', 'want', 'thank', 'thanks',
        'yes', 'yeah', 'hello', 'hi', 'name', 'call', 'calling', 'like', 'do',
        'does', 'dont', 'for', 'of', 'on', 'in', 'just', 'speak', 'talk', 'help',
        'how', 'there', 'here', 'sure', 'great', 'listening',
    }),
    'es': frozenset({
        'hola', 'gracias', 'por', 'favor', 'quiero', 'necesito', 'hablar', 'con',
        'una', 'el', 'los', 'las', 'estoy', 'tengo', 'mi', 'buenas', 'buenos',
        'bueno', 'ayuda', 'llamo', 'nombre', 'como', 'puedo', 'podemos', 'puede',
        'usted', 'esta', 'este', 'sobre', 'para', 'pero', 'tambien', 'soy',
        'senor', 'senora', 'gustaria', 'continuar', 'del', 'muy', 'bien', 'hay',
    }),
    'fr': frozenset({
        'bonjour', 'merci', 'je', 'suis', 'voudrais', 'parler', 'avec', 'une',
        'le', 'les', 'mon', 'oui', 'il', 'vous', 'plait', 'aide', 'appelle',
        'besoin', 'est', 'pour', 'mais', 'aussi', 'madame', 'monsieur', 'allo',
        'nous', 'pouvons', 'continuer',
    }),
}
_LANGUAGE_NAMES = {
    'en': frozenset({'english', 'ingles', 'anglais'}),
    'es': frozenset({'spanish', 'espanol', 'castellano', 'espagnol'}),
    'fr': frozenset({'french', 'frances', 'francais'}),
}
_LANGUAGE_CODE = {'en': 'en-US', 'es': 'es-ES', 'fr': 'fr-FR'}
_LANGUAGE_DISPLAY = {'en': 'English', 'es': 'Spanish', 'fr': 'French'}
_MIN_MARKERS = 3


# Negators that turn a language name into a rejection: "I don't speak
# Spanish", "no hablo inglés", "pas en français". Folded forms (apostrophes
# are dropped by _fold, so "don't" is "dont").
_LANGUAGE_NEGATORS = frozenset({
    'not', 'no', 'never', 'dont', 'doesnt', 'cant', 'cannot', 'wont', 'isnt',
    'nunca', 'pas', 'jamais', 'ni',
})


_CLAUSE_BREAK = re.compile(r"[,;:.!?\u2026\u2014\u2013]+")


def _recent_caller_turns(raw_data, max_turns=3) -> list:
    """The caller's most recent turns, newest first; each turn is a list of
    clauses (split at punctuation before folding), each clause a list of
    folded words. Clauses matter for negation: in "I don't speak English,
    Spanish please" the "don't" belongs to English only."""
    if not isinstance(raw_data, dict):
        return []
    log = raw_data.get('call_log') or raw_data.get('raw_call_log') or []
    if not isinstance(log, list):
        return []
    turns = []
    for entry in reversed(log):
        if not isinstance(entry, dict) or entry.get('role') != 'user':
            continue
        content = entry.get('content')
        if not isinstance(content, str) or not content.strip():
            continue
        clauses = [_fold(c).split() for c in _CLAUSE_BREAK.split(content)]
        clauses = [c for c in clauses if c]
        if clauses:
            turns.append(clauses)
        if len(turns) >= max_turns:
            break
    return turns


def _window(turns, min_words=8) -> list:
    """Newest turns, oldest dropped once there are enough words to judge
    (a list of clauses)."""
    clauses, n = [], 0
    for turn in turns:
        clauses.extend(turn)
        n += sum(len(c) for c in turn)
        if n >= min_words:
            break
    return clauses


# "No" and "non" answer as often as they negate. Followed by a subject they
# are the answer, and what follows is the caller's own statement: "No I want
# English please", unpunctuated as ASR gives it, asks for English. (A
# negator after the subject still counts: "No I don't want English".)
_ANSWER_NEGATORS = frozenset({'no', 'non'})
_SUBJECTS = frozenset({'i', 'im', 'id', 'ill', 'ive', 'we', 'yo', 'je', 'nous'})


def _language_stance(clauses) -> tuple:
    """(asked, rejected): language families the caller names as wanted, and
    names as rejected. A name is rejected when a negator precedes it in the
    same clause with no other language name in between ("I don't speak
    English, Spanish please": English rejected, Spanish asked; "no hablo
    ingles": English rejected)."""
    asked, rejected = set(), set()
    for clause in clauses:
        for i, word in enumerate(clause):
            family = next((f for f, names in _LANGUAGE_NAMES.items() if word in names), None)
            if family is None:
                continue
            negated = False
            for j in range(i - 1, -1, -1):
                prev = clause[j]
                if any(prev in names for names in _LANGUAGE_NAMES.values()):
                    break
                if prev in _LANGUAGE_NEGATORS:
                    negated = not (prev in _ANSWER_NEGATORS and clause[j + 1] in _SUBJECTS)
                    break
            (rejected if negated else asked).add(family)
    return asked, rejected


def _clearly_other_language(clauses, family: str, rejected: set):
    """The one other language these clauses clearly show when the requested
    ``family`` has no marker in them; never a language the caller rejects."""
    vocab = {w for c in clauses for w in c}
    counts = {fam: len(vocab & markers) for fam, markers in _LANGUAGE_MARKERS.items()}
    if counts[family]:
        return None
    clear = [fam for fam, n in counts.items()
             if fam != family and fam not in rejected and n >= _MIN_MARKERS]
    return clear[0] if len(clear) == 1 else None


def _language_the_caller_is_speaking(raw_data, requested: str):
    """The primary tag ('en'/'es'/'fr') the caller's words clearly show when
    it contradicts ``requested``; None when the request stands (agrees, is
    asked for by name, is outside the three languages, or the evidence is
    not clear).

    The newest turn is judged on its own first, so a caller who has just
    switched ("I need help with billing" after a Spanish turn) is not held to
    their older turns; the short multi-turn window is the fallback when the
    newest turn alone is too thin. A language the caller names as rejected
    ("I don't speak English") is never the correction, however many of its
    words the rejection itself contains.
    """
    family = (requested or '').split('-')[0].lower()
    if family not in _LANGUAGE_MARKERS:
        return None
    turns = _recent_caller_turns(raw_data)
    if not turns:
        return None
    window = _window(turns)
    asked, rejected = _language_stance(window)
    if family in asked:
        return None
    return (_clearly_other_language(turns[0], family, rejected)
            or _clearly_other_language(window, family, rejected))


# Words that make a language name a request to use it: "in Spanish please",
# "hablo español". Without one of them the name may be about anything ("my
# Spanish textbook never arrived").
_LANGUAGE_CUES = frozenset({
    'in', 'en', 'speak', 'speaks', 'speaking', 'prefer', 'hablo', 'habla', 'hablar',
    'prefiero', 'parle', 'parler', 'prefere',
})


def _leading_language(clauses, at_least: int):
    """The one language with ``at_least`` distinct markers in these clauses
    and more than twice as many as any other, or None."""
    vocab = {w for c in clauses for w in c}
    counts = sorted(((len(vocab & markers), fam)
                     for fam, markers in _LANGUAGE_MARKERS.items()), reverse=True)
    (top, family), (second, _) = counts[0], counts[1]
    return family if top >= at_least and top > 2 * second else None


def _language_asked_for(clauses):
    """The one language these clauses ask to use, or None."""
    asked, _ = _language_stance(clauses)
    if len(asked) != 1:
        return None
    family = next(iter(asked))
    for clause in clauses:
        named = [i for i, w in enumerate(clause) if w in _LANGUAGE_NAMES[family]]
        if named and (len(clause) <= 3 or set(clause[:named[0]]) & _LANGUAGE_CUES):
            return family
    return None


def _language_heard(raw_data):
    """The language tag ('en-US'/'es-ES'/'fr-FR') this conversation is in,
    read from the transcript, for a caller leaving triage before the model
    recorded one. None when the caller has said nothing or it does not show.

    Strongest evidence first: a language the caller asks to use; their own
    words when those are clear; the language we have been answering them in
    (a Spanish caller transcribed as English comes through as "persona for
    Favor", but the model heard them and answered in Spanish); their few
    words when they are few; and last our opening, which only says what we
    expected before they spoke.
    """
    turns = _recent_caller_turns(raw_data)
    if not turns:
        return None
    window = _window(turns)
    replies, opening, heard_caller = [], [], False
    for entry in raw_data.get('call_log') or raw_data.get('raw_call_log') or []:
        if not isinstance(entry, dict) or not isinstance(entry.get('content'), str):
            continue
        if entry.get('role') == 'user' and entry['content'].strip():
            heard_caller = True
        elif entry.get('role') == 'assistant':
            (replies if heard_caller else opening).append(_fold(entry['content']).split())
    family = (
        _language_asked_for(turns[0]) or _language_asked_for(window)
        or _leading_language(turns[0], _MIN_MARKERS)
        or _leading_language(window, _MIN_MARKERS)
        or next((fam for fam in (_leading_language([said], 2) for said in reversed(replies))
                 if fam), None)
        or _leading_language(window, 1)
        or _leading_language(opening, 2)
    )
    return _LANGUAGE_CODE.get(family)


CONFIRM_QUESTION = (
    "Just to be sure I have this right: do you want to wait for a person? "
    "Say yes for a person, or no for our automated assistant right now."
)
CONFIRM_REASK = (
    "Sorry, I want to get this right. Please just say the word person, or "
    "the word assistant."
)

# The questions we put to the caller ourselves, in the language triage speaks
# with them. Handed English to translate, the model translates it loosely or
# not at all, so a Spanish or French caller can hear the yes/no question in
# English. Each keeps the English one's shape:
# the person first, yes for a person, no for the assistant, and the words
# the answer reader knows (persona/personne, asistente/assistant).
_CONFIRM_QUESTIONS = {
    'en': CONFIRM_QUESTION,
    'es': ("Para asegurarme de que lo entendí bien: ¿quiere esperar a una persona? "
           "Diga sí para una persona, o no para nuestro asistente automático ahora mismo."),
    'fr': ("Pour être sûr d'avoir bien compris : voulez-vous attendre une personne ? "
           "Dites oui pour une personne, ou non pour notre assistant automatique tout de suite."),
}
_CONFIRM_REASKS = {
    'en': CONFIRM_REASK,
    'es': ("Disculpe, quiero entenderlo bien. Por favor, diga solo la palabra persona, "
           "o la palabra asistente."),
    'fr': ("Pardon, je veux être sûr de bien comprendre. Dites simplement le mot personne, "
           "ou le mot assistant."),
}


def _callers_language(global_data) -> str:
    """'es', 'fr' or 'en': the language set_caller_language recorded for
    this caller, for what we say to them ourselves. English when none is
    recorded, as the conversation is."""
    code = str((global_data or {}).get('caller_language') or '')
    family = code.split('-')[0].strip().lower()
    return family if family in ('es', 'fr') else 'en'


def _confirm_question(global_data) -> str:
    return _CONFIRM_QUESTIONS[_callers_language(global_data)]


def _confirm_reask(global_data) -> str:
    return _CONFIRM_REASKS[_callers_language(global_data)]


def _said_before_answer(raw_data):
    """What our side said just before the caller's newest turn, oldest
    first: the question that turn answers. A caller turn split in two
    ("Yes." then "I would...") is one answer, so the walk passes the run of
    caller turns at the end first. None when the transcript has no words of
    ours there."""
    if not isinstance(raw_data, dict):
        return None
    log = raw_data.get('call_log') or raw_data.get('raw_call_log') or []
    if not isinstance(log, list):
        return None

    def _text(entry):
        content = entry.get('content') if isinstance(entry, dict) else None
        return content.strip() if isinstance(content, str) else ''

    entries = [e for e in log if isinstance(e, dict) and _text(e)
               and e.get('role') in ('user', 'assistant')]
    i = len(entries)
    while i and entries[i - 1].get('role') == 'assistant':
        i -= 1   # said after the answer (a filler before the tool call)
    if not i:
        return None
    while i and entries[i - 1].get('role') == 'user':
        i -= 1
    ours = []
    while i and entries[i - 1].get('role') == 'assistant':
        ours.append(_text(entries[i - 1]))
        i -= 1
    return ' '.join(reversed(ours)) or None


def _last_question(text: str) -> str:
    """The last sentence in ``text`` that asks something."""
    questions = re.findall(r"[^.!?¿]*\?", text or '')
    return questions[-1].strip() if questions else ''


def _option_order(text: str):
    """The options in the order the last sentence naming either one names
    them, as ('HUMAN', 'AI') or ('AI', 'HUMAN'). None unless that sentence
    names both: an earlier mention ("Our assistant can help right away.
    Would you prefer a person or the assistant?") is not the list offered,
    and a closing question naming one option offers no list."""
    for sentence in reversed(re.split(r'[.!?¿¡]+', text or '')):
        words = _fold(sentence).split()
        person = next((i for i, w in enumerate(words) if w in _OFFER_PERSON_TERMS), None)
        machine = next((i for i, w in enumerate(words) if w in _AI_TERMS), None)
        if person is None and machine is None:
            continue
        if person is None or machine is None:
            return None
        return ('HUMAN', 'AI') if person < machine else ('AI', 'HUMAN')
    return None


def _read_confirmation_answer(utterance: str, asked: str | None = None) -> str:
    """Read the caller's answer to CONFIRM_QUESTION.

    Returns 'HUMAN', 'AI' or 'UNRESOLVED'. Polarity alone (any negator
    means "no") would send "a person, not the AI" and "no, I want a human"
    to the assistant, and "the second one please" (the assistant, in the
    question asked) to a queue. So a named option wins over polarity, an
    ordinal picks by position in the question, polarity alone decides only
    when no option is named, and a turn naming both options is UNRESOLVED:
    the caller is asked once more, in two words, rather than guessed at.

    ``asked`` is what our side said before the answer (_said_before_answer).
    A bare yes or no answers the question actually asked, and the model
    doesn't always ask ours: it may read our "do you want to wait for a
    person?" and then add "do you want the automated assistant right now?",
    after which "Yes" picks neither. So yes and no count only when the last
    question asked names the person alone, and an ordinal only when what
    was said names both options, in the order said. Without it (None), our
    own question's shape applies: yes for the person, the person first.
    """
    if asked is None:
        yes_means, order = 'HUMAN', ('HUMAN', 'AI')
    else:
        question = set(_fold(_last_question(asked)).split())
        person_only = bool(question & _OFFER_PERSON_TERMS) and not question & _AI_TERMS
        yes_means = 'HUMAN' if person_only else None
        order = _option_order(asked)
    no_means = 'AI' if yes_means else None
    raw = (utterance or '').strip()
    # "No problem", "no worries", "not a problem" agree ("Sure. No
    # problem."); they are not a "no".
    raw = re.sub(r"\b(?:no|not a)\s+(?:problem|worries)\b", "okay", raw, flags=re.I)
    # A leading answer-word (optionally "no thanks" / "no problem") followed
    # by punctuation ("No, the assistant", "No problem, a person") answers
    # the yes/no and then names the choice; the choice wins.
    leading_no = re.match(
        r"^(no|nope|nah|non)(\s+(problem|thanks|thank you|worries))?\s*[,.!;:]+\s*", raw, re.I)
    if leading_no:
        rest = raw[leading_no.end():].strip()
        if not rest:
            return no_means or 'UNRESOLVED'
        raw = rest
    ordered = _fold(raw).split()
    tokens = set(ordered)
    if not tokens:
        return 'UNRESOLVED'

    def _negation(term_set, exclude_index=None):
        """('IMMEDIATE', idx) when a negator sits right before the option (at
        most an article between: "not a person", "not the assistant"),
        ('NEARBY', None) when one is within four words but not attached ("I
        don't mind the assistant", "no quiero una persona", which may be
        acceptance or rejection), else ('NONE', None). ``exclude_index`` is
        the position of a negator already attached to the other option, so
        "not the assistant, a person" does not read its "not" twice."""
        for i, tok in enumerate(ordered):
            if tok in term_set:
                lo = max(0, i - 4)
                if i >= 1 and ordered[i - 1] in _NEGATORS and i - 1 != exclude_index:
                    return 'IMMEDIATE', i - 1
                if (i >= 2 and ordered[i - 1] in _ARTICLES
                        and ordered[i - 2] in _NEGATORS and i - 2 != exclude_index):
                    return 'IMMEDIATE', i - 2
                nearby = any(
                    ordered[j] in _NEGATORS and j != exclude_index for j in range(lo, i))
                return ('NEARBY' if nearby else 'NONE'), None
        return 'NONE', None

    names_human = bool(tokens & _HUMAN_TERMS)
    names_ai = bool(tokens & _AI_TERMS)
    # Attached negators are claimed first, so the shared "not" in "not the
    # assistant, a person" belongs to the assistant alone.
    neg_human, idx_human = _negation(_HUMAN_TERMS) if names_human else ('NONE', None)
    neg_ai, idx_ai = _negation(_AI_TERMS) if names_ai else ('NONE', None)
    if names_human and names_ai:
        neg_human, _ = _negation(_HUMAN_TERMS, exclude_index=idx_ai)
        neg_ai, _ = _negation(_AI_TERMS, exclude_index=idx_human)
    if names_human and not names_ai:
        if neg_human == 'IMMEDIATE':
            return 'AI'
        return 'UNRESOLVED' if neg_human == 'NEARBY' else 'HUMAN'
    if names_ai and not names_human:
        if neg_ai == 'IMMEDIATE':
            return 'HUMAN'
        return 'UNRESOLVED' if neg_ai == 'NEARBY' else 'AI'
    if names_human and names_ai:
        # Both named: one attached rejection decides only when the other
        # option carries no negation at all ("a person, not the AI"). A
        # nearby negation on the other option ("not the assistant, but I
        # don't want a person either") means neither was accepted: ask.
        if neg_human == 'IMMEDIATE' and neg_ai == 'NONE':
            return 'AI'
        if neg_ai == 'IMMEDIATE' and neg_human == 'NONE':
            return 'HUMAN'
        return 'UNRESOLVED'
    # No option named: a question back answers nothing ("wait, what?").
    if '?' in raw:
        return 'UNRESOLVED'
    # Then ordinals, only in a short pick ("the first one"), as
    # _picks_by_position reads them: "can I ask something first" and "this is
    # the first time I've called" pick nothing. Then plain yes/no.
    short = len(ordered) <= 5
    if short and tokens & _FIRST_TERMS and not tokens & _SECOND_TERMS:
        return order[0] if order else 'UNRESOLVED'
    if short and tokens & _SECOND_TERMS and not tokens & _FIRST_TERMS:
        return order[1] if order else 'UNRESOLVED'
    if tokens & _NEGATORS:
        return no_means or 'UNRESOLVED'
    # A leading "wait" is an interjection ("wait, can I ask something"),
    # not "I'll wait".
    yes_words = set(ordered[1:]) if ordered[0] == 'wait' and len(ordered) > 1 else tokens
    if yes_words & _WAIT_TERMS:
        return 'HUMAN'
    if yes_words & _YES_TERMS:
        return yes_means or 'UNRESOLVED'
    return 'UNRESOLVED'


def _turn_names(text: str) -> str:
    """What one caller turn names: 'PERSON' (a person and nothing else, with
    no negation anywhere in it), 'AMBIGUOUS', 'MACHINE' (only the machine,
    no negation), or 'NOTHING'. It does not decide which way an ambiguous
    turn points; that is asked (see _human_request_evidence)."""
    # A negation in a sentence of its own that is about something else says
    # nothing on who should help: "My order never arrived. Can I talk to a
    # real person?" asks for a person. A short one still counts ("No. I
    # would prefer to stay with the automated system").
    # So does one about being connected at all: "No, please don't transfer
    # me. I was just asking what a representative can do."
    kept = []
    for sentence in re.split(r'[.?!;]+', text or ''):
        folded = _fold(sentence).split()
        about_the_choice = set(folded) & (_HUMAN_TERMS | _AI_TERMS | _CONNECTING_TERMS)
        if about_the_choice or len(folded) <= 3 or not set(folded) & _NEGATORS:
            kept.extend(folded)
    words = kept
    tokens = set(words)
    if tokens & _HUMAN_TERMS:
        # A turn that names a person and either names the machine or carries
        # a negation is the correction shape: "I don't want to wait for a
        # person, the assistant is fine", "actually not a person". "person"
        # is in the sentence, but the caller is withdrawing the request.
        # Deciding which way such a turn points is the judgement this gate
        # refuses to make (see _human_request_evidence), so it reports the
        # ambiguity, and the caller is asked a yes/no question instead,
        # whose answer a word list can read.
        # The caller's own device named beside the person, with no
        # negation, is the thing that is broken: "my computer keeps
        # crashing, get me somebody who can fix it" asks for a person. "I'd
        # prefer the robot over a human" names both options.
        if _helper_terms(words) or tokens & _NEGATORS:
            return 'AMBIGUOUS'
        return 'PERSON'
    if tokens & _AI_TERMS:
        # Only the machine was named. With no negator anywhere in the turn
        # that reads as choosing it ("the AI is fine"). With one it may be a
        # rejection ("not the AI") or a "no" to the person that then names
        # the machine ("No. I would prefer to stay with the automated
        # system"), and reading the latter as a request queues a caller who
        # has just declined a person. Telling those apart is the judgement
        # this gate refuses to make, so it neither guesses nor waves the
        # model's guess through: it asks.
        return 'AMBIGUOUS' if tokens & _NEGATORS else 'MACHINE'
    return 'NOTHING'


# Words about being connected, to anyone: a negation in a sentence with one
# of these is about the choice even when it names neither option.
_CONNECTING_TERMS = frozenset({
    'transfer', 'connect', 'speak', 'talk', 'put', 'wait', 'hold', 'prefer',
    'rather', 'queue',
    'transferir', 'transfiera', 'pasar', 'hablar', 'esperar', 'prefiero', 'cola',
    'transferer', 'parler', 'attendre', 'prefere', 'passer',
})

# The machine terms that are also things a caller owns and phones about: "my
# computer keeps crashing" is a problem, not a word on who should help. Only
# when it is theirs: "the robot is fine" is the assistant.
_DEVICE_TERMS = frozenset({'computer', 'machine', 'robot', 'maquina', 'ordinateur'})
_OWNERS = frozenset({'my', 'our', 'mi', 'mis', 'nuestro', 'nuestra', 'mon', 'ma', 'mes', 'notre'})


def _helper_terms(words) -> set:
    """The machine terms in a folded turn that name the assistant: all of
    them except a device the caller calls their own."""
    return {w for i, w in enumerate(words)
            if w in _AI_TERMS
            # "my computer", "my new work computer"
            and not (w in _DEVICE_TERMS and set(words[max(i - 3, 0):i]) & _OWNERS)}


# Asking to be put through to someone, in any of the three languages (over
# folded text: no accents or punctuation). With one of these in what the
# caller said, the model fetching a person is a reading of their words;
# without one it is a guess. Phrases, because the words alone are also how
# problems are described: "my headphones won't connect", "the bank transfer
# failed", "the upgrade put me on the wrong plan".
_REACH_PHRASES = re.compile('|'.join((
    r'\b(speak|speaking|talk|talking) (to|with)\b',
    r'\b(connect|transfer|escalate) me\b',
    r'\b(put|patch|get) me through\b',
    r'\bput me (in|into|on) (\w+ ){0,4}(queue|line)\b',
    r'\bhablar con\b',
    r'\b(pongame|ponme|paseme|comuniqueme) con\b',
    r'\b(comuniqueme|comunicarme|paseme|pasarme|transfierame|transferirme|conecteme|conectarme)\b',
    r'\bparler (a|au|aux|avec)\b',
    r'\b(passez|passer|mettez|mettre|transferez|transferer) moi\b',
    r'\bme (passer|mettre|transferer|joindre)\b',
)))


def _asked_to_be_put_through(raw_data) -> bool:
    """Whether any caller turn asks to speak to, or be put through to,
    someone: "I need to speak with support, please"."""
    return any(_REACH_PHRASES.search(_fold(turn)) for turn in _caller_turns(raw_data))


def _spoke_for_the_assistant(raw_data) -> bool:
    """Whether anything the caller said this call speaks for the assistant
    or against a person: a correction-shaped turn ("I don't need a real
    person, just the hours"), or one naming the assistant itself ("actually
    the assistant is fine"). The model's unbacked reading that they want a
    person does not stand against either; they are asked."""
    global_data = (raw_data or {}).get('global_data', {}) or {}
    if global_data.get('person_declined_after'):
        # They said no to a person when we asked.
        return True
    for turn in _caller_turns(raw_data):
        named = _turn_names(turn)
        if named == 'AMBIGUOUS':
            return True
        if named == 'MACHINE' and _helper_terms(_fold(turn).split()):
            return True
    return False


def _names_a_position(text: str) -> bool:
    """Whether the turn has an ordinal in it at all ('first', 'second')."""
    tokens = set(_fold(text or '').split())
    return bool(tokens & (_FIRST_TERMS | _SECOND_TERMS))


def _picks_by_position(text: str) -> bool:
    """'The first one', 'the second please': an option picked by its place in
    our question. Short and not a question: "First, how long would I have
    to wait?" and "this is the first time I've called" pick nothing."""
    return (_names_a_position(text) and '?' not in (text or '')
            and len(_fold(text or '').split()) <= 5)


# Words that can stand around a helper in a request that names no need:
# "I'd like to talk to the automated assistant, please", "una persona por
# favor", "je voudrais parler à quelqu'un". Anything outside this list and
# the helper terms (an order, a bill, a product) is a need.
_HELPER_REQUEST_FILLER = _ARTICLES | frozenset({
    # English
    'i', 'id', 'im', 'want', 'would', 'like', 'to', 'talk', 'speak', 'with',
    'please', 'just', 'me', 'can', 'could', 'get', 'put', 'through', 'connect',
    'prefer', 'rather', 'real', 'actual', 'live', 'your', 'you', 'yes',
    'ok', 'okay', 'thanks', 'thank', 'go', 'let', 'automatic',
    # The model often writes the reason about the caller: "caller wants
    # the assistant", "needs a person".
    'caller', 'customer', 'wants', 'wanted', 'asks', 'asked', 'asking', 'for',
    'need', 'needs', 'help', 'requests', 'requested', 'speaking', 'talking',
    'request', 'requesting', 'wish', 'wishes', 'only', 'directly',
    # Spanish
    'por', 'favor', 'quiero', 'quisiera', 'hablar', 'con', 'gustaria',
    'prefiero', 'al', 'si', 'pasame', 'paseme', 'gracias',
    'quiere', 'pide', 'cliente', 'ayuda', 'solicita', 'solicito', 'desea',
    'deseo', 'solo', 'directamente',
    # French
    # "s'il vous plaît" folds to s / il / vous / plait (elision split).
    'je', 'voudrais', 'veux', 'parler', 'avec', 'au', 'sil', 's', 'il', 'vous',
    'plait', 'prefere', 'prefererais', 'reel', 'reelle', 'oui', 'merci',
    'veut', 'demande', 'client', 'souhaite', 'seulement',
})

# The assistant as someone to talk to. Narrower than _AI_TERMS, which also
# holds machine words a caller may need help with ("help using a computer",
# "my robot vacuum"): those name a need, not a helper.
_ASSISTANT_TERMS = frozenset({
    'assistant', 'asistente', 'ai', 'ia', 'bot', 'chatbot', 'automated',
    'automatico', 'automatica', 'automatique', 'automate', 'virtual', 'virtuel',
    'virtuelle',
})
_HELPERS = _HUMAN_TERMS | _ASSISTANT_TERMS
# The assistant's full name in two words: AI, but neither word alone is
# ("artificial grass").
_AI_PHRASES = (('artificial', 'intelligence'), ('inteligencia', 'artificial'),
               ('intelligence', 'artificielle'))
# "Use the assistant" asks for it; "help using the AI" or "using a
# computer" is something to get help with. A use verb counts as filler only
# right before a helper and not right after a help word.
_USE_VERBS = frozenset({'use', 'using', 'usar', 'utilizar', 'utiliser', 'utilise'})
_HELP_WORDS = frozenset({'help', 'ayuda', 'aide'})


def _names_only_a_helper(text: str) -> bool:
    """Whether a request names who the caller wants (a person, the
    assistant) and nothing about what the call is for: "the automated
    assistant, please" says nothing about the need."""
    words = _fold(text or '').split()
    for first, second in _AI_PHRASES:
        i = 0
        while i < len(words) - 1:
            if words[i] == first and words[i + 1] == second:
                words[i:i + 2] = ['ai']
            i += 1
    if not any(w in _HELPERS for w in words):
        return False
    for i, word in enumerate(words):
        if word in _HELPERS or word in _HELPER_REQUEST_FILLER:
            continue
        if word in _USE_VERBS and (i == 0 or words[i - 1] not in _HELP_WORDS):
            following = next((w for w in words[i + 1:] if w not in _ARTICLES), '')
            if following in _HELPERS:
                continue
        return False
    return True


def _human_request_evidence(raw_data) -> str:
    """Did the caller's last turn name an option at all?

    Returns 'CONFIRMED' (the turn talks about a person and nothing else),
    'AMBIGUOUS' (a person is named alongside the machine or a negation: the
    correction shape; ask, don't guess), 'ABSENT' (no person was named), or
    'UNAVAILABLE' (no transcript; defer).

    This deliberately does not decide which option the caller picked.
    Keyword-and-polarity parsing gets that wrong in too many ways:
    comparisons ("the AI over a human"), corrections ("I wanted a human
    before, but..."), post-target negation ("a human isn't what I want"),
    explanations that mention the rejected option ("get me a person, the bot
    is useless"), and every phrasing in three languages that nobody has
    enumerated yet. Each fix buys one sentence and leaves the shape of the
    problem intact, because deciding intent from free speech is not a job a
    word list can hold.

    So the gate answers only the question it can answer. It exists to stop
    a caller who says "I would prefer" (cut off mid-answer, no option named)
    being routed to a hold queue on a guess.

    Where an explicit choice matters, the answer is a structured one (a
    DTMF digit, or an enum the tool validates), not more parsing. That is
    what _connect_caller does with it: a caller's words that name nothing
    get a yes/no question whose answer can be read, and an earlier request
    the model cites is checked against the transcript before it counts.
    """
    utterance = _last_caller_utterance(raw_data)
    if not utterance:
        return 'UNAVAILABLE'
    named = _turn_names(utterance)
    if named == 'PERSON':
        return 'CONFIRMED'
    if named == 'AMBIGUOUS':
        return 'AMBIGUOUS'
    return 'ABSENT'


def _caller_turns(raw_data) -> list:
    """Everything the caller said, oldest first, per the platform's call_log."""
    if not isinstance(raw_data, dict):
        return []
    log = raw_data.get('call_log') or raw_data.get('raw_call_log') or []
    if not isinstance(log, list):
        return []
    return [entry['content'].strip() for entry in log
            if isinstance(entry, dict) and entry.get('role') == 'user'
            and isinstance(entry.get('content'), str) and entry['content'].strip()]


# Asking to be called back, as opposed to calling back ("I'll call back later")
# or a call back that is owed ("my callback", and see _CALLBACK_COMPLAINTS).
_CALLBACK_REQUEST = re.compile(r'\b(?:' + '|'.join((
    r'(?:call|ring|phone) (?:me|us) back', r'a call back', r'(?<!my )(?<!your )(?<!the )callback',
    r'llam(?:enme|eme|ame)', r'me (?:llamen|llame|llaman|pueden llamar|puede llamar|podrian llamar|podria llamar)',
    r'(?:volver|vuelvan|vuelva) a llamar(?:me)?', r'devolver(?:me)? la llamada', r'que me llamen',
    r'rappele[rz](?: moi)?', r'me rappeler', r'etre rappelee?',
)) + r')\b')
_CALLBACK_COMPLAINTS = frozenset({
    'never', 'didnt', 'dont', 'doesnt', 'hasnt', 'havent', 'wasnt', 'not', 'nobody', 'supposed',
    'said', 'told', 'promised', 'missed', 'nunca', 'nadie', 'no', 'dijeron', 'dijo', 'prometieron',
    'jamais', 'pas', 'personne', 'dit', 'promis', 'devait',
})


def _asked_for_callback(raw_data) -> bool:
    """Whether the caller has asked, on any turn, to be called back."""
    for turn in _caller_turns(raw_data):
        for clause in _CLAUSE_BREAK.split(turn):
            words = _fold(clause)
            if _CALLBACK_REQUEST.search(words) and not _CALLBACK_COMPLAINTS & set(words.split()):
                return True
    return False


def _cited_request_stands(raw_data, cited: str, after: int = 0) -> bool:
    """The model says the caller asked for a person earlier and quotes them.
    It counts only if the quote is in a caller turn, that whole turn asks for
    a person and nothing else (the PERSON reading, so a negation the quote
    left out still counts against it), and nothing the caller said since
    names an option; a later word on it supersedes the earlier one.

    The model proposes the evidence, the transcript decides: the model can
    cite, but not invent, a request. Reading only the latest turn would miss
    a call that opens with "I'm looking to talk to a real person" and goes on
    to describe the problem.

    ``after`` is how many caller turns to skip: a request made before the
    caller declined a person to our yes/no question does not count.
    """
    words = _fold(cited or '').split()
    if len(words) < 2 or not set(words) & _HUMAN_TERMS:
        return False
    needle = f" {' '.join(words)} "
    turns = _caller_turns(raw_data)
    for i in range(len(turns) - 1, max(after, 0) - 1, -1):
        if needle in f" {' '.join(_fold(turns[i]).split())} ":
            return (_turn_names(turns[i]) == 'PERSON'
                    and all(_turn_names(t) == 'NOTHING' and not _picks_by_position(t)
                            for t in turns[i + 1:]))
    return False


# A fragment of the mandated choice question (the offer_transfer step's, and
# the one we ask ourselves). Matching on the tail avoids depending on the
# department name, which varies per queue.
_OFFER_MARKERS = (
    "to start helping you right now",
    "speak with someone on our",
)
# The question as the model translates it has no fixed wording: "¿Te gustaría
# hablar con alguien de nuestro equipo de ventas... o prefieres que nuestro
# asistente automático comience a ayudarte?" A question that names both
# options is the choice in any language. 'team' words count as the person
# side here (only here: in a caller's turn "the team" names nobody).
_OFFER_PERSON_TERMS = _HUMAN_TERMS | frozenset({
    'team', 'member', 'equipo', 'miembro', 'equipe', 'membre',
})


def _puts_the_choice(text: str) -> bool:
    """Whether an assistant turn puts the connection choice to the caller.

    Matched on the English markers alone, a Spanish offer is never seen as
    made, so every answer to it reads as no answer and the router asks its
    own question again and again."""
    if any(m in text.lower() for m in _OFFER_MARKERS):
        return True
    tokens = set(_fold(text).split())
    return '?' in text and bool(tokens & _OFFER_PERSON_TERMS) and bool(tokens & _AI_TERMS)


def _replies_since_offer(raw_data):
    """``(asked, replies)``: whether the connection choice has been put to
    the caller, and what they have said since it was last put (newest
    first)."""
    if not isinstance(raw_data, dict):
        return False, []
    log = raw_data.get('call_log') or raw_data.get('raw_call_log') or []
    replies = []
    for entry in reversed(log if isinstance(log, list) else []):
        if not isinstance(entry, dict):
            continue
        content = entry.get('content')
        content = content if isinstance(content, str) else ''
        if entry.get('role') == 'assistant' and _puts_the_choice(content):
            return True, replies
        if entry.get('role') == 'user' and content.strip():
            replies.append(content.strip())
    return False, []


def _offer_question(global_data) -> str:
    """The connection choice as a yes/no question that still names both
    outcomes (the step's rule: never offer just one). Asked by us when the
    model skipped the offer, so the answer is ours to read."""
    department = (global_data.get('department')
                  or global_data.get('routed_department') or '').strip()
    language = _callers_language(global_data)
    if language == 'es':
        team = _TEAMS_ES.get(department.lower()) or (
            f"nuestro equipo de {department}" if department else "nuestro equipo")
        return (
            f"¿Le gustaría hablar con alguien de {team}? Puede que tenga que "
            "esperar un poco. Diga sí para una persona, o no para que nuestro "
            "asistente automático empiece a ayudarle ahora mismo."
        )
    if language == 'fr':
        team = _TEAMS_FR.get(department.lower()) or (
            f"notre équipe {department}" if department else "notre équipe")
        return (
            f"Souhaitez-vous parler à quelqu'un de {team} ? Cela peut demander "
            "une courte attente. Dites oui pour une personne, ou non pour que "
            "notre assistant automatique commence à vous aider tout de suite."
        )
    team = f"our {department} team" if department else "our team"
    return (
        f"Would you like to speak with someone on {team}? That might mean a "
        "short wait. Say yes for a person, or no for our automated assistant "
        "to start helping you right now."
    )


# The seeded queues' teams by name; any other queue is named as it is.
_TEAMS_ES = {
    'sales': 'nuestro equipo de ventas',
    'support': 'nuestro equipo de soporte',
    'billing': 'nuestro equipo de facturación',
}
_TEAMS_FR = {
    'sales': 'notre équipe commerciale',
    'support': "notre équipe d'assistance",
    'billing': 'notre équipe de facturation',
}


# What the model keeps when a transfer tool asks instead of transferring.
NOT_CONNECTED_YET = (
    "NOT_CONNECTED: no transfer has been made and the caller is still with "
    "you. They have to answer one question first. After they reply, whatever "
    "they say, call transfer_to_human: it reads their answer and connects "
    "them to whichever they chose, a person or the assistant. Until it has, "
    "do not tell them they are being connected or ask them to hold."
)


def question_put(result) -> str:
    """The question an _ask_the_caller result has the model ask; any other
    result's response as it is."""
    if not isinstance(result.response, dict):
        return result.response
    prompt = result.response.get('tool_prompt', '')
    return prompt[prompt.index('"') + 1:prompt.rindex('"')]


def _ask_the_caller(raw_data, question: str, attempts: int) -> FunctionResult:
    """Put a yes/no question to the caller and read their answer on the
    next transfer call. ``attempts``
    counts questions asked. An answer to it that still cannot be read gets
    a person; it is not asked again. How many turns the caller had spoken
    when it was put is kept, so their silence after it is not read as an
    answer (_confirmation_unanswered)."""
    result = FunctionResult()
    # Two parts, so the state outlives the sentence. With the question alone
    # as the result, a caller who talks over it (a "thank you" to the "one
    # moment" before it is enough) leaves the model with a call to a tool
    # named "transfer" and nothing saying no transfer was made. One time in
    # three it then tells the caller they are being connected, turn after
    # turn, and never calls the tool again.
    result.set_tool_response(
        tool_result=NOT_CONNECTED_YET,
        tool_prompt=f'Ask the caller this, in these words and nothing else: "{question}"',
    )
    # And the question plays whole: what the caller says during it is
    # delivered after it.
    result.no_barge_next_response()
    result.update_global_data({
        'human_confirm_pending': True,
        'human_confirm_attempts': attempts,
        'human_confirm_spoken': _caller_turn_count(raw_data),
    })
    return result


_THANKS_ONLY = frozenset({
    'thank you', 'thanks', 'thank you very much', 'thank you so much',
    'thanks a lot', 'ok thank you', 'okay thank you', 'ok thanks', 'okay thanks',
    'gracias', 'muchas gracias', 'vale gracias', 'ok gracias',
    'merci', 'merci beaucoup', 'ok merci', "d'accord merci",
})
_THANKS_ONLY_FOLDED = None


def _only_thanks(utterance: str) -> bool:
    """Whether the caller's turn is a thank-you and nothing else. Said to the
    "one moment" before a question that cannot be talked over, it reaches us
    after the question and answers nothing."""
    global _THANKS_ONLY_FOLDED
    if _THANKS_ONLY_FOLDED is None:
        _THANKS_ONLY_FOLDED = frozenset(' '.join(_fold(t).split()) for t in _THANKS_ONLY)
    return ' '.join(_fold(utterance or '').split()) in _THANKS_ONLY_FOLDED


def _standing_request(raw_data, args) -> str:
    """The caller's words asking for a person, if that request still stands:
    the model's citation (``caller_words``) or the request recorded when we
    asked them which team (``person_request``), each checked against the
    transcript by _cited_request_stands. '' when neither stands. Nothing
    said before the caller declined a person to our yes/no question counts
    (``person_declined_after``)."""
    global_data = (raw_data or {}).get('global_data', {}) or {}
    try:
        after = int(global_data.get('person_declined_after') or 0)
    except (TypeError, ValueError):
        after = 0
    for cited in ((args or {}).get('caller_words'), global_data.get('person_request')):
        if cited and _cited_request_stands(raw_data, cited, after):
            return cited
    return ''


def _department_menu(queues) -> str:
    """'Billing, Sales or Support' from the floor's queues."""
    names = [q.get('display_name') or q['slug'] for q in queues]
    if len(names) > 1:
        return ', '.join(names[:-1]) + ' or ' + names[-1]
    return names[0] if names else ''


def _department_was_asked(raw_data, queues) -> bool:
    """Whether we already asked which department: an assistant question that
    names at least two of this floor's departments ("is it billing, sales,
    or support?")."""
    if not isinstance(raw_data, dict):
        return False
    log = raw_data.get('call_log') or raw_data.get('raw_call_log') or []
    names = [
        [n for n in (' '.join(_fold(q.get('slug') or '').split()),
                     ' '.join(_fold(q.get('display_name') or '').split())) if n]
        for q in queues
    ]
    for entry in log if isinstance(log, list) else []:
        if not isinstance(entry, dict) or entry.get('role') != 'assistant':
            continue
        content = entry.get('content')
        if not isinstance(content, str) or '?' not in content:
            continue
        said = f" {' '.join(_fold(content).split())} "
        if sum(1 for options in names if any(f" {n} " in said for n in options)) >= 2:
            return True
    return False


def _ask_for_department(queues, recorded: str) -> FunctionResult:
    """Ask a caller leaving triage which team, once. ``recorded`` is their
    request for a person, kept as call state so the answer ("billing" names
    no option) does not get them asked whether they want a person."""
    question = f"So I get you to the right team: is this about {_department_menu(queues)}?"
    result = FunctionResult(
        f'Ask the caller this, in the language of the call: "{question}" '
        "Then call transfer_to_human again whatever they say: with the "
        "department they name, or with no department if they name none. Do "
        "not ask which department a second time."
    )
    result.update_global_data({'department_asked': True, 'person_request': recorded})
    return result


def _line_is_down(hook_data) -> bool:
    """True when a hangup_hook request says the caller's line is gone.

    Only an explicit false counts: a missing or unreadable channel_active
    leaves the call alone (the watchdog's caps still back it up), because
    acting on a handoff's hook would hang up a caller who is still there.
    """
    active = (hook_data or {}).get('channel_active')
    if isinstance(active, str):
        return active.strip().lower() == 'false'
    return active is False


def _fillers(en, es, fr):
    """A tool's fillers keyed by language code: the platform says the ones
    for the language the AI is speaking. Every agent a caller can reach
    speaks English, Spanish and French (add_language), and a filler is said
    word for word, not translated by the model."""
    return {'en-US': en, 'es-ES': es, 'fr-FR': fr}

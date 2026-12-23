"""Calling the caller back: the receptionist's schedule_callback tool.

The model passes on when, as the caller put it. The backend works out the
moment, stores it and returns the words for it
(backend/app/services/callback_schedule.py), and the caller hears that time
back. It is stored before they are asked, so one who hangs up on the question
is still called; asked for another time, the same callback moves.
"""
import requests

from backend_link import BACKEND_URL, _internal_auth
from caller_speech import (
    _asked_for_callback,
    _callers_language,
    _caller_turn_count,
    _fold,
    _last_caller_utterance,
    _mid_silence,
    _silence_step,
    _spoken_turns,
)
from signalwire.core.function_result import FunctionResult

DAYS = ['today', 'tomorrow', 'monday', 'tuesday', 'wednesday', 'thursday',
        'friday', 'saturday', 'sunday']

DESCRIPTION = (
    "Arrange for us to call this caller back at the number they are on. Use "
    "it as soon as they ask to be called back or say they can't talk now, "
    "whatever the call is about: no department is needed first. Not for "
    "a caller who wants a person now: that is transfer_to_human. It tells "
    "you what to say."
)

PARAMETERS = {
    "day": {"type": "string", "enum": DAYS,
            "description": "The day they asked for. Leave out if they named none."},
    "time": {
        "type": "string",
        "description": (
            "The time they asked for, 24-hour HH:MM: 'three in the afternoon' is "
            "'15:00'. For a rough time: morning '09:00', afternoon '14:00', "
            "evening '17:00', any time that day '09:00'. Leave out if they named none."
        ),
    },
    "in_minutes": {
        "type": "integer",
        "description": "Instead of a day and time, when they said how long from "
                       "now: 'in an hour' is 60.",
    },
    "reason": {
        "type": "string",
        "description": "What the call is about, in a few words, in English for our "
                       "staff. Empty if they have not said.",
    },
    "customer_name": {"type": "string", "description": "The caller's name as they said it"},
    "answer": {
        # The first value is there to be picked: given only yes and no, the
        # model sent yes on the call that had not read a time back yet.
        "type": "string", "enum": ["not asked yet", "yes", "no"],
        "description": "What they said to the time you read back: 'yes' if it suits "
                       "them, 'no' if they said anything against it or asked for "
                       "another, 'not asked yet' if you have not read one back.",
    },
}

_WORDS = {
    'en': {
        'booked': "We'll call you back {when}, at this number. Does that work for you?",
        'booked_soon': "We'll call you back at this number as soon as someone is free. "
                       "Does that work for you?",
        'when': "When would be a good time to call you back?",
        'time': "What time would suit you?",
        'past': "That time has already gone by today. What time would suit you?",
        'goodbye': "You're all set. We'll talk to you then. Goodbye.",
        'again_later': "No problem, we'll try again later. Goodbye.",
        'cannot': "I'm sorry, I can't arrange a callback right now. Would you like to "
                  "speak with someone on our team instead?",
    },
    'es': {
        'booked': "Le llamaremos {when}, a este número. ¿Le parece bien?",
        'booked_soon': "Le llamaremos a este número en cuanto alguien esté disponible. "
                       "¿Le parece bien?",
        'when': "¿Cuándo le vendría bien que le llamemos?",
        'time': "¿A qué hora le vendría bien?",
        'past': "Esa hora ya ha pasado hoy. ¿A qué hora le vendría bien?",
        'goodbye': "Perfecto, le llamaremos entonces. Adiós.",
        'again_later': "No hay problema, volveremos a llamar más tarde. Adiós.",
        'cannot': "Lo siento, ahora mismo no puedo programar una llamada. ¿Quiere hablar "
                  "con alguien de nuestro equipo?",
    },
    'fr': {
        'booked': "Nous vous rappellerons {when}, à ce numéro. Cela vous convient ?",
        'booked_soon': "Nous vous rappellerons à ce numéro dès que quelqu'un sera "
                       "disponible. Cela vous convient ?",
        'when': "Quand souhaitez-vous que nous vous rappelions ?",
        'time': "À quelle heure cela vous conviendrait-il ?",
        'past': "Cette heure est déjà passée aujourd'hui. À quelle heure cela vous "
                "conviendrait-il ?",
        'goodbye': "C'est noté, nous vous rappellerons à ce moment-là. Au revoir.",
        'again_later': "Pas de problème, nous rappellerons plus tard. Au revoir.",
        'cannot': "Désolé, je ne peux pas programmer de rappel pour le moment. Souhaitez-vous "
                  "parler à quelqu'un de notre équipe ?",
    },
}
# Replies that are plain agreement or refusal whatever the model made of them.
_YESES = frozenset(
    'yes yeah yep yup sure ok okay perfect great good fine works thanks thank bye goodbye '
    'si claro vale perfecto bien gracias adios oui parfait bien merci revoir'.split())
_AROUND_YES = frozenset(
    'that thats it its sounds will do for me you very much so a lot and have day '
    'que me parece esta muy muchas eso cest ca me va tres daccord accord au'.split())
_NOES = frozenset({'no', 'nope', 'nah', 'non'})


def _ask(outcome, question, then=''):
    return FunctionResult(
        f'{outcome} Say only this, then wait for them: "{question}"{then}')


def _goodbye(line):
    result = FunctionResult(
        f'The call is ending. Say only this, and nothing after it: "{line}"',
        post_process=True)
    result.hangup()
    return result


def _minutes(value):
    """0 when none was given or it is not a number (the model wrote words):
    the caller is then asked when."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _agreed(answer, said):
    """Whether the caller took the time read back: True, False, or None when
    neither the model nor their own words say."""
    words = _fold(said).split()
    if words and all(w in _NOES for w in words):
        return False
    if answer in ('yes', 'no'):
        return answer == 'yes'
    if _YESES & set(words) and all(w in _YESES or w in _AROUND_YES for w in words):
        return True
    return None


def _just_asked_when(raw_data):
    """Whether the caller's last words answer a question about when to call
    them: the model sometimes asks it before calling the tool."""
    turns = _spoken_turns(raw_data)
    while turns and turns[-1][0] == 'user':
        turns.pop()
    asked = []
    while turns and turns[-1][0] == 'assistant':
        asked.append(_fold(turns.pop()[1]))
    asked = ' '.join(asked)
    return any(w in asked for w in ('call you back', 'callback', 'llam', 'rappel')) \
        and bool({'when', 'time', 'cuando', 'hora', 'quand', 'heure'} & set(asked.split()))


def _save(global_data, body):
    """``(spoken time or None, None)``, or ``(None, code)`` when it was not
    saved."""
    try:
        res = requests.post(
            f"{BACKEND_URL}/api/internal/callbacks", auth=_internal_auth(), timeout=5,
            json={'call_db_id': global_data.get('call_db_id'), 'ctk': global_data.get('ctk'), **body})
        answer = res.json() if res.status_code in (200, 422) else {}
        if res.status_code == 200:
            return answer.get('spoken'), None
        print(f"schedule_callback: not saved: HTTP {res.status_code} {answer.get('code')}", flush=True)
        return None, answer.get('code') or 'FAILED'
    except Exception as exc:
        print(f"schedule_callback: not saved: {exc}", flush=True)
        return None, 'FAILED'


def before_routing(raw_data):
    """For the tools that send a caller somewhere else: what to do instead when
    the caller asked to be called back and that is not finished, else None.
    Told in its description to leave such a caller to schedule_callback,
    the model still routed one who then sat on hold, saying "no, a callback is
    fine". Once a call: a caller who then wants to be connected is connected."""
    global_data = (raw_data or {}).get('global_data') or {}
    booked = global_data.get('callback_booked')
    if booked:
        # Any tool may be the one called on their "yes, thanks": that still
        # ends the call. Anything more than an answer goes where it was going.
        said = _last_caller_utterance(raw_data)
        answered = _caller_turn_count(raw_data) > int(booked.get('turns') or 0)
        agreed = _agreed(None, said)
        if agreed is None and _asked_for_callback({'call_log': [{'role': 'user', 'content': said}]}):
            agreed = True
        if not answered or agreed is None:
            return None
        return handle({'answer': 'yes' if agreed else 'no'}, raw_data)
    if global_data.get('callback_when_asked') or not _asked_for_callback(raw_data):
        return None
    result = _ask(
        "Not done: this caller asked to be called back. If they have said when, call "
        "schedule_callback now with that and say nothing first. If not:",
        _WORDS[_callers_language(global_data)]['when'],
        " Then call schedule_callback with what they say. If any time will do, call it "
        "with no day or time.")
    result.update_global_data({'callback_when_asked': True})
    return result


def handle(args, raw_data):
    if _mid_silence(raw_data):
        return _silence_step(raw_data)
    global_data = (raw_data or {}).get('global_data') or {}
    words = _WORDS[_callers_language(global_data)]
    turns = _caller_turn_count(raw_data)
    day, time = str(args.get('day') or '').lower(), str(args.get('time') or '')
    # The model also writes "not asked yet" where a day or time would go.
    asked = [day if day in DAYS else '', time if any(c.isdigit() for c in time) else '',
             _minutes(args.get('in_minutes'))]
    named = any(asked)
    booked = global_data.get('callback_booked') or {}
    if named and not asked[2]:
        # "Tomorrow", then "three"; or a booked time, then "make it four" or
        # "Friday instead". What they left out is what they said before.
        said_before = booked.get('asked') or [global_data.get('callback_day') or '', '', 0]
        asked[0] = asked[0] or said_before[0]
        asked[1] = asked[1] or said_before[1]
    # A callback we placed: the person who answered may be anyone.
    placed = bool(global_data.get('callback'))

    if booked and (not named or asked == booked.get('asked')):
        if turns <= int(booked.get('turns') or 0):
            return FunctionResult(
                "The callback is saved. The caller has not answered you yet: wait for them.")
        agreed = _agreed(args.get('answer'), _last_caller_utterance(raw_data))
        if agreed is None:
            return FunctionResult(
                "Did that time suit them? Call schedule_callback again with answer 'yes' or "
                "'no', and the new day or time if they gave one.")
        if not agreed:
            return _ask("That time does not suit them.", words['time'],
                        " Then call schedule_callback with what they say.")
        return _goodbye(words['goodbye'])

    if not named and not placed and not global_data.get('callback_when_asked') \
            and not _just_asked_when(raw_data):
        result = _ask("Not arranged yet.", words['when'],
                      " Then call schedule_callback with what they say. If any time "
                      "will do, call it with no day or time.")
        result.update_global_data({'callback_when_asked': True})
        return result

    when, code = _save(global_data, {
        'day': asked[0], 'time': asked[1], 'in_minutes': asked[2] or None,
        'reason': args.get('reason') or global_data.get('reason'),
        'customer_name': args.get('customer_name') or global_data.get('customer_name'),
        'queue_id': global_data.get('routed_department') or global_data.get('department'),
        'language': global_data.get('caller_language'),
    })
    # Whatever comes of it, the request has been taken up: a caller who now
    # wants a person is not asked when to call them (before_routing).
    taken_up = {'callback_when_asked': True}
    if code in ('NEEDS_TIME', 'PAST'):
        result = _ask("Not arranged yet.", words['time' if code == 'NEEDS_TIME' else 'past'],
                      " Then call schedule_callback with what they say.")
        result.update_global_data({**taken_up, 'callback_day': asked[0]})
        return result
    if code == 'INVALID':
        result = FunctionResult(
            "Not arranged: we can call back within the next seven days, given a day from the "
            "list and a time as HH:MM. Call schedule_callback again with those, or ask the "
            "caller for a time in the next week.")
        result.update_global_data(taken_up)
        return result
    if code:
        result = _ask("Not arranged, and it can't be.", words['cannot'],
                      " If they would, call transfer_to_human.")
        result.update_global_data(taken_up)
        return result
    if placed and not named:
        return _goodbye(words['again_later'])
    result = _ask(
        "Saved.", words['booked'].format(when=when) if when else words['booked_soon'],
        " The call stays open until you call schedule_callback again, so answer their "
        "reply with that call and no words of your own: their answer, 'yes' or 'no', and "
        "any other day or time they ask for. It gives you the goodbye and hangs up.")
    result.update_global_data({'callback_booked': {'asked': asked, 'turns': turns}})
    return result

"""Whole triage calls, run through the SDK's CallSimulator.

The other tests in this directory call one handler with a hand-built request.
These run the real triage agent's tools in order, checked the way the platform
checks them: a tool the current step does not offer does not run, and each
result's actions (global data, context and step changes) carry into the next
call. That is where a flow breaks without any single handler being wrong: a
tool offered in the wrong step, a result that lands the caller in the wrong
step, or one that tells the model to call a tool it does not have there.

What the simulator does not do: run a model, or put gather questions. The
model's part is written out here (which tool it calls, with what), so these
prove what our code does with a sensible model, not what a model will do.

The backend is replaced by a recorder, so nothing here reaches a database.
"""
import base64
import itertools
import json
import os
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

main_agent = pytest.importorskip(
    'main_agent',
    reason='needs the signalwire SDK; runs in the agents image',
)
# No skip here: with main_agent importable, a missing simulator means the
# agents image predates the pinned SDK, and skipping would report a pass
# with none of these flows run.
try:
    from signalwire import testing  # noqa: E402
except ImportError as missing:  # pragma: no cover
    raise ImportError(
        'signalwire.testing (CallSimulator) is missing: this image has an SDK '
        'older than ai-agents/requirements.txt pins. Rebuild the agents image '
        '(docker compose build ai-agents).'
    ) from missing

from test_transfer_confirmation import QUEUES  # noqa: E402

GREETING = 'Hello! This is Sam. May I have your name, please?'
CHOICE = ('Would you like to speak with someone on our team, which might mean '
          'a short wait, or our automated assistant right now?')

_serial = itertools.count(1)


class _Backend:
    """Stands in for every HTTP call the agent makes, and keeps them."""

    def __init__(self):
        self.requests = []

    def record(self, method, url, **kwargs):
        path = url.split('?')[0].split('://', 1)[-1]
        path = path[path.index('/'):] if '/' in path else '/'
        self.requests.append((method.upper(), path, kwargs.get('json')))
        return _Reply()

    def decisions(self):
        """The transfers recorded with the backend: (target, department, evidence)."""
        return [(body['target'], body['department'], body['evidence'])
                for _, path, body in self.requests
                if path.endswith('/transfer-decision')]


class _Reply:
    status_code = 200
    ok = True
    text = '{}'

    def json(self):
        return {}

    def raise_for_status(self):
        pass


@pytest.fixture
def backend(monkeypatch):
    import requests
    recorder = _Backend()
    # A plain function, so it binds as a method and takes the session first.
    monkeypatch.setattr(
        requests.Session, 'request',
        lambda session, method, url, **kwargs: recorder.record(method, url, **kwargs))

    # The agent reports a transfer to the backend on a thread of its own.
    # Run it in line, so a decision is recorded before a test looks for it
    # and a second one cannot arrive after the test has counted.
    class _InLine:
        def __init__(self, target=None, daemon=None, args=(), kwargs=None, name=None):
            self._run = lambda: target(*args, **(kwargs or {}))

        def start(self):
            self._run()

    monkeypatch.setattr(main_agent.threading, 'Thread', _InLine)
    return recorder


def _no_gates(gate, sim, args):
    """No tool in these flows has a semantic gate. Without this the
    simulator passes every gate, so one added later, which on a live call
    could stop a caller reaching the assistant or a person, would go
    unnoticed here. A flow that expects a gate must answer it itself."""
    raise AssertionError(
        f"unexpected semantic gate {gate.get('id')!r}: {gate.get('question')!r}")


@pytest.fixture
def call(backend):
    """Start a simulated call to triage, after its greeting.

    Each call has its own id. The SDK answers a repeated tool_call_id with
    the first attempt's result (a transport retry must not run a tool
    twice), and the simulator's ids are built from the call id, so two
    calls sharing one would read each other's results.
    """
    agent = main_agent.CallCenterTriageAgent()
    main_agent.configure_triage_queues(agent, QUEUES)

    def start():
        n = next(_serial)
        sim = testing.CallSimulator(
            agent,
            call_id=f'flow-{os.getpid()}-{n}',
            global_data={'call_db_id': 900000 + n},
            request_fields={'caller_id_num': '+15551234567'},
            # A result that names a tool the step does not offer fails the test.
            check_tool_mentions=True,
            gates=_no_gates,
        )
        sim.agent_says(GREETING)
        return sim

    return start


def _transfers(outcome):
    """Whether a tool result hands the call on (a SWML transfer action)."""
    return any('SWML' in action for action in outcome.actions)


def _queue_handoff(outcome):
    """Where a transfer to a person sends the call: (path, the context
    carried in the URL). The backend reads the caller's intake from that
    context when SignalWire does not pass global data along."""
    swml = next(action['SWML'] for action in outcome.actions if 'SWML' in action)
    dest = next(verb['transfer']['dest'] for verb in swml['sections']['main']
                if 'transfer' in verb)
    url = urlsplit(dest)
    ctx = parse_qs(url.query)['ctx'][0]
    return url.path, json.loads(base64.b64decode(ctx))


def _route(department, reason):
    """route_to_department's arguments, as a model fills them."""
    return {'department': department, 'reason': reason, 'product': '', 'problem': reason}


def _person(department, reason=''):
    """transfer_to_human's arguments, as a model fills them."""
    return {'department': department, 'reason': reason, 'reason_english': reason}


def _routed(sim, said, department, reason):
    """A caller who gives their name and need, routed by the model."""
    sim.caller(said)
    sim.call('set_caller_language', {'language': 'en-US'})
    return sim.call('route_to_department', _route(department, reason))


# -- what each step lets the model do -------------------------------------------

def test_the_assistant_cannot_be_reached_before_a_department_is_chosen(call, backend):
    sim = call()
    sim.caller('Just give me the assistant.')
    outcome = sim.call('transfer_to_ai_specialist', {})
    assert outcome.ran is False and outcome.blocked_by == 'step'
    assert backend.decisions() == []
    assert (sim.context, sim.step) == ('default', 'greeting')


def test_routing_records_the_language_the_caller_speaks_and_carries_on(call, backend):
    sim = call()
    sim.caller('Dana. My router is broken and I need help.')
    sim.call('route_to_department', _route('support', 'router is broken'))
    assert (sim.context, sim.step) == ('support', 'offer_transfer')
    assert sim.global_data['caller_language'] == 'en-US'
    assert [body['language'] for _, path, body in backend.requests
            if path.endswith('/caller-language')] == ['en-US']


def test_a_transfer_carries_the_language_it_recorded(call, backend):
    """A caller who asks for a person before any language was recorded: the
    queue is told the language they speak, not left to assume English."""
    sim = call()
    sim.caller('Hola, necesito ayuda con mi factura. Quiero hablar con una persona, por favor.')
    outcome = sim.call('transfer_to_human', _person('billing', 'help with an invoice'))
    assert outcome.ran and _transfers(outcome)
    _, carried = _queue_handoff(outcome)
    assert carried['caller_language'] == 'es-ES'


def test_a_language_the_model_recorded_is_left_alone(call, backend):
    sim = call()
    sim.caller('Dana. My router is broken and I need help.')
    sim.call('set_caller_language', {'language': 'de-DE'})
    sim.call('route_to_department', _route('support', 'router is broken'))
    assert sim.global_data['caller_language'] == 'de-DE'


def test_a_department_we_do_not_have_leaves_the_caller_where_they_are(call):
    sim = call()
    outcome = _routed(sim, 'Dana. I need a locksmith.', 'locksmiths', 'needs a locksmith')
    assert 'UNKNOWN_DEPARTMENT' in outcome.response
    assert (sim.context, sim.step) == ('default', 'greeting')


# -- a caller who says what they need -------------------------------------------

def test_a_stated_need_goes_straight_to_the_person_or_assistant_choice(call):
    sim = call()
    _routed(sim, 'Dana. My router keeps dropping the connection.',
            'support', 'router keeps dropping the connection')
    assert (sim.context, sim.step) == ('support', 'offer_transfer')
    offered = sim.offered()
    assert 'transfer_to_human' in offered and 'transfer_to_ai_specialist' in offered
    # Nothing is left to ask about, so nothing is offered to skip.
    assert 'skip_intake' not in offered
    assert sim.global_data['intake_given'] == {
        'issue_summary': 'router keeps dropping the connection'}


def test_choosing_the_assistant_hands_the_call_to_the_specialist(call, backend):
    sim = call()
    _routed(sim, 'Dana. My router keeps dropping the connection.',
            'support', 'router keeps dropping the connection')
    sim.agent_says(CHOICE)
    sim.caller('The assistant is fine.')
    outcome = sim.call('transfer_to_ai_specialist', {'department': 'support'})
    assert outcome.ran and _transfers(outcome)
    assert backend.decisions() == [('ai_specialist', 'support', 'NAMED_ASSISTANT')]
    # What the caller said they need travels with them.
    assert 'router keeps dropping the connection' in sim.global_data['intake_notes']


def test_choosing_a_person_queues_the_caller_with_what_they_said(call, backend):
    sim = call()
    _routed(sim, 'Dana. I was double charged on my invoice.',
            'billing', 'double charged on invoice')
    sim.agent_says(CHOICE)
    sim.caller('A person please.')
    outcome = sim.call('transfer_to_human', _person('billing', 'double charged'))
    assert outcome.ran and _transfers(outcome)
    assert backend.decisions() == [('human_queue', 'billing', 'CONFIRMED')]
    path, carried = _queue_handoff(outcome)
    assert path == '/api/queues/billing/route'
    assert carried['intake'] == {'billing_issue': 'double charged on invoice'}
    assert carried['preferred_handling'] == 'human'
    # The hand-off's data is applied once the agent has said its last line.
    sim.agent_says("I'll connect you with a representative right now.")
    assert sim.global_data['intake'] == {'billing_issue': 'double charged on invoice'}


def test_an_answer_naming_neither_option_gets_a_person_without_another_question(call, backend):
    sim = call()
    _routed(sim, 'Dana. My router keeps dropping the connection.',
            'support', 'router keeps dropping the connection')
    sim.agent_says(CHOICE)
    sim.caller("Hmm, I don't know.")
    outcome = sim.call('transfer_to_human', _person('support'))
    assert _transfers(outcome)
    assert [d[:2] for d in backend.decisions()] == [('human_queue', 'support')]


# -- a caller who does not ------------------------------------------------------

def test_a_caller_who_will_not_say_why_is_asked_once_then_routed(call):
    sim = call()
    sim.caller("It's Dana.")
    sim.call('set_caller_language', {'language': 'en-US'})
    asked = sim.call('route_to_department', _route('support', ''))
    assert 'What do you need help with today?' in asked.response
    assert sim.context == 'default'
    sim.agent_says('What do you need help with today?')
    sim.caller('Just put me through to support.')
    again = sim.call('route_to_department', _route('support', ''))
    assert 'What do you need help with today?' not in again.response
    assert (sim.context, sim.step) == ('support', 'offer_transfer')


def test_asking_for_a_person_first_costs_two_questions_at_most(call, backend):
    """Which team, then why they are calling, each once, then the queue. The
    caller is never asked whether they really want a person."""
    sim = call()
    sim.caller('A real person, please.')
    sim.call('set_caller_language', {'language': 'en-US'})

    which_team = sim.call('transfer_to_human', _person(''))
    assert 'Billing, Sales or Support' in which_team.response
    assert not _transfers(which_team)
    sim.agent_says('So I get you to the right team: is this about Billing, Sales or Support?')
    sim.caller('Support.')

    why = sim.call('transfer_to_human', _person('support'))
    assert 'What do you need help with today?' in why.response
    assert not _transfers(why)
    assert sim.global_data['person_promised'] is True
    sim.agent_says('What do you need help with today?')
    sim.caller('My router is dead.')

    done = sim.call('transfer_to_human', _person('support', 'router is dead'))
    assert _transfers(done)
    assert [d[:2] for d in backend.decisions()] == [('human_queue', 'support')]
    # They never left triage's opening steps: no department intake was run.
    assert sim.context == 'default'


# -- a request the platform sends twice -----------------------------------------

def test_a_resent_transfer_request_does_not_transfer_twice(call, backend):
    """SignalWire sends a tool request again, with the same tool_call_id,
    after a timeout or a failed connection. The second one must get the
    first one's answer, not queue the caller again."""
    sim = call()
    _routed(sim, 'Dana. I was double charged on my invoice.',
            'billing', 'double charged on invoice')
    sim.agent_says(CHOICE)
    sim.caller('A person please.')
    args = _person('billing', 'double charged')
    body = {
        'function': 'transfer_to_human',
        'argument': {'parsed': [args]},
        'call_id': sim.call_id,
        'tool_call_id': f'{sim.call_id}-resent',
        'global_data': dict(sim.global_data),
        'call_log': list(sim.call_log),
        'caller_id_num': '+15551234567',
    }
    first = sim.agent.on_function_call('transfer_to_human', args, dict(body))
    second = sim.agent.on_function_call('transfer_to_human', args, dict(body))
    assert backend.decisions() == [('human_queue', 'billing', 'CONFIRMED')]
    as_dict = lambda r: r.to_dict() if hasattr(r, 'to_dict') else r  # noqa: E731
    assert as_dict(first) == as_dict(second)


# -- a caller who wants to be called back -----------------------------------------

@pytest.fixture
def booking(backend, monkeypatch):
    """What the backend answers when a callback is saved, and what it was sent."""
    import callback_booking

    class _Saved:
        sent, answer = [], (200, {'spoken': 'tomorrow at 3 PM Eastern time'})

        def post(self, url, json=None, **kwargs):
            if not url.endswith('/api/internal/callbacks'):
                return _Reply()
            self.sent.append(json)
            status, body = self.answer
            return type('R', (), {'status_code': status, 'json': lambda _: body})()

    saved = _Saved()
    saved.sent = []
    monkeypatch.setattr(callback_booking.requests, 'post', saved.post)
    return saved


def _hung_up(outcome):
    return any('hangup' in json.dumps(action) for action in outcome.actions)


TOMORROW = {'day': 'tomorrow', 'time': '15:00', 'reason': 'late parcel'}


def test_a_callback_is_saved_then_read_back_then_the_call_ends(call, booking):
    sim = call()
    sim.caller('Dana here. Can someone call me back tomorrow at three about my late parcel?')
    outcome = sim.call('schedule_callback', TOMORROW)
    assert outcome.ran and "call you back tomorrow at 3 PM Eastern time" in outcome.response
    assert (booking.sent[0]['day'], booking.sent[0]['time'], booking.sent[0]['reason']) \
        == ('tomorrow', '15:00', 'late parcel')
    assert booking.sent[0]['language'] == 'en-US'
    sim.agent_says("We'll call you back tomorrow at 3 PM Eastern time. Does that work for you?")
    sim.caller('Yes, thanks.')
    assert _hung_up(sim.call('schedule_callback', {**TOMORROW, 'answer': 'yes'}))
    assert len(booking.sent) == 1


def test_a_different_time_moves_the_callback_and_is_read_back_again(call, booking):
    sim = call()
    sim.caller('Can you call me back tomorrow at three?')
    sim.call('schedule_callback', TOMORROW)
    sim.agent_says('Does that work for you?')
    sim.caller('Make it four.')
    outcome = sim.call('schedule_callback', {'time': '16:00'})
    assert 'Does that work' in outcome.response and not _hung_up(outcome)
    assert [(b['day'], b['time']) for b in booking.sent] == [('tomorrow', '15:00'), ('tomorrow', '16:00')]


def test_a_no_with_no_other_time_is_asked_for_one_not_said_goodbye_to(call, booking):
    sim = call()
    sim.caller('Can you call me back tomorrow at three?')
    sim.call('schedule_callback', TOMORROW)
    sim.agent_says('Does that work for you?')
    # Twice over: a second refusal is not agreement either.
    for said in ("Actually, that won't work.", 'No.'):
        sim.caller(said)
        outcome = sim.call('schedule_callback', {**TOMORROW, 'answer': 'no'})
        assert 'What time would suit you?' in outcome.response and not _hung_up(outcome)
        sim.agent_says('What time would suit you?')


@pytest.mark.parametrize('said,args,ends', [
    ("Hmm, I'm at work then.", {}, False),         # nobody said yes: ask the model
    ('No.', {'answer': 'yes'}, False),             # the model misread a plain no
    ('Okay, great.', {}, True),
    ("No, that's fine.", {'answer': 'yes'}, True),
])
def test_the_call_ends_only_on_agreement(call, booking, said, args, ends):
    sim = call()
    sim.caller('Can you call me back tomorrow at three?')
    sim.call('schedule_callback', TOMORROW)
    sim.agent_says('Does that work for you?')
    sim.caller(said)
    assert _hung_up(sim.call('schedule_callback', args)) is ends


def test_a_time_the_model_fills_with_words_is_no_time(call, booking):
    """Live: time "not asked yet" on the caller's refusal, sent to be booked."""
    sim = call()
    sim.caller('Can you call me back tomorrow at three?')
    sim.call('schedule_callback', TOMORROW)
    sim.agent_says('Does that work for you?')
    sim.caller("Actually, that won't work for me.")
    outcome = sim.call('schedule_callback', {'day': 'tomorrow', 'time': 'not asked yet', 'answer': 'no'})
    assert 'What time would suit you?' in outcome.response and len(booking.sent) == 1


def test_a_caller_the_model_already_asked_is_not_asked_again(call, booking):
    booking.answer = (200, {'spoken': None})
    sim = call()
    sim.caller('Could somebody call me back?')
    sim.agent_says('Just to confirm, what day and time would you like us to call you back?')
    sim.caller("Whenever, it doesn't matter.")
    assert 'as soon as someone is free' in sim.call('schedule_callback', {'answer': 'not asked yet'}).response


def test_a_day_and_then_a_time_are_put_together(call, booking):
    booking.answer = (422, {'code': 'NEEDS_TIME'})
    sim = call()
    sim.caller('Can you call me back tomorrow?')
    assert 'What time would suit you?' in sim.call('schedule_callback', {'day': 'tomorrow'}).response
    booking.answer = (200, {'spoken': 'tomorrow at 3 PM Eastern time'})
    sim.agent_says('What time would suit you?')
    sim.caller('Three.')
    sim.call('schedule_callback', {'time': '15:00'})
    assert (booking.sent[-1]['day'], booking.sent[-1]['time']) == ('tomorrow', '15:00')


def test_a_caller_who_names_no_time_is_asked_once(call, booking):
    booking.answer = (200, {'spoken': None})
    sim = call()
    sim.caller('Could somebody call me back about my order please?')
    assert 'When would be a good time' in sim.call(
        'schedule_callback', {'in_minutes': 'a while'}).response
    assert booking.sent == []
    sim.agent_says('When would be a good time to call you back?')
    sim.caller('Whenever, it does not matter.')
    assert 'as soon as someone is free' in sim.call('schedule_callback', {}).response


def test_a_callback_that_could_not_be_saved_is_not_promised(call, booking):
    booking.answer = (500, {})
    sim = call()
    sim.caller('Can you call me back tomorrow at three?')
    outcome = sim.call('schedule_callback', TOMORROW)
    assert "can't arrange a callback" in outcome.response and "We'll call you" not in outcome.response
    assert 'callback_booked' not in sim.global_data
    # They take the person offered instead: not asked when to call them.
    sim.agent_says('Would you like to speak with someone on our team instead?')
    sim.caller('Yes, please, a person.')
    assert 'call you back' not in sim.call(
        'transfer_to_human', {'reason_english': 'late parcel', 'reason': 'late parcel'}).response


@pytest.mark.parametrize('said,asked', [
    ('Could somebody call me back?', True),
    ('No. A callback is fine.', True),
    ('No, a call back is fine.', True),
    ("I can't talk now, can I get a callback tomorrow?", True),
    ('¿Me pueden llamar mañana?', True),
    ('No, llámeme más tarde.', True),
    ('Pouvez-vous me rappeler demain ?', True),
    ("You said you'd call me back and nobody did.", False),
    ('Nobody ever called me back.', False),
    ("I'm calling about my callback.", False),
    ("I'll call back later.", False),
    ("Please don't call me back.", False),
    ('Can you call the warehouse for me?', False),
])
def test_what_counts_as_asking_to_be_called_back(said, asked):
    from caller_speech import _asked_for_callback
    assert _asked_for_callback({'call_log': [{'role': 'user', 'content': said}]}) is asked


def test_a_caller_who_asked_for_a_callback_is_not_routed_past_it(call, booking):
    """Live, 2026-12-23: routed to billing on "could somebody call me back?",
    then queued, saying "no, a callback is fine" to the hold music."""
    booking.answer = (200, {'spoken': None})
    sim = call()
    sim.caller('Omar Haddad here. I have a question about my bill. Could somebody call me back?')
    outcome = sim.call('route_to_department', {'department': 'billing', 'reason': 'bill question'})
    assert 'When would be a good time to call you back?' in outcome.response
    sim.agent_says('When would be a good time to call you back?')
    sim.caller("Whenever, it doesn't matter.")
    assert 'as soon as someone is free' in sim.call(
        'schedule_callback', {'reason': 'bill question', 'answer': 'not asked yet'}).response
    assert booking.sent[0]['reason'] == 'bill question'
    # The next call: "yes, thanks" was routed too, into the queue.
    sim.agent_says('Does that work for you?')
    sim.caller('Yes. Thanks.')
    assert _hung_up(sim.call('route_to_department', {'department': 'billing', 'reason': 'bill question'}))


@pytest.mark.parametrize('said,ends', [
    ('Yes, that works.', True), ('No, a callback is fine.', True), ('Okay, bye.', True),
    ('No.', False), ('Actually, can I talk to somebody in billing now?', False),
])
def test_after_a_booking_only_an_answer_to_it_ends_the_call(call, booking, said, ends):
    sim = call()
    sim.caller('Can you call me back tomorrow at three?')
    sim.call('schedule_callback', TOMORROW)
    sim.agent_says('Does that work for you?')
    sim.caller(said)
    assert _hung_up(sim.call('route_to_department', {'department': 'billing', 'reason': 'bill'})) is ends


def test_a_caller_who_changes_their_mind_about_a_callback_is_connected(call, booking):
    sim = call()
    sim.caller('Can someone call me back about my bill?')
    sim.call('route_to_department', {'department': 'billing', 'reason': 'bill question'})
    sim.agent_says('When would be a good time to call you back?')
    sim.caller('Actually, I can talk now. Just put me through.')
    outcome = sim.call('route_to_department', {'department': 'billing', 'reason': 'bill question'})
    assert 'call you back' not in outcome.response and booking.sent == []

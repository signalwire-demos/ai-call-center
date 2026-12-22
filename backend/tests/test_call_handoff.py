"""What a call leaves behind when it changes hands.

Translation and the Assist sidecar run on the caller's leg for the agent on
the call, so both stop when that agent goes (a return, a transfer or a
dropped line). Otherwise the translation keeps running (and billing), the
next agent gets the translation notice though they speak the caller's
language, and their Assist panel reuses the previous agent's sidecar (that
agent's prompt, coaching routed to that agent's screen, their choice of Off).
"""
import json

import pytest

from app import db
from app.models import Call
from app.services import call_language

from test_call_offers import offer_app  # noqa: F401  (fixture)

SID = 'caller-leg-1'


class FakeAPI:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append((name, args))
            return {}
        return _record


@pytest.fixture()
def api(monkeypatch):
    fake = FakeAPI()
    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: fake)
    monkeypatch.setattr(signalwire_api, 'SignalWireAPI', lambda *a, **k: fake)
    return fake


def _returned(env):
    """The agent returned the call: waiting in its queue, nobody assigned."""
    call = Call.query.get(env.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    return call


def _after_conference(env):
    from app.services.queue_dispatch import after_conference_swml
    return after_conference_swml(SID, 'https://host.example')


# ------------------------------------------- translation is the agent's

def _spanish_caller(env):
    env.call.caller_language = 'es-ES'
    db.session.commit()


def test_an_agent_who_speaks_the_callers_language_gets_no_translation(offer_app):
    _spanish_caller(offer_app)
    offer_app.dana.languages = ['en-US']
    offer_app.kim.languages = ['es-ES', 'en-US']
    db.session.commit()
    assert call_language.flag_translation_if_mismatched(offer_app.call, offer_app.dana) is True

    call_language.flag_translation_if_mismatched(offer_app.call, offer_app.kim)

    assert offer_app.call.needs_translation is False


# ----------------------------------- the previous agent's session stops

def test_a_handoff_stops_the_translation_that_ran_for_the_previous_agent(offer_app, api):
    offer_app.redis.set(f'translate:{offer_app.call.id}', json.dumps({'from_lang': 'es-ES', 'to_lang': 'en-US'}))
    _returned(offer_app)

    _after_conference(offer_app)

    assert ('stop_live_translate', (SID,)) in api.calls
    assert offer_app.redis.get(f'translate:{offer_app.call.id}') is None


def test_a_translation_that_would_not_stop_is_still_known(offer_app, api, monkeypatch):
    """Its marker stays: cleared, the translation would run on billing while
    /translate/status said it had stopped, and no later handoff could retry."""
    marker = json.dumps({'from_lang': 'es-ES', 'to_lang': 'en-US'})
    offer_app.redis.set(f'translate:{offer_app.call.id}', marker)
    _returned(offer_app)

    def refuse(*_a, **_k):
        raise RuntimeError('SignalWire said no')
    monkeypatch.setattr(api, 'stop_live_translate', refuse, raising=False)
    from app.services import call_handoff
    events = []
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(cc_sio, 'emit_call_event', lambda *a, **k: events.append(a))

    stopped = call_handoff.end_agent_session(offer_app.call)

    assert 'translation' not in stopped
    assert offer_app.redis.get(f'translate:{offer_app.call.id}') == marker
    assert not [e for e in events if e[1] == 'translate']


def test_a_handoff_detaches_the_previous_agents_assist_and_forgets_their_off(offer_app, api):
    offer_app.redis.set(f'coach:sidecar:{SID}', json.dumps({'mode': 'auto', 'agent_id': offer_app.dana.id}))
    offer_app.redis.set(f'coach:optout:{SID}', '1')
    offer_app.redis.set(f'coach:autostart:{SID}:{offer_app.dana.id}', '1')
    _returned(offer_app)

    _after_conference(offer_app)

    assert ('stop_ai_sidecar', (SID,)) in api.calls
    assert offer_app.redis.get(f'coach:sidecar:{SID}') is None
    assert offer_app.redis.get(f'coach:optout:{SID}') is None
    assert offer_app.redis.get(f'coach:autostart:{SID}:{offer_app.dana.id}') is None


def test_nothing_running_means_nothing_to_stop(offer_app, api):
    _returned(offer_app)

    _after_conference(offer_app)

    assert not [c for c in api.calls if c[0] in ('stop_live_translate', 'stop_ai_sidecar')]


# ----------------------------------- Assist cleanup after the conference

def _agent_leg(env, agent):
    from app.models import CallLeg
    db.session.add(CallLeg(call_id=env.call.id, leg_type='human_agent', leg_number=2, user_id=agent.id,
                           signalwire_sid=f'leg-{agent.id}', status='active'))
    db.session.commit()


def test_assist_the_departing_agent_turned_off_applies_again_if_the_call_comes_back(offer_app, api):
    _agent_leg(offer_app, offer_app.dana)
    offer_app.redis.set(f'coach:autostart:{SID}:{offer_app.dana.id}', '1')  # it started, then Off
    offer_app.redis.set(f'coach:optout:{SID}', '1')
    _returned(offer_app)

    _after_conference(offer_app)

    assert offer_app.redis.get(f'coach:autostart:{SID}:{offer_app.dana.id}') is None
    assert offer_app.redis.get(f'coach:optout:{SID}') is None


def test_a_sidecar_the_next_agent_already_started_is_left_alone(offer_app, api):
    """A transfer: the call is the target's by the time the old conference
    ends, and their own Assist may already be running."""
    _agent_leg(offer_app, offer_app.dana)  # dana's conference is the one ending
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'assigned', offer_app.kim.id
    db.session.commit()
    offer_app.redis.set(f'coach:sidecar:{SID}', json.dumps({'mode': 'auto', 'agent_id': offer_app.kim.id}))
    offer_app.redis.set(f'coach:autostart:{SID}:{offer_app.kim.id}', '1')
    offer_app.redis.set(f'coach:autostart:{SID}:{offer_app.dana.id}', '1')

    _after_conference(offer_app)

    assert ('stop_ai_sidecar', (SID,)) not in api.calls
    assert json.loads(offer_app.redis.get(f'coach:sidecar:{SID}'))['agent_id'] == offer_app.kim.id
    assert offer_app.redis.get(f'coach:autostart:{SID}:{offer_app.kim.id}') == '1'
    assert offer_app.redis.get(f'coach:autostart:{SID}:{offer_app.dana.id}') is None


def test_assist_mid_change_is_cleaned_up_once_the_change_is_done(offer_app, api):
    """An attach or mode switch in progress holds the coach lock; stopping
    under it could miss the attach or cut the switch in half."""
    _agent_leg(offer_app, offer_app.dana)
    offer_app.redis.set(f'coach:sidecar:{SID}', json.dumps({'mode': 'auto', 'agent_id': offer_app.dana.id}))
    offer_app.redis.set(f'coach:lock:{SID}', 'someone-elses-change')
    _returned(offer_app)

    _after_conference(offer_app)
    assert ('stop_ai_sidecar', (SID,)) not in api.calls
    [(fn, args)] = [t for t in offer_app.tasks if t[0].__name__ == '_end_assist_when_free']

    offer_app.redis.delete(f'coach:lock:{SID}')
    fn(*args)

    assert ('stop_ai_sidecar', (SID,)) in api.calls
    assert offer_app.redis.get(f'coach:sidecar:{SID}') is None


def test_the_waiting_cleanup_sees_who_has_the_call_when_it_runs(offer_app, api, monkeypatch):
    """Each retry reloads the call. Reusing the copy it loaded first would
    miss the next agent taking it meanwhile, and stop their own Assist as the
    previous agent's."""
    from sqlalchemy import text
    from sqlalchemy.orm import Session
    import app as app_pkg
    _agent_leg(offer_app, offer_app.dana)
    offer_app.redis.set(f'coach:sidecar:{SID}', json.dumps({'mode': 'auto', 'agent_id': offer_app.dana.id}))
    offer_app.redis.set(f'coach:lock:{SID}', 'someone-elses-change')
    _returned(offer_app)
    _after_conference(offer_app)
    [(fn, args)] = [t for t in offer_app.tasks if t[0].__name__ == '_end_assist_when_free']

    sleeps = []

    def _sleep(_seconds):
        sleeps.append(_seconds)
        if len(sleeps) == 2:
            # Another request: kim answered and started her own Assist.
            with Session(db.engine) as other:
                other.execute(text("UPDATE calls SET assigned_agent_id = :k, status = 'active' WHERE id = :id"),
                              {'k': offer_app.kim.id, 'id': offer_app.call.id})
                other.commit()
            offer_app.redis.set(f'coach:sidecar:{SID}', json.dumps({'mode': 'auto', 'agent_id': offer_app.kim.id}))
            offer_app.redis.delete(f'coach:lock:{SID}')

    monkeypatch.setattr(app_pkg.socketio, 'sleep', _sleep)
    fn(*args)

    assert ('stop_ai_sidecar', (SID,)) not in api.calls
    assert json.loads(offer_app.redis.get(f'coach:sidecar:{SID}'))['agent_id'] == offer_app.kim.id

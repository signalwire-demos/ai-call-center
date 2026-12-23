"""Calling a caller back at the time they asked for.

The AI passes on a day and a clock time; the backend works out the moment, in
the workspace's time zone, stores it, and returns the words that confirm it.
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.api import callbacks as callbacks_api
from app.api.callbacks import callbacks_bp
from app.api.internal import internal_bp
from app.models import Call, Contact, User, Workspace
from app.models.callback import Callback
from app.models.system_config import SystemConfig
from app.services import call_handling_settings, callback_schedule
from app.services.callback_schedule import CannotSchedule, resolve, spoken
from app.utils.jwt_utils import generate_tokens
from app.utils.url_utils import call_context_token

NY = 'America/New_York'
# A Tuesday, 10:00 in New York.
NOW = datetime(2026, 12, 22, 15, 0)


# -- what the caller asked for ------------------------------------------------

@pytest.mark.parametrize('asked,due', [
    ({'day': 'today', 'clock': '15:00'}, datetime(2026, 12, 22, 20, 0)),
    ({'day': 'tomorrow', 'clock': '09:30'}, datetime(2026, 12, 23, 14, 30)),
    ({'day': 'friday', 'clock': '15:00'}, datetime(2026, 12, 25, 20, 0)),
    ({'day': 'Tuesday', 'clock': '15:00'}, datetime(2026, 12, 22, 20, 0)),
    ({'day': 'tuesday', 'clock': '09:00'}, datetime(2026, 12, 29, 14, 0)),   # gone by: next week
    ({'clock': '15:00'}, datetime(2026, 12, 22, 20, 0)),
    ({'clock': '09:00'}, datetime(2026, 12, 23, 14, 0)),                     # gone by: tomorrow
    ({'in_minutes': 60}, datetime(2026, 12, 22, 16, 0)),
    ({'in_minutes': '62'}, datetime(2026, 12, 22, 16, 5)),
    ({}, None),
])
def test_the_time_asked_for(asked, due):
    assert resolve(zone=NY, now=NOW, **asked) == due


@pytest.mark.parametrize('asked,code', [
    ({'day': 'today', 'clock': '09:00'}, 'PAST'),
    ({'day': 'tomorrow'}, 'NEEDS_TIME'),
    ({'day': 'someday', 'clock': '09:00'}, 'INVALID'),
    ({'day': 'today', 'clock': '3 PM'}, 'INVALID'),
    ({'in_minutes': -5}, 'INVALID'),
    ({'in_minutes': 60 * 24 * 30}, 'INVALID'),
])
def test_a_time_that_cannot_be_used_says_why(asked, code):
    with pytest.raises(CannotSchedule) as refused:
        resolve(zone=NY, now=NOW, **asked)
    assert refused.value.code == code


def test_the_day_is_the_workspaces_not_the_servers():
    """23:00 in Los Angeles is already tomorrow in UTC."""
    late = datetime(2026, 12, 23, 7, 0)
    assert resolve('tomorrow', '09:00', zone='America/Los_Angeles', now=late) \
        == datetime(2026, 12, 23, 17, 0)


def test_the_clock_time_holds_over_a_daylight_saving_change():
    saturday = datetime(2027, 3, 13, 15, 0)   # clocks go forward that night
    assert resolve('tomorrow', '15:00', zone=NY, now=saturday) == datetime(2027, 3, 14, 19, 0)


@pytest.mark.parametrize('due,language,words', [
    (datetime(2026, 12, 22, 20, 0), 'en-US', 'today at 3 PM Eastern time'),
    (datetime(2026, 12, 23, 14, 30), 'en-US', 'tomorrow at 9:30 AM Eastern time'),
    (datetime(2026, 12, 25, 17, 0), 'en-US', 'on Friday at 12 PM Eastern time'),
    (datetime(2026, 12, 29, 14, 0), 'en-US', 'next Tuesday at 9 AM Eastern time'),
    (datetime(2026, 12, 23, 20, 0), 'es-ES', 'mañana a las 15:00, hora del este'),
    (datetime(2026, 12, 23, 18, 0), 'es-ES', 'mañana a las 13:00, hora del este'),
    (datetime(2026, 12, 23, 20, 30), 'fr-FR', "demain à 15 heures 30, heure de l'Est"),
    (datetime(2026, 12, 23, 20, 0), 'de-DE', 'tomorrow at 3 PM Eastern time'),
])
def test_the_time_as_the_caller_hears_it(due, language, words):
    assert spoken(due, zone=NY, language=language, now=NOW) == words


@pytest.mark.parametrize('now,asked,due', [
    # 1:15 AM for the second time, the clocks having gone back at 2: the 1:30
    # still to come, not the one an hour gone.
    (datetime(2026, 11, 1, 6, 15), {'day': 'today', 'clock': '01:30'}, datetime(2026, 11, 1, 6, 30)),
    # The first time round: the first 1:30.
    (datetime(2026, 11, 1, 5, 15), {'day': 'today', 'clock': '01:30'}, datetime(2026, 11, 1, 5, 30)),
    # 2:30 AM does not happen that morning: 3:30, which is what they hear.
    (datetime(2027, 3, 13, 15, 0), {'day': 'tomorrow', 'clock': '02:30'}, datetime(2027, 3, 14, 7, 30)),
])
def test_the_hour_the_clocks_change(now, asked, due):
    assert resolve(zone=NY, now=now, **asked) == due


def test_a_zone_without_a_name_of_its_own_goes_by_its_city():
    assert spoken(datetime(2026, 12, 22, 20, 0), zone='Europe/Paris', now=NOW) \
        == 'today at 9 PM Paris time'


# -- the callback list ----------------------------------------------------------

@pytest.fixture()
def app(monkeypatch):
    monkeypatch.setenv('INTERNAL_AUTH_USER', 'agents')
    monkeypatch.setenv('INTERNAL_AUTH_PASSWORD', 'internal-secret')
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='k', SECRET_KEY='k', TESTING=True,
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1), JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
    )
    db.init_app(app)
    app.register_blueprint(callbacks_bp, url_prefix='/api/callbacks')
    app.register_blueprint(internal_bp, url_prefix='/api/internal')
    app.events = []
    monkeypatch.setattr(callbacks_api, '_emit_callback_event',
                        lambda event, row: app.events.append((event, row.id)))
    with app.app_context():
        db.create_all()
        ws = Workspace(name='W')
        db.session.add(ws)
        db.session.flush()
        app.agents = [User(workspace_id=ws.id, email=f'{n}@example.test', password_hash='x', name=n)
                      for n in ('ann', 'bob')]
        db.session.add_all(app.agents)
        app.contact = Contact(workspace_id=ws.id, phone='+15555550100', first_name='Dana')
        db.session.add(app.contact)
        db.session.commit()
        app.ws = ws
        yield app
        db.session.remove()
        db.drop_all()


def _call(app, sid='c1', **kw):
    values = dict(
        workspace_id=app.ws.id, user_id=app.agents[0].id, contact_id=app.contact.id,
        signalwire_call_sid=sid, from_number='+15555550100', destination='+15555550200',
        destination_type='phone', direction='inbound', handler_type='ai', status='answered')
    values.update(kw)
    context = values.pop('context', None)
    call = Call(**values)
    if context:
        call.ai_context_dict = context
    db.session.add(call)
    db.session.commit()
    return call


def _callback(app, **kw):
    row = Callback(workspace_id=app.ws.id, phone_number='+15555550100', contact_id=app.contact.id,
                   expires_at=kw.pop('expires_at', datetime.utcnow() + timedelta(hours=24)), **kw)
    db.session.add(row)
    db.session.commit()
    return row


def _ask(app, call, ctk=None, **body):
    return app.test_client().post(
        '/api/internal/callbacks', auth=('agents', 'internal-secret'),
        json={'call_db_id': call.id, 'ctk': ctk or call_context_token(call.id), **body})


def _as(agent):
    return {'Authorization': f"Bearer {generate_tokens(agent.id)['access_token']}"}


def test_a_caller_who_asks_is_put_on_the_list_for_that_time(app):
    call = _call(app)
    res = _ask(app, call, day='tomorrow', time='15:00', reason='late parcel',
               customer_name='Dana', queue_id='support')
    assert res.status_code == 200 and res.json['spoken'] == 'tomorrow at 3 PM Eastern time'
    row = Callback.query.one()
    assert (row.reason, row.caller_name, row.queue_id, row.phone_number) \
        == ('late parcel', 'Dana', 'support', '+15555550100')
    assert row.status == 'scheduled' and row.to_dict()['waitMinutes'] == 0
    assert row.expires_at == row.scheduled_for + timedelta(hours=24)
    assert app.events == [('created', row.id)]


def test_asked_again_on_the_same_call_the_time_moves(app):
    call = _call(app)
    _ask(app, call, day='tomorrow', time='15:00', reason='late parcel')
    _ask(app, call, day='tomorrow', time='16:00')
    row = Callback.query.one()
    assert row.reason == 'late parcel'
    assert spoken(row.scheduled_for, zone=NY).startswith('tomorrow at 4 PM')
    assert [e for e, _ in app.events] == ['created', 'rescheduled']


def test_a_bad_time_for_a_callback_we_placed_reschedules_that_row(app):
    """The row is claimed by whoever dialled it. It keeps the caller's own
    reason and its count of attempts, and anyone may pick it up next."""
    row = _callback(app, reason='late parcel', attempts=1, claimed_by_agent_id=app.agents[0].id,
                    claimed_at=datetime.utcnow())
    other = _callback(app, reason='something else')
    call = _call(app, direction='outbound', from_number=None, destination='+15555550100',
                 context={'callback': True, 'callback_id': row.id})
    assert _ask(app, call, in_minutes=60, reason='bad time').status_code == 200
    db.session.refresh(row)
    assert (row.status, row.reason, row.attempts, row.claimed_by_agent_id) \
        == ('scheduled', 'late parcel', 1, None)
    assert other.scheduled_for is None and Callback.query.count() == 2


def test_a_placed_callback_with_no_new_time_goes_back_on_the_list(app):
    row = _callback(app, attempts=1, claimed_by_agent_id=app.agents[0].id,
                    claimed_at=datetime.utcnow())
    call = _call(app, direction='outbound', from_number=None, destination='+15555550100',
                 context={'callback_id': row.id})
    assert _ask(app, call).json['spoken'] is None
    db.session.refresh(row)
    assert row.status == 'pending'


def test_a_callback_an_agent_is_working_is_not_taken_from_them(app):
    held = _callback(app, claimed_by_agent_id=app.agents[0].id, claimed_at=datetime.utcnow())
    _ask(app, _call(app), day='tomorrow', time='15:00')
    db.session.refresh(held)
    assert held.status == 'claimed' and Callback.query.count() == 2


@pytest.mark.parametrize('call_fields,body,code', [
    ({}, {'day': 'tomorrow'}, 'NEEDS_TIME'),
    ({'from_number': 'anonymous'}, {'day': 'tomorrow', 'time': '15:00'}, 'NO_NUMBER'),
])
def test_what_cannot_be_kept_is_not_promised(app, call_fields, body, code):
    res = _ask(app, _call(app, **call_fields), **body)
    assert (res.status_code, res.json['code']) == (422, code)
    assert Callback.query.count() == 0


def test_only_the_calls_own_token_may_schedule(app):
    call = _call(app)
    other = _call(app, sid='c2')
    assert _ask(app, call, ctk=call_context_token(other.id), in_minutes=60).status_code == 403
    assert Callback.query.count() == 0


def test_the_workspaces_time_zone_is_the_clock(app):
    SystemConfig.set('call_handling.time_zone', 'America/Los_Angeles', workspace_id=app.ws.id)
    res = _ask(app, _call(app), day='tomorrow', time='15:00')
    assert res.json['spoken'] == 'tomorrow at 3 PM Pacific time'


def test_a_later_callback_is_listed_and_counted_apart_from_those_wanted_now(app):
    now = datetime.utcnow()
    waiting = _callback(app)
    due = _callback(app, scheduled_for=now - timedelta(minutes=5))
    later = _callback(app, scheduled_for=now + timedelta(hours=3))
    client, auth = app.test_client(), _as(app.agents[0])

    def ids(status):
        return {c['id'] for c in client.get(f'/api/callbacks?status={status}', headers=auth).json['callbacks']}

    assert ids('pending') == {waiting.id, due.id} and ids('scheduled') == {later.id}
    assert client.get('/api/callbacks/pending-count', headers=auth).json == {'pending': 2}


def test_agents_are_told_once_when_a_callback_comes_due(app):
    now = datetime.utcnow()
    row = _callback(app, scheduled_for=now + timedelta(minutes=10))
    claimed = _callback(app, scheduled_for=now + timedelta(minutes=10),
                        claimed_by_agent_id=app.agents[0].id, claimed_at=now)
    assert callback_schedule.announce_due(now) == 0
    assert callback_schedule.announce_due(now + timedelta(minutes=11)) == 1
    assert callback_schedule.announce_due(now + timedelta(minutes=12)) == 0
    assert app.events == [('due', row.id)] and claimed.due_announced_at is None
    # A new time is announced again.
    row.schedule(now + timedelta(hours=1))
    db.session.commit()
    assert callback_schedule.announce_due(now + timedelta(hours=2)) == 1


def test_a_later_callback_is_not_claimed_or_dialed_early(app):
    now = datetime.utcnow()
    later = _callback(app, scheduled_for=now + timedelta(hours=3), expires_at=now + timedelta(hours=27))
    due = _callback(app, scheduled_for=now - timedelta(minutes=1))
    client, auth = app.test_client(), _as(app.agents[0])
    for res in (client.put(f'/api/callbacks/{later.id}/claim', headers=auth),
                client.post(f'/api/callbacks/{later.id}/dial', headers=auth)):
        assert res.status_code == 409 and res.json['code'] == 'NOT_DUE'
    db.session.refresh(later)
    assert later.claimed_by_agent_id is None
    assert client.put(f'/api/callbacks/{due.id}/claim', headers=auth).status_code == 200
    # Clearing the time is the way to call now.
    client.put(f'/api/callbacks/{later.id}/schedule', headers=auth, json={'scheduled_for': None})
    assert client.put(f'/api/callbacks/{later.id}/claim', headers=auth).status_code == 200


def test_an_agent_can_create_one_for_a_time(app):
    client, auth = app.test_client(), _as(app.agents[0])
    when = (datetime.utcnow() + timedelta(days=2)).replace(microsecond=0)
    body = {'phone_number': '+12025550111', 'reason': 'late parcel'}
    bad = client.post('/api/callbacks', headers=auth, json={**body, 'scheduled_for': when.isoformat()})
    assert bad.status_code == 400
    made = client.post('/api/callbacks', headers=auth,
                       json={**body, 'scheduled_for': when.isoformat() + 'Z'}).json['callback']
    assert (made['status'], made['scheduledFor']) == ('scheduled', when.isoformat())
    assert client.post('/api/callbacks', headers=auth, json=body).json['callback']['status'] == 'pending'


def test_an_agent_can_move_a_callback(app):
    ann, bob = app.agents
    row = _callback(app, claimed_by_agent_id=ann.id, claimed_at=datetime.utcnow())
    client, url = app.test_client(), f'/api/callbacks/{row.id}/schedule'
    when = (datetime.utcnow() + timedelta(days=1)).replace(microsecond=0)

    assert client.put(url, headers=_as(bob), json={'scheduled_for': None}).status_code == 403
    for bad in ({}, {'scheduled_for': 'tomorrow'}, {'scheduled_for': when.isoformat()},
                {'scheduled_for': '2020-01-01T00:00:00Z'}):
        assert client.put(url, headers=_as(ann), json=bad).status_code == 400
    res = client.put(url, headers=_as(ann), json={'scheduled_for': when.isoformat() + 'Z'})
    assert res.json['callback']['status'] == 'scheduled'
    assert res.json['callback']['scheduledFor'] == when.isoformat()
    # Back in the pool, so anyone may bring it forward.
    res = client.put(url, headers=_as(bob), json={'scheduled_for': None})
    assert res.json['callback']['status'] == 'pending'


# -- the setting ------------------------------------------------------------------

def test_only_a_real_time_zone_is_saved():
    assert call_handling_settings.validate({'time_zone': 'Europe/Paris'}) == ({'time_zone': 'Europe/Paris'}, [])
    for bad in ('Eastern', '', None, 5, '../etc/passwd'):
        store, errors = call_handling_settings.validate({'time_zone': bad})
        assert store == {} and errors, bad

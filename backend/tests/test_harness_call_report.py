"""Which call the scenario harness reports on (/api/testing/call-report).

A test dial can reach our number twice, 3-4 s apart, with nobody on the
first leg: the AI greets silence and the watchdog closes it. So the report
does not simply take the earliest call after the dial, which would grade
that empty leg while the real call routed correctly.
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.api import testing_harness as harness
from app.models import Call, User, Workspace
from app.models.transcription import Transcription

TEST_NUMBER = '+15550001111'


@pytest.fixture()
def app():
    application = Flask(__name__)
    application.config.update(SQLALCHEMY_DATABASE_URI='sqlite://',
                              SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(application)
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def world(app):
    ws = Workspace(name='Only workspace')
    db.session.add(ws)
    db.session.commit()
    owner = User(email='owner@company.example', name='owner', workspace_id=ws.id,
                 role='admin', is_active=True)
    owner.set_password('x')
    db.session.add(owner)
    db.session.commit()
    return dict(ws=ws, owner=owner)


def _call(world, sid, at, speakers):
    call = Call(workspace_id=world['ws'].id, user_id=world['owner'].id, direction='inbound',
                destination='+15550002222', destination_type='phone', from_number=TEST_NUMBER,
                signalwire_call_sid=sid, status='ended', created_at=at)
    db.session.add(call)
    db.session.commit()
    for i, speaker in enumerate(speakers):
        db.session.add(Transcription(workspace_id=world['ws'].id, call_id=call.id,
                                     transcript=f'{speaker} line', speaker=speaker,
                                     sequence_number=i, is_final=True))
    db.session.commit()
    return call


def _report(app, since):
    with app.test_request_context(
            f'/?phone={TEST_NUMBER}&since={since.isoformat()}', method='GET'):
        resp = harness.call_report.__wrapped__()
    if isinstance(resp, tuple):
        return resp[0].get_json(), resp[1]
    return resp.get_json(), resp.status_code


def test_the_leg_the_bot_spoke_on_is_reported_not_an_empty_one_before_it(app, world):
    dial = datetime.utcnow() - timedelta(minutes=5)
    _call(world, 'sid-empty', dial + timedelta(seconds=2), ['ai', 'ai', 'ai'])
    real = _call(world, 'sid-real', dial + timedelta(seconds=5), ['ai', 'caller', 'ai'])
    body, status = _report(app, dial)
    assert status == 200
    assert body['call']['id'] == real.id


def test_before_the_bot_says_anything_the_earliest_call_stands(app, world):
    dial = datetime.utcnow() - timedelta(minutes=5)
    first = _call(world, 'sid-a', dial + timedelta(seconds=2), ['ai'])
    _call(world, 'sid-b', dial + timedelta(seconds=5), [])
    body, _ = _report(app, dial)
    assert body['call']['id'] == first.id


def test_two_calls_the_bot_spoke_on_keep_the_earliest(app, world):
    """Among calls the bot spoke on, the earliest wins: a later call from the
    same number can be someone else's."""
    dial = datetime.utcnow() - timedelta(minutes=5)
    first = _call(world, 'sid-a', dial + timedelta(seconds=2), ['caller'])
    _call(world, 'sid-b', dial + timedelta(seconds=30), ['caller'])
    body, _ = _report(app, dial)
    assert body['call']['id'] == first.id


def test_no_call_since_the_dial_is_404(app, world):
    _call(world, 'sid-old', datetime.utcnow() - timedelta(hours=1), ['caller'])
    body, status = _report(app, datetime.utcnow() - timedelta(minutes=5))
    assert status == 404 and body == {'found': False}

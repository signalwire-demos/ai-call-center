"""Single-workspace run isolation for the scenario harness (/api/testing/reset-run-state).

Hosted mode gives every run a fresh workspace. A clone-and-own install has
one, so a scenario can lose its call to the previous scenario's
still-available synthetic agent. The reset retires exactly what the harness
left behind and nothing else.
"""
import json
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.api import testing_harness as harness
from app.models import Call, Contact, Queue, QueueAgentAssignment, User, Workspace
from app.models.callback import Callback
from test_queue_delegation import FakeRedis as _BaseFakeRedis

TEST_NUMBER = '+15550001111'


class FakeRedis(_BaseFakeRedis):
    """The delegation fake plus the hash ops the queue snapshot uses."""

    def __init__(self):
        super().__init__()
        self.hashes = {}

    def hexists(self, key, field):
        return field in self.hashes.get(key, {})

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def delete(self, *keys):
        for k in keys:
            self.hashes.pop(k, None)
        return super().delete(*keys)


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
def redis(monkeypatch):
    client = FakeRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: client)
    return client


def _call(view, app, body):
    with app.test_request_context('/', method='POST', json=body):
        resp = view.__wrapped__()
    if isinstance(resp, tuple):
        return resp[0].get_json(), resp[1]
    return resp.get_json(), resp.status_code


def _agent(ws, queue, email, redis):
    u = User(email=email, name=email.split('@')[0], workspace_id=ws.id, role='agent',
             is_active=True, languages=['en-US'], signalwire_address=f'/private/{email}')
    u.set_password('x')
    db.session.add(u)
    db.session.commit()
    db.session.add(QueueAgentAssignment(queue_id=queue.id, user_id=u.id, is_activated=True))
    db.session.commit()
    redis.sadd('agents:available', str(u.id))
    return u


@pytest.fixture()
def world(app, redis):
    ws = Workspace(name='Only workspace')
    db.session.add(ws)
    db.session.commit()
    sales = Queue(workspace_id=ws.id, slug='sales', display_name='Sales', routing_strategy='round_robin',
                  is_active=True, max_wait_before_ai_fallback=300, language_fallback_policy='wait_then_translate')
    db.session.add(sales)
    db.session.commit()
    harness_agent = _agent(ws, sales, 'flow-agent@harness.invalid', redis)
    real_agent = _agent(ws, sales, 'dana@company.example', redis)
    contact = Contact(workspace_id=ws.id, phone=TEST_NUMBER, first_name='Fred')
    other_contact = Contact(workspace_id=ws.id, phone='+15559990000', first_name='Real')
    db.session.add_all([contact, other_contact])
    db.session.commit()
    owner = real_agent.id
    done = Call(workspace_id=ws.id, user_id=owner, direction='inbound', destination='+15550002222', destination_type='phone', contact_id=contact.id, from_number=TEST_NUMBER,
                signalwire_call_sid='sid-done', status='ended')
    stuck = Call(workspace_id=ws.id, user_id=owner, direction='inbound', destination='+15550002222', destination_type='phone', contact_id=contact.id, from_number=TEST_NUMBER,
                 signalwire_call_sid='sid-stuck', status='assigned', assigned_agent_id=harness_agent.id)
    real_live = Call(workspace_id=ws.id, user_id=owner, direction='inbound', destination='+15550002222', destination_type='phone', contact_id=other_contact.id, from_number='+15559990000',
                     signalwire_call_sid='sid-real', status='waiting')
    db.session.add_all([done, stuck, real_live])
    db.session.commit()
    future = datetime.utcnow() + timedelta(hours=4)
    cb = Callback(workspace_id=ws.id, phone_number=TEST_NUMBER, contact_id=contact.id, expires_at=future)
    real_cb = Callback(workspace_id=ws.id, phone_number='+15559990000', contact_id=other_contact.id, expires_at=future)
    claimed_cb = Callback(workspace_id=ws.id, phone_number=TEST_NUMBER, contact_id=contact.id, expires_at=future,
                          claimed_by_agent_id=harness_agent.id, claimed_at=datetime.utcnow())
    db.session.add_all([cb, real_cb, claimed_cb])
    db.session.commit()
    return dict(ws=ws, sales=sales, harness_agent=harness_agent, real_agent=real_agent, contact=contact,
                other_contact=other_contact, done=done, stuck=stuck, real_live=real_live, cb=cb, real_cb=real_cb,
                claimed_cb=claimed_cb)


def test_reset_retires_only_what_the_harness_left(app, redis, world):
    body, status = _call(harness.reset_run_state, app,
                         {'workspace_id': world['ws'].id, 'caller_number': TEST_NUMBER})
    assert status == 200 and body['ok'] is True
    assert body['agents_retired'] == 1 and body['calls_ended'] == 1
    assert body['contacts_detached'] == 1 and body['callbacks_closed'] == 2

    # Harness agent: offline, activation off. The real agent is untouched.
    assert str(world['harness_agent'].id) not in redis.smembers('agents:available')
    assert str(world['real_agent'].id) in redis.smembers('agents:available')
    acts = {a.user_id: a.is_activated for a in QueueAgentAssignment.query.all()}
    assert acts[world['harness_agent'].id] is False and acts[world['real_agent'].id] is True

    # Calls: the stuck test-number call ended; history and other callers' calls untouched.
    assert db.session.get(Call, world['stuck'].id).status == 'ended'
    assert db.session.get(Call, world['stuck'].id).end_reason == 'harness_reset'
    assert db.session.get(Call, world['done'].id).end_reason is None
    assert db.session.get(Call, world['real_live'].id).status == 'waiting'

    # Contact detached (history kept), so the next call from the number is a stranger.
    detached = db.session.get(Contact, world['contact'].id)
    assert detached.phone != TEST_NUMBER and len(detached.phone) <= 20
    assert Contact.query.filter_by(workspace_id=world['ws'].id, phone=TEST_NUMBER).first() is None
    assert db.session.get(Call, world['done'].id).contact_id == detached.id
    assert db.session.get(Contact, world['other_contact'].id).phone == '+15559990000'

    # Only the test number's pending callback is closed.
    assert db.session.get(Callback, world['cb'].id).outcome == 'harness_reset'
    assert db.session.get(Callback, world['claimed_cb'].id).outcome == 'harness_reset'   # claimed, never completed
    assert db.session.get(Callback, world['real_cb'].id).completed_at is None


def test_queue_changes_and_created_queues_are_undone(app, redis, world):
    ws = world['ws'].id
    body, status = _call(harness.configure_queue, app,
                         {'workspace_id': ws, 'queue_slug': 'sales', 'max_wait_before_ai_fallback': 30,
                          'language_fallback_policy': 'translate_now'})
    assert status == 200
    body, status = _call(harness.configure_queue, app,     # a second change must not overwrite the snapshot
                         {'workspace_id': ws, 'queue_slug': 'sales', 'max_wait_before_ai_fallback': 15})
    body, status = _call(harness.configure_queue, app,
                         {'workspace_id': ws, 'queue_slug': 'shipping', 'create': True,
                          'display_name': 'Shipping'})
    assert status == 200
    assert Queue.query.filter_by(slug='shipping').first().is_active is True

    body, _ = _call(harness.reset_run_state, app, {'workspace_id': ws, 'caller_number': TEST_NUMBER})
    assert body['queues_restored'] == 1 and body['queues_deactivated'] == 1
    sales = Queue.query.filter_by(slug='sales').first()
    assert sales.max_wait_before_ai_fallback == 300 and sales.language_fallback_policy == 'wait_then_translate'
    assert sales.is_active is True
    assert Queue.query.filter_by(slug='shipping').first().is_active is False

    # A later run that creates it again gets it back, and its reset switches it off again.
    _call(harness.configure_queue, app, {'workspace_id': ws, 'queue_slug': 'shipping', 'create': True})
    assert Queue.query.filter_by(slug='shipping').first().is_active is True
    _call(harness.reset_run_state, app, {'workspace_id': ws, 'caller_number': TEST_NUMBER})
    assert Queue.query.filter_by(slug='shipping').first().is_active is False


def test_reset_is_idempotent_and_validates_input(app, redis, world):
    ws = world['ws'].id
    _call(harness.reset_run_state, app, {'workspace_id': ws, 'caller_number': TEST_NUMBER})
    body, status = _call(harness.reset_run_state, app, {'workspace_id': ws, 'caller_number': TEST_NUMBER})
    assert status == 200
    assert body['calls_ended'] == 0 and body['contacts_detached'] == 0 and body['callbacks_closed'] == 0
    body, status = _call(harness.reset_run_state, app, {'workspace_id': ws})
    assert status == 400

"""Two service-level choices that are a queue's settings.

- Hang-ups: a caller who hangs up after waiting longer than the queue's
  sla_abandon_after_seconds is a miss (empty: hang-ups don't count).
  Counting answered calls only, a queue whose callers give up after five
  minutes could show 100%.
- Returned callers: with requeue_keeps_place, a caller put back in the queue
  (a declined offer, Return to queue) is ranked by the time they've already
  waited; without it, by the moment of the re-enqueue, which sends them to
  the back of their priority.
"""
import json
from datetime import datetime, timedelta

from app import db
from app.models import Call, Queue
from app.models.queue_attempt import QueueAttempt
from app.services.interaction_timeline import calculate_service_level

from test_call_transfer import xfer_app  # noqa: F401  (fixture)
from test_queue_priority import _line, service  # noqa: F401  (fixture)


def _stay(call, *, waited, answered, start, ended_as='abandoned_in_queue'):
    entered = start
    attempt = QueueAttempt(workspace_id=call.workspace_id, call_id=call.id, queue_slug='support',
                           attempt_number=QueueAttempt.query.filter_by(call_id=call.id).count() + 1,
                           entered_at=entered, service_started_at=entered)
    if answered:
        attempt.accepted_at = entered + timedelta(seconds=waited)
    else:
        attempt.exited_at = entered + timedelta(seconds=waited)
        attempt.exit_reason = ended_as
    db.session.add(attempt)
    db.session.commit()


def _call(xfer_app, sid):
    call = Call(workspace_id=xfer_app.call.workspace_id, user_id=xfer_app.sam.id,
                signalwire_call_sid=sid, destination='+15550001111', destination_type='phone',
                direction='inbound', handler_type='human', status='ended')
    db.session.add(call)
    db.session.commit()
    return call


def test_a_caller_who_gave_up_waiting_counts_as_a_miss(xfer_app):
    start = datetime.utcnow() - timedelta(hours=1)
    since = start - timedelta(minutes=1)
    ws = xfer_app.call.workspace_id
    _stay(_call(xfer_app, 'quick'), waited=10, answered=True, start=start)
    _stay(_call(xfer_app, 'slow'), waited=90, answered=True, start=start)
    _stay(_call(xfer_app, 'gave-up'), waited=300, answered=False, start=start)
    _stay(_call(xfer_app, 'misdial'), waited=4, answered=False, start=start)
    # Hung up while an agent was being offered the call.
    _stay(_call(xfer_app, 'gave-up-ringing'), waited=120, answered=False, start=start, ended_as='missed')

    # 1 of 2 answered in 60 s, plus the two who hung up after 300 s and 120 s;
    # the 4-second hang-up is under the 10 s line and isn't counted.
    assert calculate_service_level('support', since, 60, workspace_id=ws,
                                   abandon_after_seconds=10) == 25.0
    assert calculate_service_level('support', since, 60, workspace_id=ws,
                                   abandon_after_seconds=None) == 50.0


def test_only_hang_ups_is_a_service_level_of_nothing(xfer_app):
    start = datetime.utcnow() - timedelta(hours=1)
    _stay(_call(xfer_app, 'gave-up'), waited=300, answered=False, start=start)

    assert calculate_service_level('support', start - timedelta(minutes=1), 60,
                                   workspace_id=xfer_app.call.workspace_id,
                                   abandon_after_seconds=10) == 0.0


def _waited(monkeypatch, seconds_by_sid):
    import app.services.interaction_timeline as timeline
    monkeypatch.setattr(timeline, 'queue_waited_seconds',
                        lambda call: seconds_by_sid.get(call.signalwire_call_sid, 0))


def _calls(service, *sids):
    from app.models import User
    owner = User(workspace_id=service.workspace_id, email='owner@example.test', password_hash='x')
    db.session.add(owner)
    db.session.flush()
    for sid in sids:
        db.session.add(Call(workspace_id=service.workspace_id, user_id=owner.id, signalwire_call_sid=sid,
                            destination='+15550001111', destination_type='phone',
                            direction='inbound', handler_type='human', status='waiting'))
    db.session.commit()


def test_a_returned_caller_keeps_their_place(service, monkeypatch):
    _calls(service, 'new-caller', 'returned-caller')
    _waited(monkeypatch, {'returned-caller': 300})

    service.enqueue_call('new-caller', 'support', priority=5)
    service.enqueue_call('returned-caller', 'support', priority=5)

    assert _line(service) == ['returned-caller', 'new-caller']


def test_a_queue_can_send_a_returned_caller_to_the_back(service, monkeypatch):
    db.session.add(Queue(workspace_id=service.workspace_id, slug='support', display_name='Support',
                         requeue_keeps_place=False))
    _calls(service, 'new-caller', 'returned-caller')
    _waited(monkeypatch, {'returned-caller': 300})

    service.enqueue_call('new-caller', 'support', priority=5)
    service.enqueue_call('returned-caller', 'support', priority=5)

    assert _line(service) == ['new-caller', 'returned-caller']


def _admin(xfer_app):
    from flask import current_app
    from app.api.admin import admin_bp
    current_app._get_current_object().register_blueprint(admin_bp, url_prefix='/api/admin')
    return xfer_app.as_user(xfer_app.sam)


def test_the_queue_settings_save_and_bad_values_are_refused(xfer_app):
    headers = _admin(xfer_app)
    queue = Queue(workspace_id=xfer_app.call.workspace_id, slug='returns', display_name='Returns')
    db.session.add(queue)
    db.session.commit()
    assert (queue.sla_abandon_after_seconds, queue.requeue_keeps_place) == (10, True)

    ok = xfer_app.client.put(f'/api/admin/queues/{queue.id}', headers=headers, json={
        'sla_abandon_after_seconds': None, 'requeue_keeps_place': False})
    assert ok.status_code == 200
    assert ok.get_json()['queue']['sla_abandon_after_seconds'] is None
    assert ok.get_json()['queue']['requeue_keeps_place'] is False

    for bad in ({'sla_abandon_after_seconds': -1}, {'sla_abandon_after_seconds': '30'},
                {'sla_abandon_after_seconds': True}, {'requeue_keeps_place': 'yes'}):
        resp = xfer_app.client.put(f'/api/admin/queues/{queue.id}', headers=headers, json=bad)
        assert resp.status_code == 400, bad
    db.session.expire_all()
    assert db.session.get(Queue, queue.id).sla_abandon_after_seconds is None

    created = xfer_app.client.post('/api/admin/queues', headers=headers, json={
        'slug': 'nocount', 'display_name': 'No count', 'sla_abandon_after_seconds': None})
    assert created.status_code == 201
    assert created.get_json()['queue']['sla_abandon_after_seconds'] is None
    defaulted = xfer_app.client.post('/api/admin/queues', headers=headers, json={
        'slug': 'defaulted', 'display_name': 'Defaulted'})
    assert defaulted.get_json()['queue']['sla_abandon_after_seconds'] == 10

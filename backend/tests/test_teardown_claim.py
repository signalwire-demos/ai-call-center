"""One call, one teardown.

The watchdog, a hold release, the return check, the AI's hangup report and
the call-status webhook can each close the same call. ``reap_call`` claims
``calls.teardown_completed_at`` first, and only the winner tears down and
announces, so ``call_ended`` (which carries ``reset_ui``) reaches an agent's
screen once, not again after they have moved on. The webhook announces an
end with one ``call_update``.

Whether two sessions really exclude each other needs Postgres:
test_teardown_claim_pg.py. These are the behaviours.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from app import db
from app.models import Call, CallLeg, Conference

from test_call_offers import offer_app  # noqa: F401  (fixture)
from test_caller_presence import webhook_auth  # noqa: F401  (fixture)
from test_call_status_webhook import status_hook  # noqa: F401  (fixture)

SID = 'caller-leg-1'


def _fresh(env):
    db.session.expire_all()
    return Call.query.get(env.call.id)


def _events(env, name):
    return [data for event, data, _room in env.emits if event == name]


def test_two_teardowns_of_one_call_close_it_and_announce_it_once(offer_app):
    from app.services.call_watchdog import reap_call

    assert reap_call(_fresh(offer_app)) is True
    assert reap_call(_fresh(offer_app)) is False

    assert len(_events(offer_app, 'call_ended')) == 1
    assert len(_events(offer_app, 'queue_update')) == 1
    assert offer_app.hangups == [SID]
    call = _fresh(offer_app)
    assert call.status == 'ended' and call.teardown_completed_at is not None


def test_a_webhook_end_is_announced_once(status_hook, webhook_auth):
    resp = status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                   data={'CallSid': SID, 'CallStatus': 'completed'})

    assert resp.status_code == 200
    assert len(_events(status_hook, 'call_update')) == 1
    assert len(_events(status_hook, 'call_ended')) == 1
    assert _fresh(status_hook).status == 'ended'
    # SignalWire is reporting the leg gone: no hangup is sent for it.
    assert status_hook.hangups == []


def test_a_webhook_end_after_another_teardown_announces_nothing(status_hook, webhook_auth):
    from app.services.call_watchdog import reap_call
    assert reap_call(_fresh(status_hook)) is True
    ended_at = _fresh(status_hook).ended_at
    status_hook.emits.clear()

    resp = status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                   data={'CallSid': SID, 'CallStatus': 'completed'})

    assert resp.status_code == 200
    for event in ('call_ended', 'call_update', 'queue_update'):
        assert _events(status_hook, event) == [], event
    call = _fresh(status_hook)
    assert call.status == 'ended' and call.ended_at == ended_at


def test_a_reason_committed_while_the_teardown_held_a_stale_copy_is_kept(offer_app):
    # The watchdog loaded the call with no end reason; the hold release then
    # committed callback_scheduled; the watchdog's teardown wrote the reason it
    # computed from its own copy ('missed') over it.
    from app.services.call_watchdog import reap_call
    stale = _fresh(offer_app)
    assert stale.end_reason is None
    db.session.execute(text("UPDATE calls SET end_reason = 'callback_scheduled' WHERE id = :id"),
                       {'id': stale.id})

    assert reap_call(stale) is True

    call = _fresh(offer_app)
    assert call.status == 'ended' and call.end_reason == 'callback_scheduled'


def test_a_call_another_path_ended_is_still_torn_down_once(offer_app):
    # Some paths end the status alone. A claim on the status skipped the
    # cleanup they leave (that sank the first attempt at this).
    from app.services.call_watchdog import reap_call
    call = _fresh(offer_app)
    db.session.add(CallLeg(workspace_id=call.workspace_id, call_id=call.id,
                           leg_type='human_agent', status='active'))
    db.session.add(Conference(conference_name=call.conference_name, conference_type='agent',
                              status='active', workspace_id=call.workspace_id))
    call.update_status('ended')
    db.session.commit()
    ended_at = _fresh(offer_app).ended_at

    assert reap_call(_fresh(offer_app)) is True
    assert reap_call(_fresh(offer_app)) is False

    call = _fresh(offer_app)
    assert call.ended_at == ended_at
    assert CallLeg.query.filter_by(call_id=call.id, status='active').count() == 0
    assert Conference.query.filter_by(conference_name=call.conference_name, status='active').count() == 0
    assert len(_events(offer_app, 'call_ended')) == 1


def test_a_teardown_that_cannot_be_saved_leaves_the_call_for_the_next(offer_app, monkeypatch):
    from app.services.call_watchdog import reap_call
    original = CallLeg.end_all_open.__func__
    failures = []

    def end_all_open(cls, call_id, reason='hangup'):
        if not failures:
            failures.append(call_id)
            raise RuntimeError('database went away')
        return original(cls, call_id, reason)

    monkeypatch.setattr(CallLeg, 'end_all_open', classmethod(end_all_open))

    assert reap_call(_fresh(offer_app)) is None
    call = _fresh(offer_app)
    assert call.status == 'assigned' and call.teardown_completed_at is None
    assert _events(offer_app, 'call_ended') == [] and offer_app.hangups == []

    assert reap_call(_fresh(offer_app)) is True
    assert _fresh(offer_app).status == 'ended'


def test_a_call_that_went_live_again_after_its_teardown_can_be_torn_down_again(offer_app):
    from app.services.call_watchdog import reap_call
    assert reap_call(_fresh(offer_app)) is True
    call = _fresh(offer_app)
    call.status, call.ended_at, call.end_reason = 'waiting', None, None
    db.session.commit()

    assert reap_call(_fresh(offer_app)) is True
    assert _fresh(offer_app).status == 'ended'


def test_the_sweep_counts_only_the_calls_it_closed(offer_app, monkeypatch):
    from app.services import call_watchdog
    call = _fresh(offer_app)
    call.assigned_at = datetime.utcnow() - timedelta(hours=1)
    db.session.commit()
    monkeypatch.setattr(call_watchdog, 'reap_call', lambda call, **_k: False)

    assert call_watchdog._scan_once(offer_app.app) == 0


@pytest.mark.parametrize('payload_says, recorded, kept', [
    ('recv_bye', None, 'caller'),
    ('recv_bye', 'agent', 'agent'),
])
def test_the_webhook_end_keeps_a_hangup_direction_already_recorded(
        status_hook, webhook_auth, payload_says, recorded, kept):
    call = _fresh(status_hook)
    call.hangup_direction = recorded
    db.session.commit()

    status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                            json={'params': {'call_id': SID, 'call_state': 'ended',
                                             'hangup_disposition': payload_says}})

    assert _fresh(status_hook).hangup_direction == kept


def test_a_webhook_end_that_cannot_be_saved_asks_for_a_retry(status_hook, webhook_auth, monkeypatch):
    # It answered 200, so SignalWire never sent the end again and the call
    # stayed open until the sweep.
    original = CallLeg.end_all_open.__func__
    failures = []

    def end_all_open(cls, call_id, reason='hangup'):
        if not failures:
            failures.append(call_id)
            raise RuntimeError('database went away')
        return original(cls, call_id, reason)

    monkeypatch.setattr(CallLeg, 'end_all_open', classmethod(end_all_open))

    def report():
        return status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                       data={'CallSid': SID, 'CallStatus': 'completed'}).status_code

    assert report() == 500
    assert _fresh(status_hook).status == 'assigned'
    assert _events(status_hook, 'call_status') == []
    assert report() == 200
    assert _fresh(status_hook).status == 'ended'


def _transfer_in_flight(env, from_agent):
    """Dana is the target of a transfer Kim started; Kim's call is still
    marked as this one."""
    import json
    from app.services.call_transfer import transfer_marker_key
    env.redis.set(transfer_marker_key(SID), json.dumps({'to': env.dana.id, 'from': from_agent.id}))


def test_any_teardown_during_a_transfer_frees_the_agent_who_started_it(offer_app):
    # Only the return check freed them; a sweep or the webhook closing the
    # call first left them busy on it.
    import json
    from app.services.call_watchdog import reap_call
    _transfer_in_flight(offer_app, offer_app.kim)
    offer_app.redis.set(f'agent:{offer_app.kim.id}', json.dumps({'status': 'busy', 'current_call_id': SID}))

    assert reap_call(_fresh(offer_app)) is True

    assert offer_app.status_of(offer_app.kim) == 'after-call'
    assert offer_app.status_of(offer_app.dana) == 'available'


def test_a_transferring_agent_already_on_another_call_is_left_on_it(offer_app):
    import json
    from app.services.call_watchdog import reap_call
    _transfer_in_flight(offer_app, offer_app.kim)
    offer_app.redis.set(f'agent:{offer_app.kim.id}', json.dumps({'status': 'busy', 'current_call_id': 'next-call'}))

    assert reap_call(_fresh(offer_app)) is True

    assert offer_app.status_of(offer_app.kim) == 'busy'


def test_a_teardown_whose_agent_cannot_be_freed_is_left_for_the_next(offer_app, monkeypatch):
    # The claim is not kept unless the agent was freed: saved first, a Redis
    # failure would leave them Busy on an ended call, and every later
    # teardown would be turned away by the claim.
    import json
    from app.services.call_watchdog import reap_call
    offer_app.redis.set(f'agent:{offer_app.dana.id}', json.dumps({'status': 'busy', 'current_call_id': SID}))
    working_get = offer_app.redis.get

    def agent_reads_fail(key):
        if key.startswith('agent:'):
            raise ConnectionError('redis went away')
        return working_get(key)
    monkeypatch.setattr(offer_app.redis, 'get', agent_reads_fail)

    assert reap_call(_fresh(offer_app)) is None
    call = _fresh(offer_app)
    assert call.status not in Call.TERMINAL_STATUSES and call.teardown_completed_at is None
    assert _events(offer_app, 'call_ended') == []

    monkeypatch.setattr(offer_app.redis, 'get', working_get)
    assert reap_call(_fresh(offer_app)) is True
    assert offer_app.status_of(offer_app.dana) == 'available'
    assert _fresh(offer_app).status == 'ended'


def test_with_redis_unavailable_nothing_is_torn_down(offer_app, monkeypatch):
    from app.services import redis_service
    from app.services.call_watchdog import reap_call
    before = _fresh(offer_app).status
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: None)

    assert reap_call(_fresh(offer_app)) is None

    call = _fresh(offer_app)
    assert call.status == before and call.teardown_completed_at is None
    assert offer_app.hangups == []


def test_offering_a_freed_agent_the_next_caller_waits_for_the_teardown(offer_app, monkeypatch):
    # Freeing an offered agent to Available push-dispatches the next caller,
    # and a claim that loses its race rolls the session back: run inside the
    # teardown's transaction, that undid the teardown it then reported done.
    from app.services.call_watchdog import reap_call
    from app.services.queue_service import QueueService
    offered = []

    def lost_race(self, agent_id):
        offered.append(agent_id)
        db.session.rollback()
    monkeypatch.setattr(QueueService, '_push_dispatch_waiting_call', lost_race)

    assert reap_call(_fresh(offer_app)) is True

    assert offered == [str(offer_app.dana.id)]
    call = _fresh(offer_app)
    assert call.status == 'ended' and call.teardown_completed_at is not None

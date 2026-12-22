"""/api/webhooks/call-status reads every way a call can end.

A cXML-style ``completed``, ``busy``, ``no-answer`` or ``canceled`` runs
the same end-of-call cleanup as ``ended`` (queue entry removed, agent freed,
legs and conference closed). Written onto the row as is, ``busy`` and
``no-answer`` aren't terminal statuses and the call would stay open. A
payload with no status, or a body that isn't JSON, is a 400, not a crash.
"""
import pytest

from app import db
from app.models import Call

from test_call_offers import offer_app  # noqa: F401  (fixture)
from test_caller_presence import webhook_auth  # noqa: F401  (fixture)

SID = 'caller-leg-1'


@pytest.fixture()
def status_hook(offer_app, monkeypatch):
    from app.api.webhooks import webhooks_bp
    from app.services.queue_service import QueueService
    if 'webhooks' not in offer_app.app.blueprints:
        offer_app.app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    dequeued = []
    monkeypatch.setattr(QueueService, 'remove_call_from_all_queues',
                        lambda self, sid: dequeued.append(sid) or 1)
    offer_app.dequeued = dequeued
    offer_app.client = offer_app.app.test_client()
    return offer_app


def _row(env):
    db.session.expire_all()
    return Call.query.get(env.call.id)


@pytest.mark.parametrize('reported', ['completed', 'busy', 'no-answer', 'canceled'])
def test_every_cxml_end_ends_the_call_and_cleans_up(status_hook, webhook_auth, reported):
    resp = status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                   data={'CallSid': SID, 'CallStatus': reported})

    assert resp.status_code == 200
    call = _row(status_hook)
    assert call.status == 'ended' and call.ended_at is not None
    assert status_hook.dequeued == [SID]
    # Dana was only being offered the call: free again.
    assert status_hook.status_of(status_hook.dana) == 'available'


def test_a_failed_call_is_failed_and_cleaned_up(status_hook, webhook_auth):
    resp = status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                   json={'params': {'call_id': SID, 'call_state': 'failed'}})

    assert resp.status_code == 200
    assert _row(status_hook).status == 'failed'
    assert status_hook.dequeued == [SID]


@pytest.mark.parametrize('reported', ['ending', 'something-new'])
def test_a_status_that_changes_nothing_is_not_written(status_hook, webhook_auth, reported):
    resp = status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                   json={'params': {'call_id': SID, 'call_state': reported}})

    assert resp.status_code == 200
    assert _row(status_hook).status == 'assigned'
    assert status_hook.dequeued == []


def test_no_status_is_a_bad_request_not_a_crash(status_hook, webhook_auth):
    resp = status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                   json={'params': {'call_id': SID}})

    assert resp.status_code == 400
    assert _row(status_hook).status == 'assigned'


def test_a_body_that_is_not_json_is_a_bad_request_not_a_crash(status_hook, webhook_auth):
    resp = status_hook.client.post('/api/webhooks/call-status', headers=webhook_auth,
                                   data='not json', content_type='application/json')

    assert resp.status_code == 400

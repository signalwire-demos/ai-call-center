"""Only dispatch hands a waiting caller to an agent.

There is no pull path: no GET /api/queues/<id>/next, no caller taken when
PUT /api/queues/agent/status goes available, and no socket events
request_next_call, take_call, agent_status or end_call. A pull pops the head
caller off a queue with no claim in the database and no conference, so the
caller leaves the queue and nobody joins them. No page needs one, and any
signed-in client could call it.
"""
import json

import pytest

from app.utils.jwt_utils import generate_tokens

from test_call_offers import offer_app  # noqa: F401  (fixture)

WAITING = json.dumps({'call_id': 'waiting-leg', 'enqueued_at': '2026-10-27T12:00:00'})


@pytest.fixture()
def queues_api(offer_app, monkeypatch):
    from app import db
    from app.api.queues import queues_bp
    from app.models import Queue
    from app.services.queue_service import QueueService
    offer_app.app.register_blueprint(queues_bp, url_prefix='/api/queues')
    db.session.add(Queue(workspace_id=offer_app.call.workspace_id, slug='support',
                         display_name='Support', is_active=True))
    db.session.commit()
    # A caller waits at the head of every queue; anything that pops one shows.
    popped, dispatched = [], []
    monkeypatch.setattr(offer_app.redis, 'zrange', lambda *_a, **_k: [WAITING], raising=False)
    monkeypatch.setattr(offer_app.redis, 'zrem', lambda _key, *values: popped.extend(values) or 1,
                        raising=False)
    monkeypatch.setattr(QueueService, '_push_dispatch_waiting_call',
                        lambda self, agent_id: dispatched.append(str(agent_id)))
    offer_app.popped, offer_app.dispatched = popped, dispatched
    offer_app.client = offer_app.app.test_client()
    return offer_app


def _auth(user):
    return {'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"}


def test_going_available_over_rest_takes_no_caller(queues_api):
    resp = queues_api.client.put('/api/queues/agent/status', json={'status': 'available'},
                                 headers=_auth(queues_api.kim))

    assert resp.status_code == 200 and resp.get_json() == {'status': 'available'}
    assert queues_api.popped == []
    # The caller reaches them the one way that claims and connects: an offer.
    assert queues_api.dispatched == [str(queues_api.kim.id)]


def test_there_is_no_pull_endpoint(queues_api):
    resp = queues_api.client.get('/api/queues/support/next', headers=_auth(queues_api.kim))

    assert resp.status_code in (404, 405)
    assert queues_api.popped == []


def test_the_legacy_socket_events_are_gone():
    from app import socketio
    import app.services.callcenter_socketio as cc_sio

    events = {handler[0] for handler in socketio.handlers}
    # 'agent_status' too: a page sets its status over REST
    # (PUT /api/queues/agent/status); the socket event only goes to pages.
    assert not events & {'request_next_call', 'take_call', 'end_call', 'agent_status'}
    assert not hasattr(cc_sio, 'agent_statuses')
    assert not hasattr(cc_sio, 'check_and_assign_queued_call')
    assert not hasattr(cc_sio, 'dequeue_call')


def test_the_queue_service_has_no_pull():
    from app.services.queue_service import QueueService
    assert not hasattr(QueueService, 'dequeue_call')

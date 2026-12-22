"""An agent's page reads and changes their status over HTTP, and shows the
status the server answers with.

Over HTTP an expired access token is refreshed and the request retried. A
socket message carries the stored token as is, so a change sent right after
a fresh load can be refused, and a page that doesn't see the refusal shows
Available while the account stays Offline and is never offered a call.
"""
import json

from test_call_offers import offer_app  # noqa: F401  (fixture)
from test_no_pull_dequeue import _auth, queues_api  # noqa: F401  (fixture)


def _get(env, user):
    return env.client.get('/api/queues/agent/status', headers=_auth(user))


def _put(env, user, status):
    return env.client.put('/api/queues/agent/status', json={'status': status}, headers=_auth(user))


def _pool(env, monkeypatch, *agents):
    members = {str(a.id) for a in agents}
    monkeypatch.setattr(env.redis, 'sismember',
                        lambda key, member: key == 'agents:available' and member in members, raising=False)


def test_a_page_reads_the_accounts_status(queues_api):
    queues_api.redis.set(f'agent:{queues_api.kim.id}', json.dumps({'status': 'break'}))

    resp = _get(queues_api, queues_api.kim)

    assert resp.status_code == 200 and resp.get_json() == {'status': 'break'}


def test_no_status_on_record_reads_as_offline(queues_api, monkeypatch):
    _pool(queues_api, monkeypatch)

    assert _get(queues_api, queues_api.kim).get_json() == {'status': 'offline'}


def test_an_agent_routing_still_offers_calls_to_reads_as_available(queues_api, monkeypatch):
    """The status key expires after 8 h; membership of the pool doesn't."""
    _pool(queues_api, monkeypatch, queues_api.kim)

    assert _get(queues_api, queues_api.kim).get_json() == {'status': 'available'}


def test_a_change_answers_with_the_status_now(queues_api):
    resp = _put(queues_api, queues_api.kim, 'break')

    assert resp.status_code == 200 and resp.get_json() == {'status': 'break'}
    assert queues_api.status_of(queues_api.kim) == 'break'


def test_on_a_call_the_answer_says_why_the_status_did_not_change(queues_api):
    """Dana is Busy on the caller's call (the fixture)."""
    resp = _put(queues_api, queues_api.dana, 'available')

    assert resp.get_json() == {'status': 'busy', 'reason': 'on_call'}
    assert queues_api.status_of(queues_api.dana) == 'busy'


def test_the_pages_own_wrap_up_is_accepted(queues_api):
    resp = _put(queues_api, queues_api.kim, 'after-call')

    assert resp.status_code == 200 and resp.get_json() == {'status': 'after-call'}


def test_a_busy_only_for_a_leg_is_noted_as_one(queues_api):
    # A backup ring or a Whisper this tab joined (agent_presence.browser_back).
    key = f'presence_busy_for_leg:{queues_api.kim.id}'
    resp = queues_api.client.put('/api/queues/agent/status', json={'status': 'busy', 'for': 'leg'},
                                 headers=_auth(queues_api.kim))

    assert resp.get_json() == {'status': 'busy'} and queues_api.redis.get(key)

    _put(queues_api, queues_api.kim, 'busy')       # then chosen plainly
    assert not queues_api.redis.get(key)


def test_an_unknown_status_or_no_body_is_refused(queues_api):
    assert _put(queues_api, queues_api.kim, 'lunch').status_code == 400
    resp = queues_api.client.put('/api/queues/agent/status', data='not json',
                                 headers=_auth(queues_api.kim))
    assert resp.status_code == 400


def test_the_socket_status_messages_are_gone():
    from app import socketio

    events = {handler[0] for handler in socketio.handlers}
    assert not events & {'set_agent_status', 'get_agent_status'}

"""The queue's Lua scripts, on a real Redis.

A call's queue entries are removed (and, on enqueue, replaced) by one script
each, because read-then-ZREM let an entry rewritten in between survive, and
two enqueues of one call at once left it queued twice. The other tests run
a Python stand-in for the scripts; this runs the Lua.

Skipped unless TEST_REDIS_URL names a throwaway Redis (it flushes the
database it is given, so the URL must say /15 or name a host with "test" in
it). One way:

    docker run -d --rm --name queue-redis-test --network callcenter-network redis:7-alpine
    docker exec -e TEST_REDIS_URL=redis://queue-redis-test:6379/15 \\
        callcenter-backend python -m pytest tests/test_queue_scripts_redis.py
    docker stop queue-redis-test
"""
import json
import os

import pytest

URL = os.environ.get('TEST_REDIS_URL')
pytestmark = pytest.mark.skipif(not URL, reason='needs TEST_REDIS_URL, a throwaway Redis')

KEY = 'ws:1:queue:support'


@pytest.fixture()
def r():
    import redis
    from urllib.parse import urlparse
    parsed = urlparse(URL)
    if 'test' not in (parsed.hostname or '') and parsed.path != '/15':
        pytest.fail('TEST_REDIS_URL must be a throwaway Redis (host with "test" in it, or db /15): it is flushed')
    client = redis.Redis.from_url(URL, decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


def _entry(call_id, n=0):
    return json.dumps({'call_id': call_id, 'n': n})


def _run(r, script, *args):
    from app.services.queue_service import QueueService
    return r.eval(getattr(QueueService, script), 1, KEY, *args)


def test_remove_takes_every_entry_of_the_call_and_nothing_else(r):
    r.zadd(KEY, {_entry('a', 1): 1, _entry('a', 2): 2, _entry('b'): 3, 'not json': 4})

    assert _run(r, '_REMOVE_CALL_LUA', 'a') == 2

    assert r.zrange(KEY, 0, -1) == [_entry('b'), 'not json']


def test_replace_leaves_the_call_once_with_its_new_entry(r):
    r.zadd(KEY, {_entry('a', 1): 1, _entry('a', 2): 2, _entry('b'): 3})

    assert _run(r, '_REPLACE_CALL_LUA', 'a', repr(5000001.25), _entry('a', 3)) == 2

    assert r.zrange(KEY, 0, -1, withscores=True) == [(_entry('b'), 3.0), (_entry('a', 3), 5000001.25)]


def test_enqueue_twice_queues_the_call_once(r, monkeypatch):
    from flask import Flask
    from app import db
    from app.models import Workspace
    from app.services.queue_service import QueueService
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Scripts WS')
        db.session.add(ws)
        db.session.commit()
        service = QueueService(r, workspace_id=ws.id)
        service.enqueue_call('caller-1', 'support', priority=5)
        service.enqueue_call('caller-1', 'support', priority=2)
        line = [json.loads(m) for m in r.zrange(service._ws_queue_key('support'), 0, -1)]
        db.session.remove()
        db.drop_all()

    assert [(e['call_id'], e['priority']) for e in line] == [('caller-1', 2)]

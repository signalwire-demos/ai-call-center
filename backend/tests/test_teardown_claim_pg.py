"""Two sessions tearing one call down at once, on Postgres.

The teardown claim (call_watchdog.reap_call) rests on Postgres's row lock: a
second contender's conditional UPDATE waits for the first's transaction,
then re-checks its WHERE against what the first committed. SQLite, these
tests' usual database (one connection, no row locks), can't show that;
test_teardown_claim.py has the behaviours.

Skipped unless TEST_POSTGRES_URL names a throwaway database. Its tables are
dropped and recreated, so its name must contain "test". One way:

    docker run -d --rm --name teardown-pg-test --network callcenter-network \\
        -e POSTGRES_HOST_AUTH_METHOD=trust -e POSTGRES_DB=teardown_test \\
        pgvector/pgvector:0.8.0-pg15
    docker exec -e TEST_POSTGRES_URL=postgresql://postgres@teardown-pg-test/teardown_test \\
        callcenter-backend python -m pytest tests/test_teardown_claim_pg.py
    docker stop teardown-pg-test
"""
import os
import threading
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

from test_caller_presence import webhook_auth  # noqa: F401  (fixture)

URL = os.environ.get('TEST_POSTGRES_URL')
pytestmark = pytest.mark.skipif(not URL, reason='needs TEST_POSTGRES_URL, a throwaway Postgres database')

SID = 'pg-leg-1'
WAIT = 10


@pytest.fixture()
def pg(monkeypatch):
    if 'test' not in (make_url(URL).database or ''):
        pytest.fail('TEST_POSTGRES_URL must name a throwaway database, with "test" in its name: '
                    'its tables are dropped')
    from flask import Flask
    import app as app_pkg
    from app import db
    from app.api.webhooks import webhooks_bp
    from app.models import Call, User, Workspace

    emits, hangups = [], []
    monkeypatch.setattr(app_pkg.socketio, 'emit', lambda event, data=None, **k: emits.append(event))
    from app.services import redis_service
    from test_coach_sidecar import FakeRedis
    fake_redis = FakeRedis()
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: fake_redis)
    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api',
                        lambda: SimpleNamespace(end_call=lambda sid: hangups.append(sid)))
    import app.services.contact_enrichment as contact_enrichment
    monkeypatch.setattr(contact_enrichment, 'finalize_call_memory', lambda call: None)

    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=URL, SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    with app.app_context():
        db.drop_all()
        db.create_all()
        ws = Workspace(name='PG WS')
        db.session.add(ws)
        db.session.flush()
        owner = User(workspace_id=ws.id, email='owner@example.test', password_hash='x', name='Owner', role='agent')
        db.session.add(owner)
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=owner.id, signalwire_call_sid=SID, destination='+15555550200',
                    destination_type='phone', direction='inbound', handler_type='human', status='waiting',
                    queue_id='support')
        db.session.add(call)
        db.session.commit()
        call_id = call.id
        db.session.remove()
    yield SimpleNamespace(app=app, call_id=call_id, emits=emits, hangups=hangups)
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


def _in_thread(env, results, name, work):
    """``work()`` in its own thread, app context and so database session."""
    from app import db

    def run():
        with env.app.app_context():
            try:
                results[name] = work()
            except Exception as e:  # surfaced by the asserts on results
                results[name] = e
            finally:
                db.session.remove()

    thread = threading.Thread(target=run, name=name, daemon=True)
    thread.start()
    return thread


def _reaper(env):
    from app import db
    from app.models import Call
    from app.services.call_watchdog import reap_call
    return lambda: reap_call(db.session.get(Call, env.call_id))


def _webhook(env, auth):
    return lambda: env.app.test_client().post(
        '/api/webhooks/call-status', headers=auth, data={'CallSid': SID, 'CallStatus': 'completed'},
    ).status_code


def _hold_the_first_teardown(monkeypatch, fail=False):
    """The first teardown to reach its leg cleanup waits there, inside its
    transaction, holding the claim's row lock until ``go`` is set; with
    ``fail`` it then raises (its teardown rolls back)."""
    from app.models import CallLeg
    original = CallLeg.end_all_open.__func__
    gate = SimpleNamespace(inside=threading.Event(), go=threading.Event(), used=False, lock=threading.Lock())

    def end_all_open(cls, call_id, reason='hangup'):
        with gate.lock:
            first, gate.used = not gate.used, True
        if first:
            gate.inside.set()
            assert gate.go.wait(WAIT)
            if fail:
                raise RuntimeError('the first teardown failed')
        return original(cls, call_id, reason)

    monkeypatch.setattr(CallLeg, 'end_all_open', classmethod(end_all_open))
    return gate


def _lock_waiters(env):
    from app import db
    with env.app.app_context():
        with db.engine.connect() as conn:
            return conn.execute(text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )).scalar()


def _until(check):
    deadline = time.time() + WAIT
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


def _row(env):
    from app import db
    from app.models import Call
    with env.app.app_context():
        call = db.session.get(Call, env.call_id)
        row = SimpleNamespace(status=call.status, end_reason=call.end_reason,
                              torn_down=call.teardown_completed_at is not None)
        db.session.remove()
        return row


def _race(env, first_work, second_work):
    """``first_work`` claims and is held inside its teardown; ``second_work``
    starts then, and must be seen waiting on the row lock before the first
    is let go."""
    results = {}
    first = _in_thread(env, results, 'first', first_work)
    assert env.gate.inside.wait(WAIT), results
    second = _in_thread(env, results, 'second', second_work)
    assert _until(lambda: _lock_waiters(env) >= 1), 'the second teardown never waited on the row lock'
    assert 'second' not in results
    env.gate.go.set()
    first.join(WAIT)
    second.join(WAIT)
    return results


def test_the_second_teardown_waits_for_the_first_then_finds_it_done(pg, monkeypatch):
    pg.gate = _hold_the_first_teardown(monkeypatch)

    results = _race(pg, _reaper(pg), _reaper(pg))

    assert results == {'first': True, 'second': False}
    assert pg.emits.count('call_ended') == 1
    assert pg.hangups == [SID]
    row = _row(pg)
    assert row.status == 'ended' and row.torn_down


def test_a_teardown_that_rolls_back_leaves_the_call_to_the_one_waiting(pg, monkeypatch):
    pg.gate = _hold_the_first_teardown(monkeypatch, fail=True)

    results = _race(pg, _reaper(pg), _reaper(pg))

    assert results == {'first': None, 'second': True}
    assert pg.emits.count('call_ended') == 1
    row = _row(pg)
    assert row.status == 'ended' and row.torn_down


@pytest.mark.parametrize('webhook_first', [True, False])
def test_the_call_status_webhook_and_a_reaper_tear_down_once(pg, monkeypatch, webhook_auth, webhook_first):
    pg.gate = _hold_the_first_teardown(monkeypatch)
    webhook, reaper = _webhook(pg, webhook_auth), _reaper(pg)

    results = _race(pg, *((webhook, reaper) if webhook_first else (reaper, webhook)))

    assert (results['first'], results['second']) == ((200, False) if webhook_first else (True, 200))
    assert pg.emits.count('call_ended') == 1
    assert pg.emits.count('call_update') == 1
    assert _row(pg).status == 'ended'


def test_a_reason_another_session_committed_is_kept(pg, monkeypatch):
    # The watchdog loaded the call with no end reason; the hold release then
    # committed callback_scheduled from another session.
    from app import db
    from app.models import Call
    from app.services.call_watchdog import reap_call
    loaded, go = threading.Event(), threading.Event()

    def watchdog():
        call = db.session.get(Call, pg.call_id)
        assert call.end_reason is None
        loaded.set()
        assert go.wait(WAIT)
        return reap_call(call)

    results = {}
    thread = _in_thread(pg, results, 'watchdog', watchdog)
    assert loaded.wait(WAIT)
    with pg.app.app_context():
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE calls SET end_reason = 'callback_scheduled' WHERE id = :id"),
                         {'id': pg.call_id})
    go.set()
    thread.join(WAIT)

    assert results == {'watchdog': True}
    row = _row(pg)
    assert row.status == 'ended' and row.end_reason == 'callback_scheduled'

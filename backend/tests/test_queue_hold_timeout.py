"""Hold timeout and the SWML hold cycle.

The caller's own leg drives the hold: each cycle document plays the
position and music and ``transfer``s back to /api/queues/<slug>/hold, and
``queue_dispatch.hold_cycle_swml`` answers with the next decision. (REST
audio pushed into a conference-parked leg is answered 200 and never
played.) These tests pin that state machine: announcements phrased and paced
right, the ``max_wait_before_ai_fallback`` cap enforced with a durable
Callback promise the caller actually hears before the hangup, dispatch and
teardown races resolved in the winner's favor, and the release teardown
closing the row without relabeling it.
"""

from datetime import datetime, timedelta
import json

import pytest
from flask import Flask

from app import db
from app.models import Call, Callback, Queue, User, Workspace
from app.services import call_watchdog, queue_dispatch
from app.services import redis_service, signalwire_api


CALL_SID = 'call-hold-timeout-test'
QUEUE_SLUG = 'support'
BASE_URL = 'http://backend.test'


# ---------------------------------------------------------------------------
# Fixtures / doubles
# ---------------------------------------------------------------------------

@pytest.fixture()
def hold_app():
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=True,
    )
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


class FakeRedis:
    """Stands in for Redis: a static queue-zset reply plus the heartbeat set.
    ``zrange_error`` simulates a Redis outage mid-hold."""

    def __init__(self, members=None, zrange_error=None):
        self.members = list(members or [])
        self.zrange_error = zrange_error
        self.heartbeats = []

    def zrange(self, _key, _start, _stop):
        if self.zrange_error is not None:
            raise self.zrange_error
        return list(self.members)

    def set(self, key, value, ex=None):
        self.heartbeats.append((key, ex))


class FakeSignalWire:
    def __init__(self):
        self.ended = []

    def end_call(self, call_sid):
        self.ended.append(call_sid)
        return {'ok': True}


def _entry(*, waited_seconds, call_sid=CALL_SID):
    """A queue-zset member for a caller who has been waiting that long."""
    enqueued_at = datetime.utcnow() - timedelta(seconds=waited_seconds)
    return json.dumps({
        'call_id': call_sid,
        'queue_id': QUEUE_SLUG,
        'priority': 5,
        'context': {'customer_name': 'Dana Reyes', 'reason': 'billing dispute'},
        'caller_info': {'number': '+15555550123', 'name': 'Dana Reyes'},
        'enqueued_at': enqueued_at.isoformat(),
    })


def _seed(*, max_wait=120, from_number='+15555550123'):
    """Workspace + queue + a waiting inbound call. Returns (workspace, call)."""
    workspace = Workspace(name='Hold timeout test')
    db.session.add(workspace)
    db.session.flush()

    owner = User(
        workspace_id=workspace.id,
        email='agent@example.test',
        password_hash='not-used',
        name='Agent One',
    )
    db.session.add(owner)
    db.session.flush()

    db.session.add(Queue(
        workspace_id=workspace.id,
        slug=QUEUE_SLUG,
        display_name='Support',
        routing_strategy='round_robin',
        max_wait_before_ai_fallback=max_wait,
    ))
    call = Call(
        workspace_id=workspace.id,
        user_id=owner.id,
        signalwire_call_sid=CALL_SID,
        from_number=from_number,
        destination='+15555559999',
        destination_type='phone',
        direction='inbound',
        handler_type='human',
        status='waiting',
        queue_id=QUEUE_SLUG,
        conference_name=f'interaction-{CALL_SID}',
        ai_context=json.dumps({'reason': 'billing dispute', 'customer_name': 'Dana Reyes'}),
    )
    db.session.add(call)
    db.session.commit()
    return workspace, call


@pytest.fixture()
def wiring(monkeypatch):
    """Neutralise everything outside the unit: SignalWire REST, Redis, the
    queue-service dequeue, Socket.IO sleeps/emits, and the background-task
    spawner (captured so tests can run the teardown synchronously)."""
    api = FakeSignalWire()
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: api)

    slept = []
    spawned = []
    from app import socketio
    monkeypatch.setattr(socketio, 'sleep', lambda seconds: slept.append(seconds))
    monkeypatch.setattr(socketio, 'emit', lambda *a, **k: None)
    monkeypatch.setattr(
        socketio, 'start_background_task',
        lambda fn, *args: spawned.append((fn, args)),
    )

    dequeued = []
    from app.services.queue_service import QueueService
    monkeypatch.setattr(
        QueueService, 'remove_call_from_all_queues',
        lambda self, call_id: dequeued.append(call_id) or 1,
    )
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: FakeRedis())

    return {'api': api, 'slept': slept, 'dequeued': dequeued, 'spawned': spawned}


def _use_zset(monkeypatch, fake_redis):
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: fake_redis)
    return fake_redis


def _cycle(cycle=2):
    """One decision of the hold state machine."""
    return queue_dispatch.hold_cycle_swml(CALL_SID, QUEUE_SLUG, cycle, BASE_URL)


# --- SWML document probes ---------------------------------------------------

def _verbs(doc):
    return doc['sections']['main']


def _play_urls(doc):
    urls = []
    for verb in _verbs(doc):
        if isinstance(verb, dict) and 'play' in verb:
            p = verb['play']
            if 'urls' in p:
                urls.extend(p['urls'])
            if 'url' in p:
                urls.append(p['url'])
    return urls


def _spoken(doc):
    return ' '.join(
        u[len('say:'):] for u in _play_urls(doc)
        if isinstance(u, str) and u.startswith('say:')
    )


def _queue_wait(doc):
    """The enter_queue of the document's hold segment, or None."""
    for verb in _verbs(doc):
        if isinstance(verb, dict) and 'enter_queue' in verb:
            return verb['enter_queue']
    return None


def _hears_hold_music(doc):
    """Our music, waiting in SignalWire's queue or (the fallback) played."""
    wait = _queue_wait(doc)
    if wait and 'hold-music' in str(wait.get('wait_url')):
        return True
    return any('hold-music' in str(u) for u in _play_urls(doc))


def _transfer_dest(doc):
    for verb in _verbs(doc):
        if isinstance(verb, dict) and 'transfer' in verb:
            return verb['transfer']['dest']
    return None


def _joins_conference(doc):
    return any(isinstance(v, dict) and 'join_conference' in v for v in _verbs(doc))


def _hangs_up(doc):
    return 'hangup' in _verbs(doc)


def _run_spawned_teardown(wiring, hold_app):
    """Execute the captured release teardown synchronously (its sleep is
    stubbed by the wiring fixture)."""
    assert wiring['spawned'], 'expected a release teardown to be scheduled'
    fn, args = wiring['spawned'][-1]
    assert fn is queue_dispatch._release_teardown
    fn(*args)


# ---------------------------------------------------------------------------
# The setting is read at all
# ---------------------------------------------------------------------------

def test_hold_cap_reads_the_queue_setting(hold_app):
    workspace, _call = _seed(max_wait=90)
    assert queue_dispatch._queue_hold_cap_seconds(QUEUE_SLUG, workspace.id) == 90


def test_hold_cap_zero_means_disabled(hold_app):
    workspace, _call = _seed(max_wait=0)
    assert queue_dispatch._queue_hold_cap_seconds(QUEUE_SLUG, workspace.id) is None


def test_hold_cap_is_none_for_a_missing_queue(hold_app):
    workspace, _call = _seed()
    assert queue_dispatch._queue_hold_cap_seconds('nonexistent', workspace.id) is None


def test_hold_cap_does_not_read_another_workspaces_queue(hold_app):
    """Slugs repeat across workspaces; the hold endpoint runs with no request
    context, so the ORM auto-scope is inactive and the filter must be
    explicit."""
    workspace, _call = _seed(max_wait=90)
    other = Workspace(name='Other tenant')
    db.session.add(other)
    db.session.flush()
    db.session.add(Queue(
        workspace_id=other.id, slug=QUEUE_SLUG, display_name='Support',
        max_wait_before_ai_fallback=15,
    ))
    db.session.commit()

    assert queue_dispatch._queue_hold_cap_seconds(QUEUE_SLUG, workspace.id) == 90
    assert queue_dispatch._queue_hold_cap_seconds(QUEUE_SLUG, other.id) == 15


def test_waited_seconds_keys_off_the_preserved_enqueue_clock():
    assert queue_dispatch._waited_seconds(json.loads(_entry(waited_seconds=140))) >= 139
    assert queue_dispatch._waited_seconds(None) is None
    assert queue_dispatch._waited_seconds({}) is None
    assert queue_dispatch._waited_seconds({'enqueued_at': 'not-a-timestamp'}) is None


# ---------------------------------------------------------------------------
# Cycle documents: what the caller hears while holding
# ---------------------------------------------------------------------------

def test_cycle_announces_position_and_keeps_holding_below_the_cap(
    hold_app, wiring, monkeypatch,
):
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=30)]))

    doc = _cycle(cycle=2)

    spoken = _spoken(doc)
    assert 'number 1 in the queue' in spoken
    assert 'Please continue holding' in spoken
    # Music between announcements, waiting in SignalWire's queue (whose
    # leave reports a hangup), then back to the hold endpoint for the next
    # decision, never a hangup mid-hold.
    assert _hears_hold_music(doc)
    wait = _queue_wait(doc)
    assert wait['queue_name'] == f'hold_{QUEUE_SLUG}'
    assert wait['wait_time'] == queue_dispatch.HOLD_MUSIC_SECONDS
    assert f'/api/queues/hold-status?call_sid={CALL_SID}' in wait['status_url']
    dest = _transfer_dest(doc)
    assert dest and f'/api/queues/{QUEUE_SLUG}/hold' in dest and 'n=3' in dest
    assert not _hangs_up(doc)

    assert db.session.query(Callback).count() == 0
    db.session.refresh(call)
    assert call.status == 'waiting'
    assert call.end_reason is None


def test_a_hold_queue_name_is_never_a_queue_slug():
    """Hold queues live outside the slug namespace: ``hold-support`` is a
    slug an admin can create, ``hold_support`` is not."""
    import re
    slug_rule = re.compile(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?$')   # api/admin.py
    for slug in ('support', 'hold-support', 'a', 'billing-2'):
        assert slug_rule.match(slug)
        assert not slug_rule.match(queue_dispatch.native_hold_queue_name(slug))


def test_first_cycle_skips_the_announcement(hold_app, wiring, monkeypatch):
    """The entry greeting said the position seconds ago, so cycle 1 is music
    only, so the caller doesn't hear their position twice back-to-back."""
    workspace, _call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=2)]))

    doc = _cycle(cycle=1)

    assert _spoken(doc) == ''
    assert _hears_hold_music(doc)
    assert 'n=2' in (_transfer_dest(doc) or '')


def test_cycle_lands_on_the_cap_instead_of_overshooting(
    hold_app, wiring, monkeypatch,
):
    """When less than one full segment remains before the cap, the segment is
    the remainder, so the promise fires on time: the queue's wait_time stops
    the music there."""
    workspace, _call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=100)]))

    doc = _cycle(cycle=3)

    wait = _queue_wait(doc)
    assert wait and wait['wait_time'] <= 20 - 5
    assert _transfer_dest(doc)


def test_the_played_fallback_lands_on_the_cap_with_silence(
    hold_app, wiring, monkeypatch,
):
    """Played music can't be cut short, so the fallback pads the remainder
    with silence instead of starting a whole segment."""
    doc = queue_dispatch._cycle_swml(
        BASE_URL, QUEUE_SLUG, CALL_SID, 3, 1, 100, 120, native=False,
    )

    assert _queue_wait(doc) is None
    silence = [u for u in _play_urls(doc) if str(u).startswith('silence:')]
    assert silence, f'expected a silence tail, got {_play_urls(doc)}'
    assert float(silence[0].split(':', 1)[1]) <= 20 - 5 + 0.01
    assert not any('hold-music' in str(u) for u in _play_urls(doc))
    assert _transfer_dest(doc)


def test_cycle_heartbeats_so_the_watchdog_keeps_off(hold_app, wiring, monkeypatch):
    workspace, _call = _seed(max_wait=120)
    zset = _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=30)]))

    _cycle(cycle=2)

    assert f'call_heartbeat:{CALL_SID}' in [key for key, _ in zset.heartbeats]


def test_redis_outage_keeps_the_caller_cycling(hold_app, wiring, monkeypatch):
    """A Redis blip reads as 'unknown', not 'gone': the caller keeps
    hearing music (no position claim we can't back) and the next fetch
    retries the decision."""
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis(zrange_error=RuntimeError('redis down')))

    doc = _cycle(cycle=4)

    assert _spoken(doc) == ''
    assert _hears_hold_music(doc)
    assert _transfer_dest(doc)
    assert not _hangs_up(doc)
    db.session.refresh(call)
    assert call.status == 'waiting'


# ---------------------------------------------------------------------------
# The cap is enforced: durable promise, audible release
# ---------------------------------------------------------------------------

def test_release_claims_mints_and_promises_once_the_cap_is_exceeded(
    hold_app, wiring, monkeypatch,
):
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=180)]))

    doc = _cycle(cycle=5)

    callback = db.session.query(Callback).one()
    assert callback.phone_number == '+15555550123'
    assert callback.queue_id == QUEUE_SLUG
    assert callback.status == 'pending'
    # Triage context is carried forward, not overwritten by the system note.
    assert callback.reason == 'billing dispute'
    assert callback.caller_name == 'Dana Reyes'
    assert 'hold timeout' in (callback.notes or '')
    assert callback.workspace_id == workspace.id

    # The caller is told, truthfully, in the same document that hangs up:
    # the promise is durable before any audio that mentions it can play.
    spoken = _spoken(doc)
    assert 'callback list' in spoken
    assert 'in the queue' not in spoken
    assert _hangs_up(doc)
    assert _transfer_dest(doc) is None

    # Dequeued before the goodbye plays; row already classified.
    assert CALL_SID in wiring['dequeued']
    db.session.refresh(call)
    assert call.end_reason == queue_dispatch.END_REASON_CALLBACK_SCHEDULED

    # The delayed teardown closes the row and keeps the classification.
    _run_spawned_teardown(wiring, hold_app)
    assert CALL_SID in wiring['api'].ended
    db.session.refresh(call)
    assert call.status == 'ended'
    assert call.ended_at is not None
    assert call.end_reason == queue_dispatch.END_REASON_CALLBACK_SCHEDULED


def test_release_loses_to_an_agent_who_just_took_the_call(
    hold_app, wiring, monkeypatch,
):
    """Push-dispatch runs in another greenlet and can claim the call between
    the cap check and the release. It wins, and the caller keeps holding
    for that agent's answer, not a goodbye."""
    workspace, call = _seed(max_wait=120)
    agent = db.session.query(User).one()
    call.assigned_agent_id = agent.id
    call.status = 'assigned'
    db.session.commit()
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=180)]))

    doc = _cycle(cycle=5)

    assert not _hangs_up(doc)
    assert not _joins_conference(doc)      # held until the agent answers
    assert 'hold' in _transfer_dest(doc)
    assert db.session.query(Callback).count() == 0
    db.session.refresh(call)
    assert call.status == 'assigned'
    assert call.end_reason is None


def test_an_outbound_callers_callback_goes_to_them_not_to_us(
    hold_app, wiring, monkeypatch,
):
    """On a call we placed, from_number is our own number: the customer is the
    destination, and the callback goes there."""
    workspace, call = _seed(max_wait=120, from_number='+15005550006')
    call.direction = 'outbound'
    call.destination = '+15555550177'
    db.session.commit()
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=180)]))

    _cycle(cycle=5)

    assert db.session.query(Callback).one().phone_number == '+15555550177'


def test_release_does_not_promise_a_callback_without_a_dialable_number(
    hold_app, wiring, monkeypatch,
):
    workspace, call = _seed(max_wait=120, from_number=None)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=180)]))

    doc = _cycle(cycle=5)

    assert db.session.query(Callback).count() == 0
    # Still bounded, but the announcement makes no promise it can't keep.
    spoken = _spoken(doc)
    assert 'callback' not in spoken.lower()
    assert 'try your call again' in spoken
    assert _hangs_up(doc)

    _run_spawned_teardown(wiring, hold_app)
    db.session.refresh(call)
    assert call.status == 'ended'


def test_release_reuses_a_pending_callback_instead_of_minting_a_second(
    hold_app, wiring, monkeypatch,
):
    """A redelivered release (or a re-enqueued caller) must not end up with
    two live promises for one call."""
    workspace, call = _seed(max_wait=120)
    existing = Callback(
        workspace_id=workspace.id,
        call_id=call.id,
        queue_id=QUEUE_SLUG,
        phone_number='+15555550123',
        caller_name='Dana Reyes',
        requested_at=datetime.utcnow(),
        expires_at=datetime.utcnow() + timedelta(hours=24),
    )
    db.session.add(existing)
    db.session.commit()
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=180)]))

    doc = _cycle(cycle=5)

    assert db.session.query(Callback).count() == 1
    # It still counts as a promise, so the caller hears the callback wording.
    assert 'callback list' in _spoken(doc)
    db.session.refresh(call)
    assert call.end_reason == queue_dispatch.END_REASON_CALLBACK_SCHEDULED


def test_ceiling_bounds_a_disabled_cap_without_promising(
    hold_app, wiring, monkeypatch,
):
    """An admin-disabled cap must not mean 'cycle forever', and it must not
    silently start scheduling callbacks either."""
    workspace, call = _seed(max_wait=0)
    _use_zset(monkeypatch, FakeRedis([
        _entry(waited_seconds=queue_dispatch.HOLD_LOOP_CEILING_SECONDS + 60),
    ]))

    doc = _cycle(cycle=80)

    assert db.session.query(Callback).count() == 0
    assert 'callback' not in _spoken(doc).lower()
    assert _hangs_up(doc)
    assert CALL_SID in wiring['dequeued']
    # Claimed like the cap's release, so nothing connects the caller during
    # the goodbye.
    db.session.refresh(call)
    assert call.end_reason == queue_dispatch.END_REASON_HOLD_CEILING


# ---------------------------------------------------------------------------
# Other decision branches
# ---------------------------------------------------------------------------

class _RememberingRedis(FakeRedis):
    """The queue zset plus get/set that keep what was set."""

    def __init__(self, members=None):
        super().__init__(members)
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        super().set(key, value, ex=ex)
        self.store[key] = value

    def delete(self, key):
        self.store.pop(key, None)


def test_a_caller_missing_from_the_queue_for_one_fetch_keeps_holding(
    hold_app, wiring, monkeypatch,
):
    """A requeue commits 'waiting' a moment before it re-adds the entry, and
    a dispatch dequeues a moment after its claim. A fetch in between must not
    release, and hang up, a caller who is back in line or being offered."""
    _seed(max_wait=120)
    _use_zset(monkeypatch, _RememberingRedis([]))

    doc = _cycle(cycle=3)

    assert not _hangs_up(doc)
    assert _hears_hold_music(doc)
    assert wiring['spawned'] == []          # no teardown scheduled


def test_a_caller_still_missing_on_the_next_fetch_is_released(
    hold_app, wiring, monkeypatch,
):
    _seed(max_wait=120)
    _use_zset(monkeypatch, _RememberingRedis([]))

    _cycle(cycle=3)
    doc = _cycle(cycle=4)

    assert _hangs_up(doc)
    assert 'callback' not in _spoken(doc).lower()


def test_a_miss_between_fetches_that_found_the_caller_is_not_a_second_miss(
    hold_app, wiring, monkeypatch,
):
    """Missing, then queued, then missing again: two separate blips, not
    two misses in a row."""
    _seed(max_wait=120)
    fake = _use_zset(monkeypatch, _RememberingRedis([]))

    _cycle(cycle=3)
    fake.members = [_entry(waited_seconds=30)]
    _cycle(cycle=4)
    fake.members = []
    doc = _cycle(cycle=5)

    assert not _hangs_up(doc)


def test_a_dispatched_caller_holds_until_the_agent_answers(
    hold_app, wiring, monkeypatch,
):
    """Offered, not yet answered: music while it rings (no position: they're
    being connected), never "no longer queued" (dispatch dequeued them)."""
    workspace, call = _seed(max_wait=120)
    agent = db.session.query(User).one()
    call.assigned_agent_id = agent.id
    call.status = 'assigned'
    db.session.commit()
    _use_zset(monkeypatch, FakeRedis([]))

    doc = _cycle(cycle=3)

    assert not _joins_conference(doc)
    assert not _hangs_up(doc)
    # In SignalWire's queue too: a caller who hangs up while the offer rings
    # is seen at once, not offered to the agent until the hold goes quiet.
    assert _hears_hold_music(doc) and _queue_wait(doc)
    assert 'n=4' in _transfer_dest(doc)


def test_dispatched_caller_is_sent_into_the_conference(
    hold_app, wiring, monkeypatch,
):
    """Answered (the Answer's own move didn't land first): the next fetch
    joins them."""
    workspace, call = _seed(max_wait=120)
    agent = db.session.query(User).one()
    call.assigned_agent_id = agent.id
    call.status = 'assigned'
    db.session.commit()
    # Dispatch dequeues, so the zset no longer holds the caller.
    _use_zset(monkeypatch, FakeRedis([]))
    import app.services.call_offers as call_offers
    monkeypatch.setattr(call_offers, 'offer_answered', lambda c: True)

    doc = _cycle(cycle=3)

    assert 'joining you now' in _spoken(doc)
    assert _joins_conference(doc)
    join = next(v for v in _verbs(doc) if isinstance(v, dict) and 'join_conference' in v)
    assert join['join_conference']['name'] == f'interaction-{CALL_SID}'
    assert db.session.query(Callback).count() == 0


def test_redelivered_release_speaks_the_promise_again(
    hold_app, wiring, monkeypatch,
):
    """A crash between claim and response must not strand the caller: the
    durable state (end_reason + pending Callback) decides the wording."""
    workspace, call = _seed(max_wait=120)
    call.end_reason = queue_dispatch.END_REASON_CALLBACK_SCHEDULED
    db.session.add(Callback(
        workspace_id=workspace.id,
        call_id=call.id,
        queue_id=QUEUE_SLUG,
        phone_number='+15555550123',
        requested_at=datetime.utcnow(),
        expires_at=datetime.utcnow() + timedelta(hours=24),
    ))
    db.session.commit()
    _use_zset(monkeypatch, FakeRedis([]))

    doc = _cycle(cycle=6)

    assert 'callback list' in _spoken(doc)
    assert _hangs_up(doc)
    assert wiring['spawned'], 'teardown must be (re)scheduled on redelivery'


def test_ended_call_gets_a_plain_hangup(hold_app, wiring, monkeypatch):
    workspace, call = _seed(max_wait=120)
    call.status = 'ended'
    call.ended_at = datetime.utcnow()
    db.session.commit()
    _use_zset(monkeypatch, FakeRedis([]))

    doc = _cycle(cycle=2)

    assert _hangs_up(doc)
    assert _spoken(doc) == ''
    assert db.session.query(Callback).count() == 0


def test_unknown_call_gets_a_plain_hangup(hold_app, wiring):
    doc = queue_dispatch.hold_cycle_swml('no-such-call', QUEUE_SLUG, 2, BASE_URL)
    assert _hangs_up(doc)


def test_vanished_queue_entry_releases_without_a_promise(
    hold_app, wiring, monkeypatch,
):
    """Not queued, not assigned, not ended: routing lost the caller. Release
    honestly instead of cycling music forever."""
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([]))

    doc = _cycle(cycle=4)

    spoken = _spoken(doc)
    assert 'try your call again' in spoken
    assert 'callback' not in spoken.lower()
    assert _hangs_up(doc)
    assert wiring['spawned']


# ---------------------------------------------------------------------------
# Teardown keeps the classification
# ---------------------------------------------------------------------------

def test_reap_call_keeps_a_preset_end_reason(hold_app, wiring):
    """The teardown must not relabel a hold-timeout release as an abandon."""
    _workspace, call = _seed()
    call.end_reason = queue_dispatch.END_REASON_CALLBACK_SCHEDULED
    db.session.commit()

    call_watchdog.reap_call(call)

    db.session.refresh(call)
    assert call.status == 'ended'
    assert call.end_reason == queue_dispatch.END_REASON_CALLBACK_SCHEDULED


# ---------------------------------------------------------------------------
# The cap's clock: time spent waiting for a person (interaction_timeline
# queue_wait), not the call's age. Counting the age would release a caller
# re-queued after their agent's line dropped on their first hold fetch, the
# AI conversation and the agent call counted as waiting.
# ---------------------------------------------------------------------------

def _stay(call, number, entered_ago, left_ago=None, answered=False):
    from app.models.queue_attempt import QueueAttempt
    now = datetime.utcnow()
    entered = now - timedelta(seconds=entered_ago)
    left = now - timedelta(seconds=left_ago) if left_ago is not None else None
    db.session.add(QueueAttempt(
        workspace_id=call.workspace_id, call_id=call.id, queue_slug=QUEUE_SLUG,
        attempt_number=number, entered_at=entered, service_started_at=entered,
        accepted_at=left if answered else None, exited_at=left,
        exit_reason='answered' if answered else ('returned' if left else None),
    ))
    db.session.commit()


def test_the_cap_counts_waiting_not_the_ai_conversation(hold_app, wiring, monkeypatch):
    workspace, call = _seed(max_wait=120)
    # Ten minutes since the call arrived (the AI conversation), 30 s queued.
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=600)]))
    _stay(call, 1, entered_ago=30)

    doc = _cycle(cycle=2)

    assert not _hangs_up(doc)
    assert 'Please continue holding' in _spoken(doc)
    assert db.session.query(Callback).count() == 0


def test_a_requeued_caller_keeps_the_wait_they_had_left(hold_app, wiring, monkeypatch):
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=400)]))
    _stay(call, 1, entered_ago=300, left_ago=283, answered=True)    # 17 s, then talked
    _stay(call, 2, entered_ago=7)                                     # back after a drop

    doc = _cycle(cycle=1)

    assert not _hangs_up(doc)
    assert db.session.query(Callback).count() == 0
    from app.services.interaction_timeline import queue_waited_seconds
    assert 23 <= queue_waited_seconds(call) <= 26


def test_every_stay_counts_toward_the_cap(hold_app, wiring, monkeypatch):
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=400)]))
    _stay(call, 1, entered_ago=300, left_ago=200)                     # 100 s, returned
    _stay(call, 2, entered_ago=30)                                    # 30 s more

    doc = _cycle(cycle=4)

    assert _hangs_up(doc)
    assert db.session.query(Callback).count() == 1


def test_queued_calls_carry_the_wait_clock(hold_app):
    workspace, call = _seed(max_wait=120)
    _stay(call, 1, entered_ago=300, left_ago=283, answered=True)
    _stay(call, 2, entered_ago=7)
    data = call.to_dict()
    assert data['queue_wait_earlier_seconds'] == 17
    assert data['queue_wait_since'] is not None
    call.status = 'active'
    assert 'queue_wait_since' not in call.to_dict()


# The live waits (the wallboard's longest and average, the header's longest
# wait, a queued caller's "Waiting") read the same clock. They counted from
# the call's arrival, so a caller who spent ten minutes with the AI showed a
# ten-minute wait the moment they reached the queue, while the service level
# beside them counted from queue entry.

def _arrived_ago(call, seconds):
    call.created_at = datetime.utcnow() - timedelta(seconds=seconds)
    db.session.commit()


def test_a_queued_callers_wait_is_time_in_the_queue(hold_app):
    workspace, call = _seed(max_wait=120)
    _arrived_ago(call, 600)
    _stay(call, 1, entered_ago=300, left_ago=283, answered=True)
    _stay(call, 2, entered_ago=7)

    assert 23 <= call.wait_time_seconds <= 26
    assert 23 <= call.to_dict()['wait_time_seconds'] <= 26
    call.status = 'active'
    assert call.wait_time_seconds == 0
    assert call.to_dict()['wait_time_seconds'] == 0


def test_a_queued_call_with_no_stays_falls_back_to_its_age(hold_app):
    workspace, call = _seed(max_wait=120)
    _arrived_ago(call, 600)
    assert 599 <= call.wait_time_seconds <= 602


def _enqueue(call):
    from app.services.queue_service import QueueService
    from test_queue_delegation import FakeRedis as ZsetRedis
    service = QueueService(ZsetRedis(), workspace_id=call.workspace_id)
    service.enqueue_call(call.signalwire_call_sid, QUEUE_SLUG)
    return service


def test_the_queue_entry_starts_at_queue_entry_not_arrival(hold_app):
    workspace, call = _seed(max_wait=120)
    _arrived_ago(call, 600)
    _stay(call, 1, entered_ago=5)

    status = _enqueue(call).get_queue_status(QUEUE_SLUG)

    assert 4 <= status['longest_wait_seconds'] <= 7
    assert 4 <= status['average_wait_seconds'] <= 7


def test_a_returned_callers_queue_entry_keeps_the_wait_they_had(hold_app):
    workspace, call = _seed(max_wait=120)
    _arrived_ago(call, 600)
    _stay(call, 1, entered_ago=300, left_ago=283, answered=True)   # 17 s, then talked
    _stay(call, 2, entered_ago=0)                                   # back now

    service = _enqueue(call)
    assert 16 <= service.get_queue_status(QUEUE_SLUG)['longest_wait_seconds'] <= 19
    # A re-enqueue of the same stay (a hold-loop retry) doesn't restart it.
    service.enqueue_call(call.signalwire_call_sid, QUEUE_SLUG)
    status = service.get_queue_status(QUEUE_SLUG)
    assert status['depth'] == 1
    assert 16 <= status['longest_wait_seconds'] <= 19


def test_a_caller_entering_their_first_queue_starts_at_zero(hold_app):
    workspace, call = _seed(max_wait=120)
    _arrived_ago(call, 600)
    status = _enqueue(call).get_queue_status(QUEUE_SLUG)
    assert status['longest_wait_seconds'] <= 2


def test_a_caller_requeued_with_no_open_stay_still_runs_the_clock(hold_app, wiring, monkeypatch):
    """A transfer its target didn't answer re-queues a call whose only stay
    was answered. The cycle opens a stay so the cap and ceiling still apply."""
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=400)]))
    _stay(call, 1, entered_ago=300, left_ago=283, answered=True)

    doc = _cycle(cycle=2)

    assert not _hangs_up(doc)
    from app.services.interaction_timeline import queue_wait
    earlier, open_since = queue_wait(call)
    assert earlier == 17 and open_since is not None


def test_an_unreadable_timeline_falls_back_to_the_entry_clock(hold_app, wiring, monkeypatch):
    workspace, call = _seed(max_wait=120)
    _use_zset(monkeypatch, FakeRedis([_entry(waited_seconds=30)]))
    from app.models.queue_attempt import QueueAttempt

    class Broken:
        def filter_by(self, **_k):
            raise RuntimeError('relation "queue_attempts" does not exist')
    monkeypatch.setattr(QueueAttempt, 'query', Broken())

    doc = _cycle(cycle=2)

    assert not _hangs_up(doc)
    assert 'Please continue holding' in _spoken(doc)

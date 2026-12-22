"""The after-conference decision and the return-to-queue caller experience.

The agent's conference member joins with ``end_on_exit``, so the agent
leaving ends the interaction conference and the caller's own SWML resumes.
The verb after ``join_conference`` is a decision fetch, like a hold-cycle
iteration: ``transfer`` to /api/queues/after-conference, answered by
``queue_dispatch.after_conference_swml``. A bare ``hangup`` there would
disconnect a returned caller the moment the agent's browser hung up.

These tests pin that state machine: a returned caller hears the handoff
announcement and re-enters the SWML hold cycle (in the queue the return may
have retargeted); a re-taken or transferred caller waits in the hold cycle
until the new agent answers, never alone in a conference; an agent's dropped
line puts the caller back at the front of the queue, while End (on purpose)
hangs up; and the survival verify closes the row only when the leg provably
never re-entered the cycle. They also pin the join document itself: it ends
in the after-conference transfer, never an inline hangup.

The synthetic harness does not cover these flows: it drives a caller bot
only, and return-to-queue needs a human agent's WebRTC leg to accept and
then leave a conference. The SWML builders are the testable surface, as in
test_queue_hold_timeout.py.
"""

from datetime import datetime, timedelta
import json

import pytest
from flask import Flask

from app import db
from app.models import Call, Callback, Queue, User, Workspace
from app.services import queue_dispatch
from app.services import redis_service, signalwire_api


CALL_SID = 'call-after-conference-test'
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
    """Queue-zset reply + the heartbeat surface (set for writes, get for the
    survival verify's read)."""

    def __init__(self, members=None, heartbeat_value=None):
        self.members = list(members or [])
        self.heartbeat_value = heartbeat_value
        self.heartbeats = []

    def zrange(self, _key, _start, _stop):
        return list(self.members)

    def set(self, key, value, ex=None):
        self.heartbeats.append((key, ex))

    def get(self, _key):
        return self.heartbeat_value


class FakeSignalWire:
    def __init__(self):
        self.ended = []

    def end_call(self, call_sid):
        self.ended.append(call_sid)
        return {'ok': True}


def _seed(*, status='waiting', assigned=False, queue_id=QUEUE_SLUG):
    """Workspace + queue + a call in the given state. Returns (ws, call)."""
    workspace = Workspace(name='After-conference test')
    db.session.add(workspace)
    db.session.flush()

    agent = User(
        workspace_id=workspace.id,
        email='agent@example.test',
        password_hash='not-used',
        name='Agent One',
    )
    db.session.add(agent)
    db.session.flush()

    db.session.add(Queue(
        workspace_id=workspace.id,
        slug=QUEUE_SLUG,
        display_name='Support',
        routing_strategy='round_robin',
        max_wait_before_ai_fallback=120,
    ))
    call = Call(
        workspace_id=workspace.id,
        user_id=agent.id,
        signalwire_call_sid=CALL_SID,
        from_number='+15555550123',
        destination='+15555559999',
        destination_type='phone',
        direction='inbound',
        handler_type='human',
        status=status,
        assigned_agent_id=agent.id if assigned else None,
        queue_id=queue_id,
        conference_name=f'interaction-{CALL_SID}',
        ai_context=json.dumps({'reason': 'billing dispute'}),
    )
    db.session.add(call)
    db.session.commit()
    return workspace, call


@pytest.fixture()
def wiring(monkeypatch):
    """Neutralise everything outside the unit, as the hold-cycle tests do:
    SignalWire REST, Redis, the queue-service dequeue, Socket.IO."""
    api = FakeSignalWire()
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: api)

    spawned = []
    from app import socketio
    monkeypatch.setattr(socketio, 'sleep', lambda seconds: None)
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

    return {'api': api, 'dequeued': dequeued, 'spawned': spawned}


def _use_redis(monkeypatch, fake_redis):
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: fake_redis)
    return fake_redis


def _decide():
    return queue_dispatch.after_conference_swml(CALL_SID, BASE_URL)


# --- SWML document probes (same helpers as the hold-cycle tests) -----------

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


def _transfer_dest(doc):
    for verb in _verbs(doc):
        if isinstance(verb, dict) and 'transfer' in verb:
            return verb['transfer']['dest']
    return None


def _joins_conference(doc):
    return any(isinstance(v, dict) and 'join_conference' in v for v in _verbs(doc))


def _hangs_up(doc):
    return 'hangup' in _verbs(doc)


# ---------------------------------------------------------------------------
# The decision: who survives the conference ending
# ---------------------------------------------------------------------------

def test_returned_caller_hears_handoff_and_enters_hold_cycle(
    hold_app, wiring, monkeypatch,
):
    """The whole point of the endpoint: a returned-to-queue caller is
    announced to and dropped into the hold cycle instead of disconnected."""
    _ws, call = _seed(status='waiting', assigned=False)
    redis = _use_redis(monkeypatch, FakeRedis())

    doc = _decide()

    spoken = _spoken(doc)
    assert 'someone better suited' in spoken
    assert 'hold' in spoken.lower()
    dest = _transfer_dest(doc)
    assert dest and f'/api/queues/{QUEUE_SLUG}/hold' in dest and 'n=1' in dest
    assert not _hangs_up(doc)
    assert not _joins_conference(doc)
    # The fetch is the leg's proof of survival: heartbeat immediately so
    # the survival verify and the watchdog both know.
    assert f'call_heartbeat:{CALL_SID}' in [key for key, _ in redis.heartbeats]
    db.session.refresh(call)
    assert call.status == 'waiting'


def test_returned_caller_holds_in_the_retargeted_queue(
    hold_app, wiring, monkeypatch,
):
    """Return-to-queue may retarget (target_queue_slug); the hold cycle must
    run in the call's current queue, not the one it joined the conference from."""
    _ws, _call = _seed(status='waiting', assigned=False, queue_id='billing')
    _use_redis(monkeypatch, FakeRedis())

    doc = _decide()

    dest = _transfer_dest(doc)
    assert dest and '/api/queues/billing/hold' in dest


def test_returned_caller_without_a_queue_hangs_up(hold_app, wiring, monkeypatch):
    _ws, _call = _seed(status='waiting', assigned=False, queue_id=None)
    _use_redis(monkeypatch, FakeRedis())

    doc = _decide()

    assert _hangs_up(doc)
    assert _spoken(doc) == ''


def test_retaken_caller_holds_until_the_agent_answers(
    hold_app, wiring, monkeypatch,
):
    """Another agent can take the call between the return commit and the
    caller's fall-out fetch, or a transfer offers it to a colleague.
    status='assigned' means an agent is being offered it: the caller holds
    (the hold cycle keeps proving they're there) until that agent answers."""
    _ws, _call = _seed(status='assigned', assigned=True)
    _use_redis(monkeypatch, FakeRedis())

    doc = _decide()

    assert not _joins_conference(doc)
    dest = _transfer_dest(doc)
    assert dest and f'/api/queues/{QUEUE_SLUG}/hold' in dest
    assert not _hangs_up(doc)


def test_retaken_caller_joins_once_the_agent_has_answered(
    hold_app, wiring, monkeypatch,
):
    """Answered already (their Answer's move didn't land first): straight in."""
    _ws, _call = _seed(status='assigned', assigned=True)
    _use_redis(monkeypatch, FakeRedis(heartbeat_value=b'offer-1'))   # an answered offer

    doc = _decide()

    assert _joins_conference(doc)
    assert 'joining you now' in _spoken(doc)
    join = next(v for v in _verbs(doc) if isinstance(v, dict) and 'join_conference' in v)
    assert join['join_conference']['name'] == f'interaction-{CALL_SID}'
    assert '/api/conferences/' in join['join_conference']['status_callback']


def test_an_agent_ending_the_call_hangs_up_the_caller(hold_app, wiring, monkeypatch):
    """End hangs up the caller first (api/calls end_call) and records it;
    should the caller still fetch this, they're done."""
    _ws, _call = _seed(status='active', assigned=True)
    _use_redis(monkeypatch, FakeRedis(heartbeat_value=b'1'))   # call_end_intent set

    doc = _decide()

    assert _hangs_up(doc)
    assert _spoken(doc) == ''
    assert not _joins_conference(doc)


def test_an_agents_dropped_line_puts_the_caller_back_at_the_front(hold_app, wiring, monkeypatch):
    """The conference ended under a live call with no End: the agent's leg
    dropped (crash, reload, network). The caller hears an apology and goes
    back to the front of the queue instead of being hung up on."""
    _ws, call = _seed(status='active', assigned=True)
    from app.models import CallLeg
    leg = CallLeg(call_id=call.id, leg_type='human_agent', leg_number=2, user_id=call.assigned_agent_id,
                  status='active', signalwire_sid='dropped-agent-leg', conference_name=call.conference_name)
    db.session.add(leg)
    db.session.commit()
    _use_redis(monkeypatch, FakeRedis())
    enqueued = []
    from app.services.queue_service import QueueService
    monkeypatch.setattr(QueueService, 'enqueue_call', lambda self, **kw: enqueued.append(kw))
    monkeypatch.setattr(QueueService, 'get_agent_status', lambda self, a: {'status': 'busy'})
    statuses = []
    monkeypatch.setattr(QueueService, 'set_agent_status', lambda self, a, st, **k: statuses.append((a, st)))

    doc = _decide()

    assert 'disconnected' in _spoken(doc)
    dest = _transfer_dest(doc)
    assert dest and f'/api/queues/{QUEUE_SLUG}/hold' in dest
    assert not _hangs_up(doc)
    assert enqueued and enqueued[0]['priority'] == 1      # the front of the line
    db.session.refresh(call)
    assert call.status == 'waiting' and call.assigned_agent_id is None
    # Their leg is over too: left 'active', Whisper coached the dead line and
    # the call still showed them on it.
    db.session.refresh(leg)
    assert leg.status != 'active' and leg.transition_reason == 'agent_disconnected'
    assert statuses and statuses[0][1] == 'offline'


@pytest.mark.parametrize('stop_fails', [False, True])
def test_a_dropped_agents_hold_goes_with_them(hold_app, wiring, monkeypatch, stop_fails):
    """The agent's line drops while the caller is on hold. The hold record goes
    with them, or the next agent's Hold would find it and play nothing. A hold
    that can't be stopped doesn't keep the caller from the queue."""
    _ws, call = _seed(status='active', assigned=True)
    _use_redis(monkeypatch, FakeRedis())
    from app.services import call_hold
    from app.services.queue_service import QueueService
    ended = []

    def end_hold(c):
        ended.append(c.id)
        if stop_fails:
            raise RuntimeError('SignalWire said no')
    monkeypatch.setattr(call_hold, 'end_hold_for_handoff', end_hold)
    enqueued = []
    monkeypatch.setattr(QueueService, 'enqueue_call', lambda self, **kw: enqueued.append(kw))
    monkeypatch.setattr(QueueService, 'get_agent_status', lambda self, a: {'status': 'busy'})
    monkeypatch.setattr(QueueService, 'set_agent_status', lambda self, a, st, **k: None)

    doc = _decide()

    assert ended == [call.id]
    assert enqueued and not _hangs_up(doc)


def test_terminal_call_hangs_up(hold_app, wiring, monkeypatch):
    _ws, call = _seed(status='completed')
    call.ended_at = datetime.utcnow()
    db.session.commit()
    _use_redis(monkeypatch, FakeRedis())

    doc = _decide()

    assert _hangs_up(doc)
    assert _spoken(doc) == ''


def test_claimed_release_hangs_up(hold_app, wiring, monkeypatch):
    """A stamped end_reason means someone (hold release, teardown) already
    owns this call's ending, so no queue promise is spoken over it."""
    _ws, call = _seed(status='waiting', assigned=False)
    call.end_reason = queue_dispatch.END_REASON_CALLBACK_SCHEDULED
    db.session.commit()
    _use_redis(monkeypatch, FakeRedis())

    doc = _decide()

    assert _hangs_up(doc)
    assert _spoken(doc) == ''


def test_unknown_call_hangs_up(hold_app, wiring):
    doc = queue_dispatch.after_conference_swml('no-such-call', BASE_URL)
    assert _hangs_up(doc)


# ---------------------------------------------------------------------------
# The join documents deliver the caller to the decision point
# ---------------------------------------------------------------------------

def test_hold_cycle_join_document_ends_with_the_after_conference_decision(
    hold_app, wiring, monkeypatch,
):
    """The hold cycle's join document (for an answered offer) must park the
    post-conference boundary on /after-conference. An inline hangup there
    would disconnect a returned caller."""
    _ws, call = _seed(status='assigned', assigned=True)
    _use_redis(monkeypatch, FakeRedis(heartbeat_value=b'offer-1'))   # an answered offer

    doc = queue_dispatch.hold_cycle_swml(CALL_SID, QUEUE_SLUG, 3, BASE_URL)

    assert _joins_conference(doc)
    dest = _transfer_dest(doc)
    assert dest and '/api/queues/after-conference' in dest
    assert f'call_sid={CALL_SID}' in dest
    assert not _hangs_up(doc)
    # Order matters: the transfer must follow the join, so it runs when the
    # conference ends, not before the caller ever gets in.
    verbs = _verbs(doc)
    join_idx = next(i for i, v in enumerate(verbs)
                    if isinstance(v, dict) and 'join_conference' in v)
    transfer_idx = next(i for i, v in enumerate(verbs)
                        if isinstance(v, dict) and 'transfer' in v)
    assert transfer_idx == join_idx + 1


def test_entry_swml_dispatched_branch_holds_the_caller_until_the_answer(
    hold_app, wiring, monkeypatch,
):
    """The entry SWML's immediate-dispatch branch: the agent is offered the
    call, and the caller holds until they answer (never alone in the
    conference if the offer is declined or goes unanswered)."""
    _ws, call = _seed(status='waiting', assigned=False)
    agent = db.session.query(User).one()
    agent.signalwire_address = '/private/agent-one'
    db.session.commit()

    from app.services.queue_service import QueueService
    monkeypatch.setattr(
        QueueService, 'enqueue_call',
        lambda self, **kw: {'position': 1},
    )
    monkeypatch.setattr(
        QueueService, 'get_available_agents',
        lambda self, slug=None: [str(agent.id)],
    )
    monkeypatch.setattr(
        QueueService, 'select_agent',
        lambda self, **kw: str(agent.id),
    )
    monkeypatch.setattr(
        QueueService, 'set_agent_status',
        lambda self, *a, **kw: None,
    )
    _use_redis(monkeypatch, FakeRedis())

    doc = queue_dispatch.enqueue_and_build_swml(
        call=call,
        queue_slug=QUEUE_SLUG,
        context={},
        base_url=BASE_URL,
        start_live_transcribe=False,
    )

    # Offered, not answered: the caller holds (the Answer moves them in).
    assert not _joins_conference(doc)
    dest = _transfer_dest(doc)
    assert dest and f'/api/queues/{QUEUE_SLUG}/hold' in dest and 'n=1' in dest
    assert not _hangs_up(doc)
    db.session.refresh(call)
    assert call.assigned_agent_id == agent.id  # the dispatched branch ran


def test_an_offered_caller_holds_while_the_offer_rings(hold_app, wiring, monkeypatch):
    _ws, call = _seed(status='assigned', assigned=True)
    _use_redis(monkeypatch, FakeRedis())

    doc = queue_dispatch.hold_cycle_swml(CALL_SID, QUEUE_SLUG, 3, BASE_URL)

    assert not _joins_conference(doc)
    assert not _hangs_up(doc)
    dest = _transfer_dest(doc)
    assert dest and f'/api/queues/{QUEUE_SLUG}/hold' in dest and 'n=4' in dest
    assert _spoken(doc) == ''            # no "you are number N": they're being connected


# ---------------------------------------------------------------------------
# Survival verify: reap only a leg that never re-entered the cycle
# ---------------------------------------------------------------------------

def test_return_verify_reaps_a_leg_that_never_checked_in(
    hold_app, wiring, monkeypatch,
):
    """No heartbeat after the delay = the leg died with the conference and
    no call-state webhook will ever close the row. Dequeue + reap, with the
    REST end as a backstop."""
    ws, call = _seed(status='waiting', assigned=False)
    _use_redis(monkeypatch, FakeRedis(heartbeat_value=None))

    queue_dispatch._return_verify(hold_app, CALL_SID, ws.id)

    assert CALL_SID in wiring['dequeued']
    assert CALL_SID in wiring['api'].ended
    db.session.refresh(call)
    assert call.status == 'ended'
    assert call.ended_at is not None
    assert call.end_reason is not None


def test_return_verify_leaves_a_cycling_leg_alone(
    hold_app, wiring, monkeypatch,
):
    """A heartbeat means the /after-conference fetch (or a hold cycle)
    happened: the caller is alive and holding. Hands off."""
    ws, call = _seed(status='waiting', assigned=False)
    _use_redis(monkeypatch, FakeRedis(heartbeat_value=b'1'))

    queue_dispatch._return_verify(hold_app, CALL_SID, ws.id)

    assert wiring['dequeued'] == []
    assert wiring['api'].ended == []
    db.session.refresh(call)
    assert call.status == 'waiting'
    assert call.ended_at is None


def test_return_verify_leaves_a_progressed_call_alone(
    hold_app, wiring, monkeypatch,
):
    """Re-assigned before the verify fired: the dispatch owns the call now."""
    ws, call = _seed(status='assigned', assigned=True)
    _use_redis(monkeypatch, FakeRedis(heartbeat_value=None))

    queue_dispatch._return_verify(hold_app, CALL_SID, ws.id)

    assert wiring['dequeued'] == []
    db.session.refresh(call)
    assert call.status == 'assigned'

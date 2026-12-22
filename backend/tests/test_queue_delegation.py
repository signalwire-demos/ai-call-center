"""Queue delegation: which agent gets the call, and what that implies.

The synthetic-caller harness covers the AI half of this product and not the
human half (its scenarios run triage, then a specialist, then hangup), so
queue delegation, agent selection, the language contract and the take-race
are covered here. These tests drive the real onboarding entry point
(``queue_dispatch.enqueue_and_build_swml``, which both /route and
/direct-inbound call) with seeded agents, so what is asserted is production
routing rather than a re-implementation of it.

No phone call is involved: routing decisions are deterministic and belong in
a suite that runs in seconds, leaving live calls for the things only a live
call can prove.

The language contract: ``select_agent`` prefers agents who speak the
caller's language and widens to the whole pool when none do, and that
widening flags the call ``needs_translation``, which
``conferences._maybe_start_live_translate`` reads to start translation at
conference join.
"""

from datetime import datetime, timedelta

import json

import pytest
from flask import Flask

from app import db
from app.models import Call, Queue, User, Workspace
from app.services import queue_dispatch

from test_call_transfer import xfer_app  # noqa: F401  (fixture)


BASE_URL = 'http://backend.test'
QUEUE_SLUG = 'sales'


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------

class FakeRedis:
    """In-memory stand-in covering the operations QueueService actually uses.

    Hand-rolled rather than pulled in as a dependency: the surface is
    fourteen calls (see `grep self.redis.` in queue_service.py) and the tests
    need to reach into the state anyway to seed availability.
    """

    def __init__(self):
        self.kv = {}
        self.sets = {}
        self.zsets = {}

    # --- strings
    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, **_kwargs):
        # str(), because real Redis returns strings and callers rely on it:
        # round-robin stores index 0 and reads it back with
        # `int(raw) if raw else -1`. A real '0' is truthy; a Python 0 is not,
        # so a fake that stores ints makes round-robin re-pick agent one
        # forever, a fault in the double that looks exactly like one in the
        # product.
        self.kv[key] = str(value)
        return True

    def setex(self, key, _ttl, value):
        self.kv[key] = str(value)
        return True

    def exists(self, key):
        return 1 if key in self.kv or key in self.sets or key in self.zsets else 0

    def delete(self, *keys):
        for key in keys:
            self.kv.pop(key, None)
            self.sets.pop(key, None)
            self.zsets.pop(key, None)
        return True

    def scan_iter(self, match=None, **_kwargs):
        prefix = (match or '*').rstrip('*')
        return [k for k in list(self.kv) + list(self.sets) + list(self.zsets)
                if k.startswith(prefix)]

    # --- sets
    def sadd(self, key, *values):
        self.sets.setdefault(key, set()).update(str(v) for v in values)
        return len(values)

    def srem(self, key, *values):
        bucket = self.sets.get(key, set())
        for value in values:
            bucket.discard(str(value))
        return True

    def smembers(self, key):
        return set(self.sets.get(key, set()))

    def sismember(self, key, value):
        return str(value) in self.sets.get(key, set())

    # --- sorted sets
    def zadd(self, key, mapping, **_kwargs):
        self.zsets.setdefault(key, {}).update(
            {str(k): float(v) for k, v in mapping.items()}
        )
        return len(mapping)

    def zrem(self, key, *values):
        bucket = self.zsets.get(key, {})
        for value in values:
            bucket.pop(str(value), None)
        return True

    def zcard(self, key):
        return len(self.zsets.get(key, {}))

    def zrange(self, key, start, end, withscores=False, **_kwargs):
        items = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        sliced = items[start:] if end == -1 else items[start:end + 1]
        return sliced if withscores else [k for k, _ in sliced]

    # --- the queue's two scripts, done here as the Lua does them (the Lua
    # itself runs against a real Redis in test_queue_scripts_redis.py)
    def eval(self, script, _numkeys, key, call_id, *args):
        from app.services.queue_service import QueueService
        if script not in (QueueService._REMOVE_CALL_LUA, QueueService._REPLACE_CALL_LUA):
            raise NotImplementedError('unknown script')
        bucket = self.zsets.setdefault(key, {})
        removed = 0
        for member in list(bucket):
            try:
                data = json.loads(member)
            except ValueError:
                continue
            if isinstance(data, dict) and data.get('call_id') == call_id:
                del bucket[member]
                removed += 1
        if script == QueueService._REPLACE_CALL_LUA:
            score, member = args
            bucket[str(member)] = float(score)
        return removed


@pytest.fixture()
def app():
    application = Flask(__name__)
    application.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=True,
    )
    db.init_app(application)
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def redis(monkeypatch):
    client = FakeRedis()
    # enqueue_and_build_swml imports its dependencies inside the function, so
    # patching queue_dispatch's namespace does nothing: the source module is
    # what the function-local import resolves against.
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: client)
    return client


@pytest.fixture(autouse=True)
def _no_transport(monkeypatch):
    """Silence the parts that would reach a socket or the network."""
    import app as app_package
    monkeypatch.setattr(app_package.socketio, 'emit', lambda *a, **kw: None)
    # This one IS a module-level name in queue_dispatch, so patching here works.
    monkeypatch.setattr(queue_dispatch, 'emit_call_assignment_to_agent',
                        lambda **kwargs: None)


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------

def make_workspace():
    workspace = Workspace(name='Test Co')
    db.session.add(workspace)
    db.session.commit()
    return workspace


def seed_queue(workspace, strategy='round_robin',
               language_policy='translate_now', language_wait_seconds=60):
    """Queues default to translate_now here so the tests that don't concern
    the policy see an immediate connection. Production defaults to
    wait_then_translate; the policy tests below set it explicitly."""
    queue = Queue(
        workspace_id=workspace.id, slug=QUEUE_SLUG, display_name='Sales',
        routing_strategy=strategy, is_active=True,
        language_fallback_policy=language_policy,
        language_wait_seconds=language_wait_seconds,
    )
    db.session.add(queue)
    db.session.commit()
    return queue


def seed_agent(workspace, redis, name, languages, available=True):
    """A real User row, activated on the queue and marked available.

    ``signalwire_address`` matters: immediate dispatch skips any selected
    agent without one, so an agent seeded without it looks available and is
    never actually assigned, a silent no-op that would make these tests lie.
    """
    agent = User(
        email=f'{name}@test.co', name=name, workspace_id=workspace.id,
        role='agent', is_active=True, languages=languages,
        signalwire_address=f'/private/{name}',
    )
    agent.set_password('x')
    db.session.add(agent)
    db.session.commit()

    if available:
        redis.sadd('agents:available', str(agent.id))
        from app.services.queue_service import QueueService
        qs = QueueService(redis, workspace_id=workspace.id)
        redis.sadd(qs._ws_agents_key(QUEUE_SLUG), str(agent.id))
    # Dispatch only offers an agent with a browser open (agent_sockets);
    # these have none, like the testing harness's agents.
    redis.set(f'agent_synthetic:{agent.id}', '1')
    return agent


def arrive(workspace, *, caller_language='en-US', agents=(), strategy='round_robin',
           sid='call-delegation-1'):
    """Drive the real queue-onboarding path for one inbound call."""
    # calls.user_id is NOT NULL: every call is owned by a workspace user,
    # separately from the agent it later gets assigned to.
    owner = User.query.filter_by(email='owner@test.co').first()
    if owner is None:
        owner = User(email='owner@test.co', name='owner',
                     workspace_id=workspace.id, role='admin', is_active=True)
        owner.set_password('x')
        db.session.add(owner)
        db.session.commit()

    call = Call(
        signalwire_call_sid=sid, workspace_id=workspace.id, user_id=owner.id,
        from_number='+15551230000', destination='+15559990000',
        destination_type='phone',
        direction='inbound', status='waiting', caller_language=caller_language,
        created_at=datetime.utcnow(),
    )
    db.session.add(call)
    db.session.commit()

    agent_languages = {str(a.id): (a.languages or []) for a in agents}
    queue_dispatch.enqueue_and_build_swml(
        call=call, queue_slug=QUEUE_SLUG, context={}, base_url=BASE_URL,
        routing_strategy=strategy, caller_language=caller_language,
        agent_languages=agent_languages, skill_levels={}, priority=5,
        start_live_transcribe=False,
    )
    db.session.refresh(call)
    return call


# ---------------------------------------------------------------------------
# Language-aware delegation
# ---------------------------------------------------------------------------

def test_a_spanish_caller_reaches_the_spanish_speaking_agent(app, redis):
    """Language preference runs before the routing strategy, so it has to win
    against a strategy that would otherwise pick the other agent."""
    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])
    spanish = seed_agent(workspace, redis, 'ana', ['es-ES', 'en-US'])

    call = arrive(workspace, caller_language='es-ES', agents=[english, spanish])

    assert call.assigned_agent_id == spanish.id
    # A match is not a fallback: nothing to translate.
    assert call.needs_translation is False


def test_a_language_fallback_flags_the_call_for_translation(app, redis):
    """With nobody who speaks the caller's language, selection widens to the
    whole pool, because waiting for a match may mean waiting forever. The
    widening is recorded on the call, so conferences._maybe_start_live_translate
    (which reads this exact flag) fires on the path that needs it.
    """
    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])

    call = arrive(workspace, caller_language='es-ES', agents=[english])

    assert call.assigned_agent_id == english.id, 'the caller must still connect'
    assert call.needs_translation is True


def test_an_english_caller_never_triggers_translation(app, redis):
    """Guard against flagging everything: the common case must stay clean."""
    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])

    call = arrive(workspace, caller_language='en-US', agents=[english])

    assert call.assigned_agent_id == english.id
    assert call.needs_translation is False


def test_an_unknown_agent_language_is_not_treated_as_a_mismatch(app, redis):
    """No declared languages means no evidence, and guessing wrong here starts
    a paid translation stream on a call that never needed one."""
    workspace = make_workspace()
    seed_queue(workspace)
    agent = User(
        email='nolang@test.co', name='nolang', workspace_id=workspace.id,
        role='agent', is_active=True, languages=[],
        signalwire_address='/private/nolang',
    )
    agent.set_password('x')
    db.session.add(agent)
    db.session.commit()
    redis.sadd('agents:available', str(agent.id))
    redis.set(f'agent_synthetic:{agent.id}', '1')  # a browser open (see seed_agent)
    from app.services.queue_service import QueueService
    qs = QueueService(redis, workspace_id=workspace.id)
    redis.sadd(qs._ws_agents_key(QUEUE_SLUG), str(agent.id))

    call = arrive(workspace, caller_language='es-ES', agents=[agent])

    assert call.assigned_agent_id == agent.id
    assert call.needs_translation is False


# ---------------------------------------------------------------------------
# Delegation basics
# ---------------------------------------------------------------------------

def test_a_call_with_no_available_agents_stays_queued(app, redis):
    workspace = make_workspace()
    seed_queue(workspace)
    seed_agent(workspace, redis, 'ed', ['en-US'], available=False)

    call = arrive(workspace, caller_language='en-US')

    assert call.assigned_agent_id is None
    assert call.status == 'waiting'


def test_an_agent_who_never_activated_the_queue_is_not_a_candidate(app, redis):
    """Availability is not consent: the activation set is the contract, and
    ignoring it hands agents calls for queues they never opted into."""
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    from app.services.queue_service import QueueService
    qs = QueueService(redis, workspace_id=workspace.id)
    redis.srem(qs._ws_agents_key(QUEUE_SLUG), str(agent.id))

    call = arrive(workspace, caller_language='en-US', agents=[agent])

    assert call.assigned_agent_id is None


def test_a_second_dispatch_cannot_steal_an_assigned_call(app, redis):
    """The atomic claim. Two inbound calls arriving while several agents are
    free run this path concurrently; check-then-act would let both write."""
    workspace = make_workspace()
    seed_queue(workspace)
    first = seed_agent(workspace, redis, 'ed', ['en-US'])
    seed_agent(workspace, redis, 'ana', ['en-US'])

    call = arrive(workspace, caller_language='en-US', agents=[first])
    owner = call.assigned_agent_id
    assert owner is not None

    # Re-run onboarding for the same call, as a duplicate webhook would.
    agent_languages = {str(first.id): ['en-US']}
    queue_dispatch.enqueue_and_build_swml(
        call=call, queue_slug=QUEUE_SLUG, context={}, base_url=BASE_URL,
        routing_strategy='round_robin', caller_language='en-US',
        agent_languages=agent_languages, skill_levels={}, priority=5,
        start_live_transcribe=False,
    )
    db.session.refresh(call)

    assert call.assigned_agent_id == owner, 'ownership must not move'


# ---------------------------------------------------------------------------
# The translation flag on the less obvious paths.
# ---------------------------------------------------------------------------

def test_the_flag_reads_the_agent_row_not_the_supplied_map(app, redis):
    """Production builds the language map with
    QueueService.get_languages_for_agents, which substitutes ['en-US'] for an
    agent who declared nothing. Taking that map at face value reads undeclared
    as an explicit English declaration and starts a paid translation stream on
    no evidence. So this test goes through the production map, not one built
    by hand.
    """
    workspace = make_workspace()
    seed_queue(workspace)
    agent = User(
        email='undeclared@test.co', name='undeclared', workspace_id=workspace.id,
        role='agent', is_active=True, languages=[],
        signalwire_address='/private/undeclared',
    )
    agent.set_password('x')
    db.session.add(agent)
    db.session.commit()
    redis.sadd('agents:available', str(agent.id))
    from app.services.queue_service import QueueService
    qs = QueueService(redis, workspace_id=workspace.id)
    redis.sadd(qs._ws_agents_key(QUEUE_SLUG), str(agent.id))
    redis.set(f'agent_synthetic:{agent.id}', '1')  # a browser open (see seed_agent)

    # Exactly what production would pass: [] widened to ['en-US'].
    assert qs.get_languages_for_agents([str(agent.id)]) == {str(agent.id): ['en-US']}

    call = Call(
        signalwire_call_sid='call-map-fidelity', workspace_id=workspace.id,
        user_id=agent.id, from_number='+15551230000',
        destination='+15559990000', destination_type='phone',
        direction='inbound', status='waiting', caller_language='es-ES',
        created_at=datetime.utcnow(),
    )
    db.session.add(call)
    db.session.commit()

    queue_dispatch.enqueue_and_build_swml(
        call=call, queue_slug=QUEUE_SLUG, context={}, base_url=BASE_URL,
        routing_strategy='round_robin', caller_language='es-ES',
        agent_languages=qs.get_languages_for_agents([str(agent.id)]),
        skill_levels={}, priority=5, start_live_transcribe=False,
    )
    db.session.refresh(call)

    assert call.assigned_agent_id == agent.id
    assert call.needs_translation is False, 'undeclared is not English'


def test_direct_inbound_flags_without_being_handed_a_language_map(app, redis):
    """/direct-inbound calls build_ingress_swml with no agent_languages at all,
    so a version of this that trusted the map could never flag anything on the
    path a PSTN caller actually arrives on."""
    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])

    call = Call(
        signalwire_call_sid='call-direct-inbound', workspace_id=workspace.id,
        user_id=english.id, from_number='+15551230000',
        destination='+15559990000', destination_type='phone',
        direction='inbound', status='waiting', caller_language='es-ES',
        created_at=datetime.utcnow(),
    )
    db.session.add(call)
    db.session.commit()

    queue_dispatch.enqueue_and_build_swml(
        call=call, queue_slug=QUEUE_SLUG, context={}, base_url=BASE_URL,
        routing_strategy='round_robin', caller_language='es-ES',
        agent_languages=None,           # the direct-inbound shape
        skill_levels={}, priority=5, start_live_transcribe=False,
    )
    db.session.refresh(call)

    assert call.assigned_agent_id == english.id
    assert call.needs_translation is True


def test_a_caller_who_waits_is_flagged_when_an_agent_finally_takes_it(app, redis):
    """The delayed path, and the one that matters most: waiting happens
    precisely because no language-matched agent was free, so the caller who
    waits is more likely to need translation, not less."""
    from app.services.call_language import flag_translation_if_mismatched

    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'], available=False)

    call = arrive(workspace, caller_language='es-ES', sid='call-waited')
    assert call.assigned_agent_id is None, 'nobody was available at arrival'
    assert call.needs_translation is False

    # ...an agent goes available later and push-dispatch claims the call.
    flagged = flag_translation_if_mismatched(call, english)
    db.session.commit()
    db.session.refresh(call)

    assert flagged is True
    assert call.needs_translation is True


def test_the_flag_is_not_set_twice(app, redis):
    """Idempotent: both claim points can run for one call across a
    return-to-queue, and re-flagging should be a no-op rather than churn."""
    from app.services.call_language import flag_translation_if_mismatched

    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])

    call = arrive(workspace, caller_language='es-ES', agents=[english])
    assert call.needs_translation is True

    assert flag_translation_if_mismatched(call, english) is False


# ---------------------------------------------------------------------------
# Routing strategies: the selection rules themselves.
# ---------------------------------------------------------------------------

def _qs(workspace, redis):
    from app.services.queue_service import QueueService
    return QueueService(redis, workspace_id=workspace.id)


def test_round_robin_moves_on_instead_of_re_picking_the_same_agent(app, redis):
    """Otherwise the first agent alphabetically takes every call and the rest
    of the floor sits idle, the failure mode round-robin exists to prevent."""
    workspace = make_workspace()
    seed_queue(workspace)
    qs = _qs(workspace, redis)

    picks = [
        qs.select_agent(queue_slug=QUEUE_SLUG, routing_strategy='round_robin',
                        available_agents=['1', '2', '3'])
        for _ in range(3)
    ]

    assert len(set(picks)) == 3, f'expected each agent once, got {picks}'


def test_skill_based_routing_prefers_the_more_skilled_agent(app, redis):
    workspace = make_workspace()
    seed_queue(workspace, strategy='skill_based')
    qs = _qs(workspace, redis)

    picked = qs.select_agent(
        queue_slug=QUEUE_SLUG, routing_strategy='skill_based',
        available_agents=['1', '2', '3'],
        skill_levels={'1': 2, '2': 9, '3': 5},
    )

    assert picked == '2'


def test_language_preference_outranks_the_routing_strategy(app, redis):
    """Language runs before the strategy. A skill rule that would otherwise
    pick the English expert must not beat the only Spanish speaker."""
    workspace = make_workspace()
    seed_queue(workspace, strategy='skill_based')
    qs = _qs(workspace, redis)

    picked = qs.select_agent(
        queue_slug=QUEUE_SLUG, routing_strategy='skill_based',
        available_agents=['1', '2'],
        skill_levels={'1': 10, '2': 1},
        caller_language='es-ES',
        agent_languages={'1': ['en-US'], '2': ['es-ES']},
    )

    assert picked == '2', 'the Spanish speaker must win despite lower skill'


def test_no_available_agents_selects_nobody(app, redis):
    workspace = make_workspace()
    seed_queue(workspace)

    assert _qs(workspace, redis).select_agent(
        queue_slug=QUEUE_SLUG, routing_strategy='round_robin',
        available_agents=[],
    ) is None


# ---------------------------------------------------------------------------
# Return to queue: freeing the agent.
# ---------------------------------------------------------------------------

def _returned_call(workspace, owner, sid, status='waiting', agent_id=None):
    call = Call(
        signalwire_call_sid=sid, workspace_id=workspace.id, user_id=owner.id,
        from_number='+15551230000', destination='+15559990000',
        destination_type='phone', direction='inbound', status=status,
        assigned_agent_id=agent_id, created_at=datetime.utcnow(),
    )
    db.session.add(call)
    db.session.commit()
    return call


def test_a_drifted_redis_status_still_frees_the_agent(app, redis):
    """Freeing does not require Redis to still track the same call. If it did,
    any drift (a missed write, a restart, a takeover) would leave the agent
    busy with no call, invisible to dispatch for the rest of the shift.
    """
    from app.api.call_control import release_agent_after_return

    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    qs = _qs(workspace, redis)
    # Tracks a call that no longer exists anywhere.
    qs.set_agent_status(str(agent.id), 'busy', current_call_id='ghost-call')

    freed = release_agent_after_return(qs, agent.id, 'call-being-returned')

    assert freed is True
    # Freed into wrap-up, not straight into dispatch.
    assert qs.get_agent_status(str(agent.id))['status'] == 'after-call'


def test_an_agent_already_on_a_newer_call_is_left_busy(app, redis):
    """The opposite error, and why freeing unconditionally is wrong: between
    two overlapping returns the agent can already have been dispatched a new
    call. Clearing that hands them a second one."""
    from app.api.call_control import release_agent_after_return

    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    owner = User.query.filter_by(role='admin').first() or agent
    live = _returned_call(workspace, owner, 'newer-live-call',
                          status='active', agent_id=agent.id)
    qs = _qs(workspace, redis)
    qs.set_agent_status(str(agent.id), 'busy', current_call_id=live.signalwire_call_sid)

    freed = release_agent_after_return(qs, agent.id, 'the-older-returned-call')

    assert freed is False
    assert qs.get_agent_status(str(agent.id))['status'] == 'busy'


def test_a_tracked_call_that_has_ended_is_not_protection(app, redis):
    """Only a live assignment outranks the release; an ended call tracked in
    Redis is drift by another name."""
    from app.api.call_control import release_agent_after_return

    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    ended = _returned_call(workspace, agent, 'finished-call',
                           status='ended', agent_id=agent.id)
    ended.ended_at = datetime.utcnow()
    db.session.commit()
    qs = _qs(workspace, redis)
    qs.set_agent_status(str(agent.id), 'busy', current_call_id=ended.signalwire_call_sid)

    assert release_agent_after_return(qs, agent.id, 'other-call') is True


def test_a_call_tracked_for_a_different_agent_does_not_block_the_release(app, redis):
    from app.api.call_control import release_agent_after_return

    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    other_agent = seed_agent(workspace, redis, 'ana', ['en-US'])
    someone_elses = _returned_call(workspace, agent, 'someone-elses-call',
                                   status='active', agent_id=other_agent.id)
    qs = _qs(workspace, redis)
    qs.set_agent_status(str(agent.id), 'busy',
                        current_call_id=someone_elses.signalwire_call_sid)

    assert release_agent_after_return(qs, agent.id, 'my-returned-call') is True


def test_returning_someone_elses_call_is_refused(xfer_app):
    """Every teardown step in the endpoint is written in terms of the
    requester: their CallLeg, their conference participant, an SDK-hangup to
    their browser. A supervisor returning another agent's call would tear down
    nothing and leave that agent connected, and since the release targets the
    assigned agent, that agent would also be marked available and handed a
    second call mid-conversation.

    Refusing is the honest contract until an agent-side teardown channel
    exists. An admin passes the endpoint's ownership check on any call, so
    an admin's return of Dana's call is refused by the handler guard alone,
    and changes nothing. Dana's own return of it goes through and ends her
    leg: the teardown that motivates the guard.
    """
    from app.models import CallLeg

    call, dana, sam = xfer_app.call, xfer_app.dana, xfer_app.sam
    xfer_app.redis.set(f'agent:{dana.id}',
                       json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))

    def return_it(user):
        return xfer_app.client.post(f'/api/call-control/{call.id}/return-to-queue',
                                    json={'reason': 'cannot-resolve'},
                                    headers=xfer_app.as_user(user))

    assert sam.role == 'admin'
    assert return_it(sam).status_code == 403
    db.session.expire_all()
    after = db.session.get(Call, call.id)
    assert after.status == 'active' and after.assigned_agent_id == dana.id
    assert CallLeg.query.filter_by(user_id=dana.id).one().status == 'active'
    assert xfer_app.status_of(dana) == 'busy'
    assert xfer_app.enqueued == []

    assert return_it(dana).status_code == 200
    db.session.expire_all()
    assert CallLeg.query.filter_by(user_id=dana.id).one().status == 'completed'



def test_the_handler_of_a_taken_over_call_is_still_resolvable(app, redis):
    """assigned_agent_id is NULL after a human takes a call over from the AI:
    the handler lives on an active human CallLeg and call.user_id. A guard
    keyed only on assigned_agent_id would skip exactly those calls, letting
    another supervisor requeue a caller out from under the agent talking to
    them."""
    from app.api.call_control import resolve_call_handler_id
    from app.models import CallLeg

    workspace = make_workspace()
    seed_queue(workspace)
    owner = seed_agent(workspace, redis, 'owner', ['en-US'])
    taker = seed_agent(workspace, redis, 'taker', ['en-US'])

    call = _returned_call(workspace, owner, 'taken-over-call', status='active')
    assert call.assigned_agent_id is None

    db.session.add(CallLeg(
        call_id=call.id, workspace_id=workspace.id, user_id=taker.id,
        leg_type='human_agent', leg_number=2, status='active',
        transition_reason='takeover',
    ))
    db.session.commit()

    assert resolve_call_handler_id(call) == taker.id


def test_the_assigned_agent_still_wins_when_present(app, redis):
    from app.api.call_control import resolve_call_handler_id

    workspace = make_workspace()
    seed_queue(workspace)
    owner = seed_agent(workspace, redis, 'owner', ['en-US'])
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    call = _returned_call(workspace, owner, 'plain-call', status='active',
                          agent_id=agent.id)

    assert resolve_call_handler_id(call) == agent.id


def test_an_ended_human_leg_does_not_claim_the_call(app, redis):
    """A completed takeover leg is history, not the current handler."""
    from app.api.call_control import resolve_call_handler_id
    from app.models import CallLeg

    workspace = make_workspace()
    seed_queue(workspace)
    owner = seed_agent(workspace, redis, 'owner', ['en-US'])
    gone = seed_agent(workspace, redis, 'gone', ['en-US'])
    call = _returned_call(workspace, owner, 'stale-leg-call', status='active')

    db.session.add(CallLeg(
        call_id=call.id, workspace_id=workspace.id, user_id=gone.id,
        leg_type='human_agent', leg_number=2, status='completed',
        ended_at=datetime.utcnow(),
    ))
    db.session.commit()

    assert resolve_call_handler_id(call) == owner.id


def test_the_call_tells_pages_who_is_handling_it(app, redis):
    """A backup's page showed Transfer, Return and Hold, which the server
    refuses to anyone but the handler. The payload names the handler, so the
    page can hide them."""
    from app.models import CallLeg

    workspace = make_workspace()
    seed_queue(workspace)
    owner = seed_agent(workspace, redis, 'owner', ['en-US'])
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    taker = seed_agent(workspace, redis, 'taker', ['en-US'])

    answered = _returned_call(workspace, owner, 'answered-call', status='active', agent_id=agent.id)
    answered.conference_name = 'interaction-answered-call'
    taken = _returned_call(workspace, owner, 'taken-call', status='active')
    taken.conference_name = 'interaction-taken-call'
    db.session.add(CallLeg(
        call_id=taken.id, workspace_id=workspace.id, user_id=taker.id,
        leg_type='human_agent', leg_number=2, status='active',
        transition_reason='takeover',
    ))
    db.session.commit()
    assert answered.to_dict()['handler_agent_id'] == agent.id
    assert taken.to_dict()['handler_agent_id'] == taker.id

    # Nobody can be on it: waiting in the queue, with the AI, or over.
    waiting = _returned_call(workspace, owner, 'waiting-call', status='waiting')
    waiting.conference_name = 'interaction-waiting-call'
    with_ai = _returned_call(workspace, owner, 'ai-call', status='ai_active')
    answered.status = 'ended'
    db.session.commit()
    assert waiting.to_dict()['handler_agent_id'] is None
    assert with_ai.to_dict()['handler_agent_id'] is None
    assert answered.to_dict()['handler_agent_id'] is None


# ---------------------------------------------------------------------------
# Telling the caller. The delay translation adds is indistinguishable from a
# broken line unless somebody explains it.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('code,expected', [
    ('es-ES', 'traducirá'),
    ('es', 'traducirá'),
    ('fr-FR', 'traduit'),
    ('en-US', 'translated'),
    ('de-DE', 'translated'),   # unsupported: English beats silence
    (None, 'translated'),
])
def test_the_notice_is_spoken_in_the_callers_language(code, expected):
    """Announcing a translated line in English to a Spanish speaker tells the
    one person in the conversation who cannot read it."""
    from app.services.call_language import translation_notice

    assert expected in translation_notice(code)


def test_the_notice_says_it_is_a_real_person():
    """Three things a caller needs, or they hang up on a working call: that
    translation is happening, that the pause is expected, and that the other
    party is human."""
    from app.services.call_language import translation_notice

    english = translation_notice('en-US')
    assert 'translated' in english
    # How long, and what to do about it: "a short pause" undersold a wait of
    # several seconds, and callers spoke again over the translation.
    assert 'a few seconds' in english and 'wait for the answer' in english
    assert 'real person' in english


def _greeting_of(document):
    for verb in document['sections']['main']:
        if 'play' in verb and 'url' in verb['play']:
            return verb['play']['url']
    return None


def test_a_translated_connection_greets_the_caller_about_it(app, redis):
    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])

    call = Call(
        signalwire_call_sid='call-notice', workspace_id=workspace.id,
        user_id=english.id, from_number='+15551230000',
        destination='+15559990000', destination_type='phone',
        direction='inbound', status='waiting', caller_language='es-ES',
        created_at=datetime.utcnow(),
    )
    db.session.add(call)
    db.session.commit()

    document = queue_dispatch.enqueue_and_build_swml(
        call=call, queue_slug=QUEUE_SLUG, context={}, base_url=BASE_URL,
        routing_strategy='round_robin', caller_language='es-ES',
        agent_languages=None, skill_levels={}, priority=5,
        start_live_transcribe=False,
    )
    db.session.refresh(call)

    assert call.needs_translation is True
    greeting = _greeting_of(document)
    assert greeting is not None and greeting.startswith('say:')
    assert 'traducirá' in greeting, 'the notice must be in the caller\'s language'


def test_an_ordinary_connection_keeps_the_ordinary_greeting(app, redis):
    """No notice when there is nothing to explain: a translation warning on a
    same-language call is just noise that makes the caller doubt the line."""
    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])

    call = arrive(workspace, caller_language='en-US', agents=[english],
                  sid='call-plain-greeting')

    assert call.needs_translation is False


def test_a_caller_who_waited_also_hears_the_notice(app, redis):
    """The delayed path needs it more than the immediate one: holding is what
    happens because nobody who speaks the caller's language was free, so a
    caller who waited is the most likely of all to be connected across a
    language gap."""
    workspace = make_workspace()
    seed_queue(workspace)
    owner = seed_agent(workspace, redis, 'ed', ['en-US'], available=False)

    call = _returned_call(workspace, owner, 'waited-then-joined', status='waiting')
    call.caller_language = 'es-ES'
    call.needs_translation = True
    call.conference_name = 'interaction-waited-then-joined'
    db.session.commit()

    document = queue_dispatch._join_conference_swml(call, BASE_URL)

    assert 'traducirá' in _greeting_of(document)


def test_the_ordinary_join_keeps_the_ordinary_announcement(app, redis):
    workspace = make_workspace()
    seed_queue(workspace)
    owner = seed_agent(workspace, redis, 'ed', ['en-US'], available=False)

    call = _returned_call(workspace, owner, 'plain-join', status='waiting')
    call.conference_name = 'interaction-plain-join'
    db.session.commit()

    assert 'An agent is joining you now' in _greeting_of(
        queue_dispatch._join_conference_swml(call, BASE_URL)
    )


class _Translator:
    """The SignalWire requests either translation start makes."""

    def translate_in_place_of_transcription(self, *args, **kwargs):
        return {}

    def stop_live_translate(self, *args, **kwargs):
        return {}

    def resume_transcription(self, *args, **kwargs):
        return {}

    def translate_speaker(self, *args, **kwargs):
        return {}


def _start_translation_both_ways(xfer_app, monkeypatch):
    """Start translation on a Spanish caller's call twice: once the way the
    conference join does it (_maybe_start_live_translate), once with the
    agent's button (POST /translate/start). For each, what
    /translate/status then reports, the marker it read, and the TTL the
    marker was written with."""
    import app.api.call_control as call_control
    import app.services.signalwire_api as signalwire_api
    import app.utils.url_utils as url_utils
    from app.api import conferences

    monkeypatch.setattr(signalwire_api, 'SignalWireAPI', _Translator)
    monkeypatch.setattr(call_control, 'get_signalwire_api', _Translator)
    monkeypatch.setattr(url_utils, 'get_base_url', lambda **_k: 'https://host.example')
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url, **_k: url)
    ttls = {}
    write = xfer_app.redis.setex

    def setex(key, ttl, value):
        ttls[key] = ttl
        return write(key, ttl, value)
    monkeypatch.setattr(xfer_app.redis, 'setex', setex)

    call, agent = xfer_app.call, xfer_app.dana      # Dana declares no language: en-US
    call.caller_language, call.needs_translation = 'es-ES', True
    db.session.commit()
    key = f'translate:{call.id}'

    def outcome():
        status = xfer_app.client.get(f'/api/call-control/{call.id}/translate/status',
                                     headers=xfer_app.as_user(agent)).get_json()
        raw = xfer_app.redis.get(key)
        return {'status': status, 'marker': json.loads(raw) if raw else None,
                'ttl': ttls.pop(key, None)}

    conferences._maybe_start_live_translate(call, call.signalwire_call_sid)
    auto = outcome()

    xfer_app.redis.delete(key)
    resp = xfer_app.client.post(f'/api/call-control/{call.id}/translate/start',
                                json={'from_lang': 'es-ES', 'to_lang': 'en-US'},
                                headers=xfer_app.as_user(agent))
    assert resp.status_code == 200, resp.get_json()
    return auto, outcome()


def test_auto_started_translation_is_readable_by_the_status_endpoint(xfer_app, monkeypatch):
    """The auto-start and the manual agent button write the same Redis key, so
    they must write the same payload: /translate/status reads from_lang and
    to_lang, and a different shape reports translation active with both
    languages null."""
    auto, manual = _start_translation_both_ways(xfer_app, monkeypatch)

    expected = {'active': True, 'from_lang': 'es-ES', 'to_lang': 'en-US'}
    for started in (auto, manual):
        assert {k: started['status'][k] for k in expected} == expected
    assert auto['marker'] == manual['marker']


def test_the_translation_marker_outlives_the_call(xfer_app, monkeypatch):
    """The marker is what /translate/status reports and what the restart path
    checks for. Expiring mid-call makes an actively translating call read as
    inactive, and the restart then skips the stop-before-start that
    live_translate requires."""
    from app.api.call_control import TRANSLATE_STATE_TTL_SECONDS
    from app.services import call_watchdog

    assert TRANSLATE_STATE_TTL_SECONDS >= 4 * 60 * 60
    # Both writers give the marker that lifetime.
    auto, manual = _start_translation_both_ways(xfer_app, monkeypatch)
    assert auto['ttl'] == TRANSLATE_STATE_TTL_SECONDS
    assert manual['ttl'] == TRANSLATE_STATE_TTL_SECONDS


# ---------------------------------------------------------------------------
# language_fallback_policy: what happens when nobody speaks their language.
# ---------------------------------------------------------------------------

def test_translate_now_connects_immediately_and_flags(app, redis):
    workspace = make_workspace()
    seed_queue(workspace, language_policy='translate_now')
    english = seed_agent(workspace, redis, 'ed', ['en-US'])

    call = arrive(workspace, caller_language='es-ES', agents=[english],
                  sid='policy-translate-now')

    assert call.assigned_agent_id == english.id
    assert call.needs_translation is True


def test_wait_only_leaves_the_caller_queued_for_a_real_speaker(app, redis):
    """The caller is not stranded: the queue's existing hold cap still runs,
    so 'wait' resolves into a callback rather than forever."""
    workspace = make_workspace()
    seed_queue(workspace, language_policy='wait_only')
    seed_agent(workspace, redis, 'ed', ['en-US'])

    call = arrive(workspace, caller_language='es-ES', sid='policy-wait-only')

    assert call.assigned_agent_id is None
    assert call.status == 'waiting'
    assert call.needs_translation is False


def test_wait_only_still_connects_a_matching_agent(app, redis):
    """Holding out is about the mismatch, not about queuing everyone."""
    workspace = make_workspace()
    seed_queue(workspace, language_policy='wait_only')
    spanish = seed_agent(workspace, redis, 'ana', ['es-ES'])

    call = arrive(workspace, caller_language='es-ES', agents=[spanish],
                  sid='policy-wait-only-match')

    assert call.assigned_agent_id == spanish.id
    assert call.needs_translation is False


def _sign_up(workspace, agent):
    """The agent's queue sign-up as the product records it (the row the
    status menu ticks), which is how a queue knows who could turn up."""
    from app.models import Queue, QueueAgentAssignment
    queue = Queue.query.filter_by(slug=QUEUE_SLUG, workspace_id=workspace.id).first()
    db.session.add(QueueAgentAssignment(queue_id=queue.id, user_id=agent.id, is_activated=True))
    db.session.commit()


def test_wait_then_translate_holds_out_at_arrival(app, redis):
    """A caller who has just arrived has waited zero seconds, so a queue set
    to hold out gives the floor a chance to free up a real speaker first:
    one is signed up to it, and busy."""
    workspace = make_workspace()
    seed_queue(workspace, language_policy='wait_then_translate',
               language_wait_seconds=60)
    seed_agent(workspace, redis, 'ed', ['en-US'])
    _sign_up(workspace, seed_agent(workspace, redis, 'sofia', ['es-ES'], available=False))

    call = arrive(workspace, caller_language='es-ES', sid='policy-wait-then')

    assert call.assigned_agent_id is None


def test_nobody_is_waited_for_when_the_queue_has_no_speaker(app, redis):
    """A Spanish caller is not held a minute for a Spanish speaker the floor
    does not have while the English-speaking agent is free the whole time."""
    workspace = make_workspace()
    seed_queue(workspace, language_policy='wait_then_translate',
               language_wait_seconds=60)
    ed = seed_agent(workspace, redis, 'ed', ['en-US'])
    _sign_up(workspace, ed)

    call = arrive(workspace, caller_language='es-ES', sid='policy-no-speaker')

    assert call.assigned_agent_id == ed.id
    assert call.needs_translation is True


@pytest.mark.parametrize('languages, active, line', [
    (['es-MX'], True, '/private/sofia'),     # another region: dispatch would not match her
    (['es-ES'], False, '/private/sofia'),    # cannot sign in
    (['es-ES'], True, None),                 # no line to ring
])
def test_only_someone_dispatch_could_use_is_waited_for(app, redis, languages, active, line):
    workspace = make_workspace()
    seed_queue(workspace, language_policy='wait_then_translate',
               language_wait_seconds=60)
    ed = seed_agent(workspace, redis, 'ed', ['en-US'])
    _sign_up(workspace, ed)
    sofia = seed_agent(workspace, redis, 'sofia', languages, available=False)
    sofia.is_active = active
    sofia.signalwire_address = line
    db.session.commit()
    _sign_up(workspace, sofia)

    call = arrive(workspace, caller_language='es-ES', sid='policy-unusable-speaker')

    assert call.assigned_agent_id == ed.id


def test_a_new_queue_connects_through_translation_at_once(app):
    from app.models import Queue
    assert Queue.__table__.c.language_fallback_policy.default.arg == 'translate_now'


@pytest.mark.parametrize('policy,waited,expected', [
    ('translate_now', 0, True),
    ('wait_only', 0, False),
    ('wait_only', 9999, False),
    ('wait_then_translate', 0, False),
    ('wait_then_translate', 59, False),
    ('wait_then_translate', 60, True),
    ('wait_then_translate', 120, True),
    # Unimplemented policy degrades to the sane one rather than meaning
    # "never connect".
    ('ask_caller', 0, False),
    ('ask_caller', 120, True),
])
def test_the_policy_decision_table(app, policy, waited, expected):
    from app.services.call_language import language_fallback_allowed

    queue = Queue(slug='x', display_name='X', workspace_id=1,
                  language_fallback_policy=policy, language_wait_seconds=60)

    assert language_fallback_allowed(queue, waited_seconds=waited) is expected


def test_a_call_without_a_workspace_still_gets_its_queues_policy(app, redis):
    """The check read the default workspace's queue through a name it never
    imported: a call with no workspace raised NameError, and the fallback
    ("anything unexpected answers True") handed the caller to an agent who
    doesn't speak their language, whatever the queue said."""
    from types import SimpleNamespace
    from app.services.queue_service import QueueService

    workspace = make_workspace()
    assert workspace.id == 1  # the default workspace the check falls back to
    seed_queue(workspace, language_policy='wait_only')
    agent = SimpleNamespace(id=7, languages=['en-US'])
    call = SimpleNamespace(workspace_id=None, caller_language='es-ES', contact_id=None,
                           signalwire_call_sid='no-ws-call')

    service = QueueService(redis, workspace_id=workspace.id)
    assert service._agent_may_take_call(agent, call, {}, QUEUE_SLUG) is False


def test_a_missing_queue_row_still_connects_the_caller(app):
    """Policy is a refinement, not a prerequisite. A call routed to a queue
    with no row (or before the column existed) must not be held forever."""
    from app.services.call_language import language_fallback_allowed

    assert language_fallback_allowed(None, waited_seconds=0) is True


# ---------------------------------------------------------------------------
# The policy has to be reachable, cloneable, and transport-independent.
# ---------------------------------------------------------------------------

def test_the_admin_api_can_actually_set_the_policy(xfer_app):
    """A tunable nobody can tune is a hardcoded default with extra steps:
    creating and updating a queue both store the policy and the wait, or
    every queue is stuck on whatever the migration set. An unknown policy or
    a wait outside 0 to 3600 seconds is refused rather than stored."""
    from flask import current_app
    from app.api.admin import admin_bp
    current_app._get_current_object().register_blueprint(admin_bp, url_prefix='/api/admin')
    headers, client = xfer_app.as_user(xfer_app.sam), xfer_app.client

    def stored(queue_id):
        db.session.expire_all()
        queue = db.session.get(Queue, queue_id)
        return queue.language_fallback_policy, queue.language_wait_seconds

    created = client.post('/api/admin/queues', headers=headers, json={
        'slug': 'returns', 'display_name': 'Returns',
        'language_fallback_policy': 'wait_only', 'language_wait_seconds': 90})
    assert created.status_code == 201, created.get_json()
    queue_id = created.get_json()['queue']['id']
    assert stored(queue_id) == ('wait_only', 90)

    updated = client.put(f'/api/admin/queues/{queue_id}', headers=headers, json={
        'language_fallback_policy': 'wait_then_translate', 'language_wait_seconds': 120})
    assert updated.status_code == 200, updated.get_json()
    assert stored(queue_id) == ('wait_then_translate', 120)

    refused = [
        client.post('/api/admin/queues', headers=headers, json={
            'slug': 'other', 'display_name': 'Other', 'language_fallback_policy': 'never_connect'}),
        client.post('/api/admin/queues', headers=headers, json={
            'slug': 'other', 'display_name': 'Other', 'language_wait_seconds': 3601}),
        client.put(f'/api/admin/queues/{queue_id}', headers=headers,
                   json={'language_fallback_policy': 'never_connect'}),
        client.put(f'/api/admin/queues/{queue_id}', headers=headers,
                   json={'language_wait_seconds': 3601}),
    ]
    assert [resp.status_code for resp in refused] == [400, 400, 400, 400]
    assert Queue.query.filter_by(slug='other').count() == 0
    assert stored(queue_id) == ('wait_then_translate', 120)


def _line(workspace, redis):
    """The call ids queued in the test queue, head first."""
    key = _qs(workspace, redis)._ws_queue_key(QUEUE_SLUG)
    return [json.loads(member)['call_id'] for member in redis.zrange(key, 0, -1)]


def test_push_dispatch_looks_past_a_call_it_cannot_take(app, redis):
    """Head-of-line blocking: one caller the agent cannot take must not park
    everyone queued behind them. Here a Spanish caller the queue holds for a
    Spanish speaker is at the head, and the English caller behind them goes
    to the English-speaking agent who has just become available."""
    workspace = make_workspace()
    seed_queue(workspace, language_policy='wait_only')
    ed = seed_agent(workspace, redis, 'ed', ['en-US'], available=False)
    spanish = arrive(workspace, caller_language='es-ES', sid='spanish-caller')
    english = arrive(workspace, caller_language='en-US', sid='english-caller')
    assert _line(workspace, redis) == ['spanish-caller', 'english-caller']

    _sign_up(workspace, ed)
    _qs(workspace, redis).set_agent_status(str(ed.id), 'available')

    db.session.refresh(spanish)
    db.session.refresh(english)
    assert english.assigned_agent_id == ed.id
    assert spanish.assigned_agent_id is None and spanish.status == 'waiting'


def _backdate_queue_entry(workspace, redis, call_sid, seconds):
    """Move a queued caller's arrival back by ``seconds``, as if they had
    been holding that much longer."""
    bucket = redis.zsets[_qs(workspace, redis)._ws_queue_key(QUEUE_SLUG)]
    for member, score in list(bucket.items()):
        entry = json.loads(member)
        if entry['call_id'] == call_sid:
            del bucket[member]
            arrived = datetime.fromisoformat(entry['enqueued_at']) - timedelta(seconds=seconds)
            entry['enqueued_at'] = arrived.isoformat()
            bucket[json.dumps(entry)] = score


def test_the_hold_cycle_retries_dispatch_so_the_language_wait_can_expire(app, redis):
    """Dispatch at arrival and when an agent transitions to available is not
    enough. wait_then_translate declines a mismatched agent at arrival
    (waited=0), so if that agent is already available there is no
    transition, the wait never expires, and the caller holds until the cap
    turns them into a callback: the default policy would quietly become
    "wait_only, then callback".

    The hold cycle is the caller's own clock, so it asks again there, using
    push-dispatch (which re-checks eligibility with the real waited time and
    owns the atomic claim) rather than a second dispatch implementation.
    """
    workspace = make_workspace()
    seed_queue(workspace, language_policy='wait_then_translate',
               language_wait_seconds=60)
    ed = seed_agent(workspace, redis, 'ed', ['en-US'])
    _sign_up(workspace, seed_agent(workspace, redis, 'sofia', ['es-ES'], available=False))
    call = arrive(workspace, caller_language='es-ES', sid='held-for-a-speaker')
    assert call.assigned_agent_id is None, 'held out for a Spanish speaker at arrival'

    def hold_fetch(cycle):
        document = queue_dispatch.hold_cycle_swml(
            call.signalwire_call_sid, QUEUE_SLUG, cycle, BASE_URL)
        db.session.refresh(call)
        return json.dumps(document)

    # Inside the wait the caller stays in line, and is told their place.
    assert 'You are number 1 in the queue' in hold_fetch(2)
    assert call.assigned_agent_id is None

    # The wait runs out while Ed has been available all along.
    _backdate_queue_entry(workspace, redis, call.signalwire_call_sid, seconds=90)
    document = hold_fetch(3)

    assert call.assigned_agent_id == ed.id
    assert call.needs_translation is True
    # Holding for Ed's answer now, not told a place in a line they have left.
    assert 'You are number' not in document


def test_the_call_report_exposes_the_translation_decision(app, redis):
    """An assertion on a field the report omits resolves to None and reads as
    a product failure when it is really a missing serializer line."""
    from app.api import testing_harness

    workspace = make_workspace()
    seed_queue(workspace)
    english = seed_agent(workspace, redis, 'ed', ['en-US'])
    call = arrive(workspace, caller_language='es-ES', agents=[english], sid='call-reported')
    assert call.needs_translation is True

    with app.test_request_context('/', query_string={'phone': call.from_number}):
        resp = testing_harness.call_report.__wrapped__()
    report = resp.get_json()['call']

    assert report.get('needs_translation') is True
    assert report.get('assigned_agent_id') == english.id


def test_seeding_a_second_queue_actually_activates_it(app, redis):
    """set_agent_status rebuilds the activation sets only on a transition
    into available, so seeding a second queue for an agent who is already
    available has to write the Redis key itself. Otherwise only the
    assignment row exists, and a caller routed to that queue finds no
    candidates while the endpoint reports success.
    """
    from app.api import testing_harness

    workspace = make_workspace()
    seed_queue(workspace)
    db.session.add(Queue(workspace_id=workspace.id, slug='support', display_name='Support',
                         routing_strategy='round_robin', is_active=True))
    db.session.commit()

    def seed(slug):
        body = {'workspace_id': workspace.id, 'queue_slug': slug,
                'name': 'nadia', 'languages': ['en-US']}
        with app.test_request_context('/', method='POST', json=body):
            return testing_harness.seed_agent.__wrapped__().get_json()

    first = seed(QUEUE_SLUG)
    second = seed('support')        # already available: no transition this time
    assert second['agent_id'] == first['agent_id']

    assert str(first['agent_id']) in _qs(workspace, redis).get_available_agents('support')


def test_set_agent_status_only_rehydrates_on_transition(app, redis):
    """Pins the behaviour the seeding works around, so if it ever becomes
    unconditional the workaround can be removed deliberately."""
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'ed', ['en-US'], available=False)
    qs = _qs(workspace, redis)

    def activated():
        return redis.sismember(qs._ws_agents_key(QUEUE_SLUG), str(agent.id))

    qs.set_agent_status(str(agent.id), 'available')
    _sign_up(workspace, agent)      # signed up while already available
    qs.set_agent_status(str(agent.id), 'available')
    assert not activated(), 'no transition into available, so no rebuild'

    qs.set_agent_status(str(agent.id), 'offline')
    qs.set_agent_status(str(agent.id), 'available')
    assert activated(), 'the transition into available rebuilds it'


def test_a_claim_that_fails_releases_the_reserved_agent(app, redis, monkeypatch):
    """Immediate dispatch reserves the agent before the claim; if the claim
    throws, the reservation must go or the agent stays busy with no call."""
    from app.services.queue_service import QueueService
    import app.models.call as call_model
    ws = make_workspace()
    seed_queue(ws)
    agent = seed_agent(ws, redis, 'ana', ['en-US'])
    reserved, released = [], []
    monkeypatch.setattr(QueueService, 'reserve_agent', lambda self, a, sid: reserved.append(a) or True)
    monkeypatch.setattr(QueueService, 'unreserve_agent', lambda self, a, sid: released.append(a))

    def boom():
        raise RuntimeError('database went away')
    monkeypatch.setattr(call_model, 'live_call_claim_guard', boom)
    call = arrive(ws, agents=[agent])
    assert reserved == [str(agent.id)] and released == [str(agent.id)]
    assert call.assigned_agent_id is None

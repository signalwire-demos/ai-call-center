"""Telling a caller who is still there from one who hung up.

SignalWire sends no hangup for a caller parked in our SWML
(app/services/caller_presence), so a caller who hung up while waiting could
stay 'waiting' and be offered to an agent whose Answer joins an empty
conference. Callers hold in the hold cycle until an agent answers, every
document their leg fetches is proof of life, and the Answer moves them in.
"""
import base64
import json
import time
from types import SimpleNamespace

import pytest

from app import db
from app.models import Call, CallLeg

from test_call_offers import offer_app  # noqa: F401  (fixture)

SID = 'caller-leg-1'
CONF = 'interaction-caller-leg-1'


def _seen_at(env, where, seconds_ago):
    env.redis.set(f'call_seen:{SID}', json.dumps({'at': time.time() - seconds_ago, 'where': where}))


def _offer(env):
    from app.services.call_offers import start_timer
    start_timer(env.call, env.dana.id, kind='queue')


def _main(doc):
    return doc['sections']['main']


def _verb(doc, name):
    return next((v[name] for v in _main(doc) if isinstance(v, dict) and name in v), None)


@pytest.fixture()
def webhook_auth(monkeypatch):
    monkeypatch.delenv('INTERNAL_AUTH_USER', raising=False)
    monkeypatch.delenv('INTERNAL_AUTH_PASSWORD', raising=False)
    monkeypatch.setenv('WEBHOOK_AUTH_USER', 'svc')
    monkeypatch.setenv('WEBHOOK_AUTH_PASSWORD', 'svc-secret')
    monkeypatch.delenv('WEBHOOK_AUTH_REQUIRED', raising=False)
    return {'Authorization': f"Basic {base64.b64encode(b'svc:svc-secret').decode()}"}


# -- presence ---------------------------------------------------------------

def test_a_caller_who_stopped_fetching_the_hold_cycle_has_hung_up(offer_app):
    from app.services import caller_presence
    caller_presence.touch(SID, 'hold')
    assert not caller_presence.silent_in_hold(offer_app.call)
    later = time.time() + caller_presence.HOLD_SILENCE_SECONDS + 1
    assert caller_presence.silent_in_hold(offer_app.call, now=later)
    # The watchdog's liveness key moves with it.
    assert offer_app.redis.get(f'call_heartbeat:{SID}') == '1'


def test_unsure_is_never_gone(offer_app):
    from app.services import caller_presence
    assert not caller_presence.silent_in_hold(offer_app.call)        # never seen
    _seen_at(offer_app, 'conference', 600)                           # talking: no fetches expected
    assert not caller_presence.silent_in_hold(offer_app.call)


def test_a_gone_caller_is_closed_and_their_leg_hung_up(offer_app):
    from app.services import caller_presence
    caller_presence.caller_gone(offer_app.call, 'test')
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'ended' and call.hangup_direction == 'caller'
    assert offer_app.hangups == [SID]
    # A banner still offering it comes down ("The caller hung up before you answered").
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'ended'},
            str(offer_app.dana.id)) in offer_app.emits
    assert offer_app.status_of(offer_app.dana) == 'available'       # was busy on it
    # Already closed: nothing twice.
    caller_presence.caller_gone(call, 'again')
    assert offer_app.hangups == [SID]


# -- the Answer ---------------------------------------------------------------

def test_the_answer_brings_the_holding_caller_in(offer_app):
    _seen_at(offer_app, 'hold', 5)
    _offer(offer_app)
    assert offer_app.join(offer_app.dana).status_code == 200
    [(sid, dest)] = offer_app.moves
    assert sid == SID and f'/api/queues/join-conference?call_sid={SID}' in dest


def test_answering_a_caller_who_hung_up_says_so(offer_app):
    _seen_at(offer_app, 'hold', 120)
    _offer(offer_app)
    resp = offer_app.join(offer_app.dana)
    assert resp.status_code == 409
    assert resp.get_json() == {'error': 'The caller hung up.', 'code': 'offer_gone'}
    assert offer_app.moves == []
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'ended' and call.hangup_direction == 'caller'


def test_a_caller_already_in_the_conference_is_not_moved_again(offer_app):
    from app.services.queue_dispatch import bring_caller_to_agent
    _seen_at(offer_app, 'conference', 1)
    assert bring_caller_to_agent(offer_app.call, 'https://host.example')
    assert offer_app.moves == []


def test_the_join_document_joins_only_a_call_someone_is_answering(offer_app):
    from app.services import caller_presence
    from app.services.queue_dispatch import join_document_swml
    doc = join_document_swml(SID, 'https://host.example')
    join = _verb(doc, 'join_conference')
    assert join['name'] == CONF
    # The caller's own leave is how a hangup in the conference is seen.
    assert f'/api/conferences/{CONF}/status' in join['status_callback']
    assert 'leave' in join['status_callback_event']
    assert '/api/queues/after-conference' in _verb(doc, 'transfer')['dest']
    assert caller_presence.seen(SID)['where'] == 'conference'

    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    doc = join_document_swml(SID, 'https://host.example')
    assert _verb(doc, 'join_conference') is None
    assert '/api/queues/support/hold' in _verb(doc, 'transfer')['dest']
    assert caller_presence.seen(SID)['where'] == 'hold'

    call.status = 'ended'
    db.session.commit()
    assert _main(join_document_swml(SID, 'https://host.example')) == ['hangup']
    assert _main(join_document_swml('no-such-leg', 'https://host.example')) == ['hangup']


def test_the_join_document_needs_the_webhook_credentials(offer_app, webhook_auth):
    from app.api.queues import queues_bp
    offer_app.app.register_blueprint(queues_bp, url_prefix='/api/queues')
    client = offer_app.app.test_client()
    assert client.get(f'/api/queues/join-conference?call_sid={SID}').status_code == 401
    resp = client.get(f'/api/queues/join-conference?call_sid={SID}', headers=webhook_auth)
    assert resp.status_code == 200 and _verb(resp.get_json(), 'join_conference')['name'] == CONF


# -- the conference's own events ------------------------------------------------

def _event(env, headers, status, leg):
    return env.app.test_client().post(f'/api/conferences/{CONF}/status', headers=headers, json={
        'event_type': 'calling.conference',
        'params': {'status': status, 'call_id': leg, 'conference_name': CONF},
    })


def _run_tasks(env):
    while env.tasks:
        fn, args = env.tasks.pop(0)
        fn(*args)
        db.session.expire_all()


def test_conference_events_need_the_webhook_credentials(offer_app, webhook_auth):
    assert _event(offer_app, {}, 'participant-leave', SID).status_code == 401


def test_a_caller_who_leaves_and_never_fetches_again_hung_up(offer_app, webhook_auth):
    call = Call.query.get(offer_app.call.id)
    call.status = 'active'
    db.session.commit()
    _seen_at(offer_app, 'conference', 60)
    assert _event(offer_app, webhook_auth, 'participant-leave', SID).status_code == 200
    _run_tasks(offer_app)
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'ended' and call.hangup_direction == 'caller'
    assert offer_app.hangups == [SID]


def test_a_caller_moved_on_by_us_is_not_taken_for_gone(offer_app, webhook_auth):
    # A leave is also what a move looks like (a transfer, the agent's line
    # dropping): the leg fetches its next document within a second or two.
    call = Call.query.get(offer_app.call.id)
    call.status = 'active'
    db.session.commit()
    assert _event(offer_app, webhook_auth, 'participant-leave', SID).status_code == 200
    _seen_at(offer_app, 'hold', 0)
    _run_tasks(offer_app)
    assert Call.query.get(offer_app.call.id).status == 'active'
    assert offer_app.hangups == []


def test_the_agents_join_records_their_leg_for_whisper(offer_app, webhook_auth):
    offer_app.redis.set('conf_member:agent-leg-9', json.dumps({
        'agent_id': offer_app.dana.id, 'type': None, 'call_db_id': offer_app.call.id}))
    assert _event(offer_app, webhook_auth, 'participant-join', 'agent-leg-9').status_code == 200
    leg = CallLeg.query.filter_by(call_id=offer_app.call.id, user_id=offer_app.dana.id).one()
    assert leg.leg_type == 'human_agent' and leg.signalwire_sid == 'agent-leg-9' and leg.status == 'active'
    # ...and that is the call going active: not the browser's early
    # 'trying', after which a failed dial left the caller alone, unre-queued.
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'active' and call.handler_type == 'human' and call.answered_at is not None
    from app.models import HandlingSegment
    [segment] = HandlingSegment.query.filter_by(call_id=call.id, segment_type='human').all()
    assert segment.agent_id == offer_app.dana.id
    # The banner comes down in Dana's other tabs, through the room it came in on.
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'answered'},
            str(offer_app.dana.id)) in offer_app.emits


def test_a_late_join_after_the_offer_moved_on_does_not_activate_the_call(offer_app, webhook_auth):
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None      # expired and re-queued
    db.session.commit()
    offer_app.redis.set('conf_member:agent-leg-9', json.dumps({
        'agent_id': offer_app.dana.id, 'type': None, 'call_db_id': offer_app.call.id}))
    assert _event(offer_app, webhook_auth, 'participant-join', 'agent-leg-9').status_code == 200
    assert Call.query.get(offer_app.call.id).status == 'waiting'


@pytest.mark.parametrize('member_type, freed', [('whisper', True), ('backup', True),
                                                 (None, False), ('takeover', False)])
def test_a_line_that_is_not_the_handlers_leaving_can_end_a_busy_for_it(
        offer_app, webhook_auth, monkeypatch, member_type, freed):
    # The tab that set the Busy may be gone (agent_presence.leg_left).
    from app.services import agent_presence
    left = []
    monkeypatch.setattr(agent_presence, 'leg_left', lambda agent_id, leg: left.append((agent_id, leg)))
    offer_app.redis.set('conf_member:sup-leg', json.dumps({
        'agent_id': offer_app.kim.id, 'type': member_type, 'call_db_id': offer_app.call.id}))

    assert _event(offer_app, webhook_auth, 'participant-leave', 'sup-leg').status_code == 200

    assert left == ([(offer_app.kim.id, 'sup-leg')] if freed else [])


def test_a_whisper_line_leaving_ends_the_busy_it_was_for(offer_app, webhook_auth, monkeypatch):
    # End to end: the leave event arrives while the line's participant row
    # is still active; it must not count as a line still in a call.
    from datetime import datetime
    from app.models import Conference, ConferenceParticipant
    from app.services import agent_presence
    from app.services.queue_service import QueueService
    qs = QueueService(offer_app.redis, workspace_id=offer_app.kim.workspace_id)
    monkeypatch.setattr(agent_presence, '_queue_service', lambda: qs)
    agent_presence.request_status(offer_app.kim.id, 'busy', for_leg=True)
    conference = Conference.query.filter_by(conference_name=CONF).first()
    if conference is None:
        conference = Conference(workspace_id=offer_app.call.workspace_id, conference_name=CONF,
                                conference_type='interaction', status='active')
        db.session.add(conference)
        db.session.flush()
    db.session.add(ConferenceParticipant(workspace_id=offer_app.call.workspace_id, conference_id=conference.id,
                                         participant_type='supervisor', participant_id=str(offer_app.kim.id),
                                         call_sid='sup-leg', status='active', joined_at=datetime.utcnow()))
    db.session.commit()
    offer_app.redis.set('conf_member:sup-leg', json.dumps({
        'agent_id': offer_app.kim.id, 'type': 'whisper', 'call_db_id': offer_app.call.id}))

    assert _event(offer_app, webhook_auth, 'participant-leave', 'sup-leg').status_code == 200

    assert offer_app.status_of(offer_app.kim) == 'after-call'


def test_a_supervisors_join_is_not_taken_for_the_agents(offer_app, webhook_auth):
    offer_app.redis.set('conf_member:sup-leg', json.dumps({
        'agent_id': offer_app.kim.id, 'type': 'monitor', 'call_db_id': offer_app.call.id}))
    assert _event(offer_app, webhook_auth, 'participant-join', 'sup-leg').status_code == 200
    assert CallLeg.query.filter_by(call_id=offer_app.call.id).count() == 0


# -- the hold queue's own events --------------------------------------------------
#
# A hold segment waits in SignalWire's queue (enter_queue) for its status_url:
# 'leave' the moment a waiting caller hangs up. The segment ending on time and
# an Answer moving the caller leave the queue too; the leg fetches its next
# document right after, and that fetch is what tells them apart.

def _hold_doc(env, cycle=3):
    from app.services.queue_dispatch import hold_cycle_swml
    return hold_cycle_swml(SID, 'support', cycle, 'https://host.example')


def _hold_event(env, headers, status, *, url=None, leg=SID, leave_ts=None):
    params = {'status': status, 'call_id': leg, 'name': 'hold_support'}
    if leave_ts is not None:
        params['leave_ts'] = leave_ts
    return env.app.test_client().post(url or f'/api/queues/hold-status?call_sid={SID}', headers=headers,
                                      json={'event_type': 'calling.call.queue', 'params': params})


def _relative(url):
    """The path + query SignalWire would POST to (credentials stripped)."""
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return f'{parts.path}?{parts.query}'


@pytest.fixture()
def holding(offer_app, webhook_auth):
    """The offered caller, holding while Dana's banner rings: their hold
    document waits in SignalWire's queue."""
    from app.api.queues import queues_bp
    offer_app.app.register_blueprint(queues_bp, url_prefix='/api/queues')
    _offer(offer_app)
    offer_app.tasks.clear()
    doc = _hold_doc(offer_app)
    return SimpleNamespace(env=offer_app, auth=webhook_auth, doc=doc, wait=_verb(doc, 'enter_queue'))


def _later(monkeypatch, seconds):
    """The leg's next fetch comes ``seconds`` after the segment's."""
    real = time.time
    monkeypatch.setattr(time, 'time', lambda: real() + seconds)


def test_the_hold_segment_waits_in_signalwires_queue(holding):
    from app.services import caller_presence
    wait = holding.wait
    assert wait['queue_name'] == 'hold_support'
    assert wait['wait_url'] == 'https://host.example/api/queues/hold-music'
    # Its status URL names the fetch that served it.
    seen = caller_presence.seen(SID)
    assert f'call_sid={SID}' in wait['status_url'] and f"t={seen['at']:.6f}" in wait['status_url']
    assert '/api/queues/support/hold' in _verb(holding.doc, 'transfer')['dest']


def test_hold_events_need_the_webhook_credentials(holding):
    assert _hold_event(holding.env, {}, 'leave', url=_relative(holding.wait['status_url'])).status_code == 401


def test_a_caller_who_hangs_up_on_hold_is_closed(holding):
    """The leave, and no fetch since the one that served the segment."""
    env = holding.env
    resp = _hold_event(env, holding.auth, 'leave', url=_relative(holding.wait['status_url']))
    assert resp.status_code == 200
    _run_tasks(env)
    call = Call.query.get(env.call.id)
    assert call.status == 'ended' and call.hangup_direction == 'caller'
    assert env.hangups == [SID]
    # Dana's banner comes down: she is not left to answer a caller who's gone.
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'ended'},
            str(env.dana.id)) in env.emits


def test_a_segment_that_ran_out_is_not_taken_for_a_hangup(holding, monkeypatch):
    """wait_time ran out: the leave, then the leg's fetch of its next
    cycle (which may even arrive first)."""
    env = holding.env
    status_url = _relative(holding.wait['status_url'])
    _later(monkeypatch, 20)
    _hold_doc(env, cycle=4)
    env.tasks.clear()
    assert _hold_event(env, holding.auth, 'leave', url=status_url).status_code == 200
    _run_tasks(env)
    assert Call.query.get(env.call.id).status == 'assigned'
    assert env.hangups == []


def test_a_caller_the_answer_moved_is_not_taken_for_a_hangup(holding, monkeypatch):
    """The Answer moves the caller out of the queue (calling.transfer): the
    leave, then the leg's fetch of the join document."""
    from app.services.queue_dispatch import join_document_swml
    env = holding.env
    assert _hold_event(env, holding.auth, 'leave', url=_relative(holding.wait['status_url'])).status_code == 200
    _later(monkeypatch, 1)
    join_document_swml(SID, 'https://host.example')
    _run_tasks(env)
    assert Call.query.get(env.call.id).status == 'assigned'
    assert env.hangups == []


def test_only_a_leave_starts_the_check(holding):
    env = holding.env
    for status in ('enqueue', 'dequeue'):
        assert _hold_event(env, holding.auth, status, url=_relative(holding.wait['status_url'])).status_code == 200
    assert env.tasks == []


def test_another_legs_event_is_ignored(holding):
    env = holding.env
    resp = _hold_event(env, holding.auth, 'leave', url=_relative(holding.wait['status_url']), leg='other-leg')
    assert resp.get_json()['ignored'] == 'leg_mismatch'
    assert env.tasks == []


def test_without_the_segments_fetch_a_fetch_near_the_leave_counts(holding):
    """No ``t`` on the URL (presence couldn't record the fetch): as for a
    conference, a fetch near the leave is the leg moving on."""
    env = holding.env
    left = time.time()
    _seen_at(env, 'hold', 1)
    assert _hold_event(env, holding.auth, 'leave', leave_ts=int(left * 1e6)).status_code == 200
    _run_tasks(env)
    assert Call.query.get(env.call.id).status == 'assigned'
    _seen_at(env, 'hold', 60)
    assert _hold_event(env, holding.auth, 'leave', leave_ts=int(left * 1e6)).status_code == 200
    _run_tasks(env)
    assert Call.query.get(env.call.id).status == 'ended'


def test_a_caller_hearing_the_callback_promise_is_left_to_its_teardown(holding):
    """The release plays the goodbye from the document after the segment; its
    own teardown closes the call once it has played, not this check."""
    from app.services.queue_dispatch import END_REASON_CALLBACK_SCHEDULED
    env = holding.env
    call = Call.query.get(env.call.id)
    call.end_reason = END_REASON_CALLBACK_SCHEDULED
    db.session.commit()
    assert _hold_event(env, holding.auth, 'leave', url=_relative(holding.wait['status_url'])).status_code == 200
    env.redis.delete(f'call_seen:{SID}')
    _run_tasks(env)
    assert env.hangups == []


def test_a_queue_that_will_not_hold_the_caller_falls_back_to_played_music(holding):
    """enter_queue that can't hold the caller returns at once: the segment's
    own fetch comes back far too early. From then on, plain music, or the
    leg would fetch as fast as SignalWire can make requests."""
    env = holding.env
    doc = _hold_doc(env, cycle=4)                      # the segment ending early
    assert _verb(doc, 'enter_queue') is None
    assert 'hold-music' in str(_verb(doc, 'play'))
    doc = _hold_doc(env, cycle=5)                      # and stays off
    assert _verb(doc, 'enter_queue') is None


def test_a_segment_that_held_the_caller_keeps_the_queue(holding, monkeypatch):
    import app.services.queue_dispatch as queue_dispatch
    env = holding.env
    _later(monkeypatch, queue_dispatch.HOLD_MUSIC_SECONDS)
    doc = _hold_doc(env, cycle=4)
    assert _verb(doc, 'enter_queue') is not None


# -- the call's end, as live transcription reports it -------------------------------
#
# The queue starts live transcription on the caller's leg; its last event
# carries channel_data.call_end_date (0 while the call is live). That is the
# one report of a hangup during an announcement or the greeting, which play
# outside the queue.

def _transcription_end(env, headers, *, ended=True, leg=SID):
    from app.api.webhooks import webhooks_bp
    if 'webhooks' not in env.app.blueprints:
        env.app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    channel = {'content_disposition': 'transcribe.conversation_log', 'call_id': leg,
               'call_start_date': 1793075206447969, 'call_end_date': 1793075377256976 if ended else 0}
    return env.app.test_client().post('/api/webhooks/transcription', headers=headers, json={
        'call_info': {'call_id': leg, 'content_disposition': 'post_data'},
        'channel_data': channel,
        'conversation_log': [{'role': 'local-caller', 'content': 'You are number one in the queue.'}],
    })


def _parked(env, status='waiting'):
    call = Call.query.get(env.call.id)
    call.status = status
    if status == 'waiting':
        call.assigned_agent_id = None
    db.session.commit()
    return call


def test_a_parked_caller_whose_call_ended_is_closed(offer_app, webhook_auth):
    _parked(offer_app)
    assert _transcription_end(offer_app, webhook_auth).status_code == 200
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'ended' and call.hangup_direction == 'caller'
    assert offer_app.hangups == [SID]


def test_an_offered_caller_whose_call_ended_is_closed_and_the_banner_withdrawn(offer_app, webhook_auth):
    _offer(offer_app)
    assert _transcription_end(offer_app, webhook_auth).status_code == 200
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'ended'
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'ended'},
            str(offer_app.dana.id)) in offer_app.emits


def test_a_live_transcription_event_closes_nothing(offer_app, webhook_auth):
    _parked(offer_app)
    assert _transcription_end(offer_app, webhook_auth, ended=False).status_code == 200
    assert Call.query.get(offer_app.call.id).status == 'waiting'


def test_the_call_end_leaves_a_conversation_to_the_conference(offer_app, webhook_auth):
    _parked(offer_app, status='active')
    assert _transcription_end(offer_app, webhook_auth).status_code == 200
    assert Call.query.get(offer_app.call.id).status == 'active'
    assert offer_app.hangups == []


def test_a_line_we_released_is_not_taken_for_the_caller_hanging_up(offer_app, webhook_auth):
    """The hold release plays its goodbye, then hangs up; its teardown closes
    the call."""
    from app.services import caller_presence
    _parked(offer_app)
    caller_presence.note_released(SID)
    assert _transcription_end(offer_app, webhook_auth).status_code == 200
    assert Call.query.get(offer_app.call.id).status == 'waiting'


# -- the sweeps -----------------------------------------------------------------

def test_the_watchdog_closes_a_caller_who_stopped_holding(offer_app):
    from app.services import call_watchdog
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    _seen_at(offer_app, 'hold', 200)
    assert call_watchdog._scan_once(offer_app.app) == 1
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'ended' and call.hangup_direction == 'caller'


def test_the_watchdog_leaves_a_caller_who_is_holding(offer_app):
    from app.services import call_watchdog
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    _seen_at(offer_app, 'hold', 10)
    assert call_watchdog._scan_once(offer_app.app) == 0
    assert Call.query.get(offer_app.call.id).status == 'waiting'


def _returned_on_a_long_call(env, stay_entered_ago=None):
    """A call 40 minutes old, back in the queue: last seen joining the
    conference half an hour ago, so no heartbeat."""
    from datetime import datetime, timedelta
    from app.models.queue_attempt import QueueAttempt
    call = Call.query.get(env.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    call.created_at = datetime.utcnow() - timedelta(minutes=40)
    if stay_entered_ago is not None:
        entered = datetime.utcnow() - timedelta(seconds=stay_entered_ago)
        db.session.add(QueueAttempt(workspace_id=call.workspace_id, call_id=call.id, queue_slug='support',
                                    attempt_number=1, entered_at=entered, service_started_at=entered))
    db.session.commit()
    _seen_at(env, 'conference', 1800)


def test_a_caller_just_returned_to_the_queue_on_a_long_call_is_left(offer_app):
    # The sweep lands between Return to queue and the caller's first fetch
    # back from the conference.
    from app.services import call_watchdog
    _returned_on_a_long_call(offer_app, stay_entered_ago=3)
    assert call_watchdog._scan_once(offer_app.app) == 0
    assert Call.query.get(offer_app.call.id).status == 'waiting'


def test_a_queue_stay_past_the_cap_is_still_reaped(offer_app):
    from app.services import call_watchdog
    _returned_on_a_long_call(offer_app, stay_entered_ago=2200)
    assert call_watchdog._scan_once(offer_app.app) == 1


def test_a_waiting_call_with_no_queue_stay_ages_from_its_creation(offer_app):
    from app.services import call_watchdog
    _returned_on_a_long_call(offer_app)
    assert call_watchdog._scan_once(offer_app.app) == 1


def test_a_failed_answer_stops_the_translation_its_join_started(offer_app):
    # The caller was brought into the conference and translation started for
    # the agent who answered; that agent's line never joined. Moved back to
    # hold, the translation stops instead of running on into the next call.
    from app.services.queue_dispatch import requeue_declined_offer
    import app.services.signalwire_api as signalwire_api
    stopped = []
    signalwire_api.get_signalwire_api().stop_live_translate = lambda sid: stopped.append(sid) or {}
    offer_app.redis.set(f'translate:{offer_app.call.id}', '1')
    _seen_at(offer_app, 'conference', 5)

    assert requeue_declined_offer(offer_app.call, offer_app.dana.id)

    assert offer_app.moves and offer_app.moves[-1][0] == SID     # back to hold
    assert stopped == [SID]
    assert offer_app.redis.get(f'translate:{offer_app.call.id}') is None


def test_dispatch_never_offers_a_caller_who_stopped_holding(offer_app, monkeypatch):
    """A gone caller at the head of the queue is not the next one offered:
    dispatch closes them and offers nobody."""
    from app.services.queue_service import QueueService
    import app.services.queue_dispatch as queue_dispatch
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    _seen_at(offer_app, 'hold', 200)
    redis = offer_app.redis
    qs = QueueService(redis, workspace_id=call.workspace_id)
    agents_key = qs._ws_agents_key('support', offer_app.kim.workspace_id)
    queue_key = qs._ws_queue_key('support', offer_app.kim.workspace_id)
    monkeypatch.setattr(redis, 'scan_iter', lambda _pattern: [agents_key], raising=False)
    monkeypatch.setattr(redis, 'sismember', lambda _key, _member: True, raising=False)
    monkeypatch.setattr(redis, 'zrange', lambda key, _a, _b: [json.dumps({'call_id': SID})] if key == queue_key else [],
                        raising=False)
    monkeypatch.setattr(QueueService, 'remove_call_from_all_queues', lambda self, sid: None)
    offered = []
    monkeypatch.setattr(queue_dispatch, 'emit_call_assignment_to_agent', lambda **kw: offered.append(kw) or True)

    qs._push_dispatch_waiting_call(str(offer_app.kim.id))

    assert offered == []
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'ended' and call.assigned_agent_id is None and call.hangup_direction == 'caller'


def test_a_caller_who_hangs_up_during_the_entry_greeting_is_not_left_waiting(offer_app, monkeypatch):
    """The entry greeting plays before the caller's first hold segment, so a
    hangup there reports nothing, and a caller never seen in hold would never
    be taken for gone: 'waiting', offered to agents, until the watchdog's
    35-minute age cap. So the entry document's fetch counts as the leg's
    too."""
    from app.services import caller_presence, queue_dispatch
    from app.services.queue_service import QueueService
    monkeypatch.setattr(QueueService, 'get_available_agents', lambda self, slug: [])
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    queue_dispatch.enqueue_and_build_swml(call=call, queue_slug='support', context={},
                                          base_url='https://host.example')
    assert caller_presence.seen(SID)['where'] == 'hold'
    later = time.time() + caller_presence.HOLD_SILENCE_SECONDS + 1
    assert caller_presence.silent_in_hold(call, now=later)


def test_a_taken_call_joins_on_the_next_hold_fetch_even_if_the_move_failed(offer_app, monkeypatch):
    """Take (from the queue list) rings nothing, so there's no offer for the
    Answer to mark; the Answer stands as its own, or a caller whose move
    didn't land would hold on music while the agent sat in the conference."""
    from app.services.call_offers import offer_answered
    from app.services.queue_dispatch import hold_cycle_swml
    import app.services.signalwire_api as signalwire_api

    def failing_move(sid, dest):
        raise RuntimeError('REST down')
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api',
                        lambda: type('API', (), {'transfer_call': staticmethod(failing_move)})())
    _seen_at(offer_app, 'hold', 5)
    assert not offer_answered(offer_app.call)
    assert offer_app.join(offer_app.dana).status_code == 200          # no _offer(): a Take
    assert offer_answered(Call.query.get(offer_app.call.id))
    doc = hold_cycle_swml(SID, 'support', 4, 'https://host.example')
    assert _verb(doc, 'join_conference')['name'] == CONF


def test_the_callers_join_does_not_make_the_call_active(offer_app, webhook_auth):
    """The Answer moves the caller in before the agent's own line connects.
    Made active by the caller's join, an agent whose dial failed left the
    caller alone in the conference: the offer only re-queues 'assigned'
    calls. The agent's connection makes it active."""
    from app.models import Conference
    Conference.create_interaction_conference(SID, queue_id='support', agent_user_id=offer_app.dana.id)
    db.session.commit()
    assert _event(offer_app, webhook_auth, 'participant-join', SID).status_code == 200
    from app.models import ConferenceParticipant
    assert ConferenceParticipant.get_active_by_call_sid(SID) is not None     # the join was handled
    call = Call.query.get(offer_app.call.id)
    assert call.status == 'assigned' and call.answered_at is None


def test_a_leave_check_that_cannot_read_presence_leaves_the_call_alone(offer_app, webhook_auth, monkeypatch):
    from app.services import caller_presence
    call = Call.query.get(offer_app.call.id)
    call.status = 'active'
    db.session.commit()
    assert _event(offer_app, webhook_auth, 'participant-leave', SID).status_code == 200

    def unreadable(_sid):
        raise ConnectionError('redis down')
    monkeypatch.setattr(caller_presence, '_read_seen', unreadable)
    _run_tasks(offer_app)
    assert Call.query.get(offer_app.call.id).status == 'active'
    assert offer_app.hangups == []


def test_a_worker_takes_over_the_watchdog_when_the_old_owners_lock_lapses(offer_app):
    """A restart inside the old process's lock TTL finds the lock taken at
    boot. The new worker keeps trying, or there would be no watchdog at all
    and a caller who hung up on hold would stay open."""
    from app.services import call_watchdog
    redis = offer_app.redis
    redis.set(call_watchdog._WATCHDOG_LOCK_KEY, 'the-old-process')     # still held
    assert not call_watchdog._holds_or_acquires_lock(redis)
    redis.delete(call_watchdog._WATCHDOG_LOCK_KEY)                     # its TTL ran out
    assert call_watchdog._holds_or_acquires_lock(redis)
    assert call_watchdog._holds_or_acquires_lock(redis)                # and keeps it
    assert redis.get(call_watchdog._WATCHDOG_LOCK_KEY) == call_watchdog._WATCHDOG_OWNER


def test_an_agent_rung_on_arrival_holds_the_assignment_in_the_database(offer_app, monkeypatch):
    """An extra that fails after the claim does not roll the claim back, or
    the agent would be marked busy and rung for a call the database did not
    give them."""
    from app.services import call_language, queue_dispatch
    from app.services.queue_service import QueueService
    kim = offer_app.kim
    if not kim.signalwire_address:
        kim.signalwire_address = '/private/kim'
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    monkeypatch.setattr(QueueService, 'get_available_agents', lambda self, slug: [str(kim.id)])
    monkeypatch.setattr(QueueService, 'select_agent', lambda self, **kw: str(kim.id))
    monkeypatch.setattr(QueueService, 'reserve_agent', lambda self, agent, sid: True)
    monkeypatch.setattr(QueueService, 'set_agent_status', lambda self, *a, **k: None)
    monkeypatch.setattr(QueueService, 'remove_call_from_all_queues', lambda self, sid: None)

    def boom(*_a, **_k):
        raise RuntimeError('extra failed')
    monkeypatch.setattr(call_language, 'flag_translation_if_mismatched', boom)
    rung = []
    monkeypatch.setattr(queue_dispatch, 'emit_call_assignment_to_agent',
                        lambda **kw: rung.append(kw['agent'].id) or True)

    queue_dispatch.enqueue_and_build_swml(call=call, queue_slug='support', context={},
                                          base_url='https://host.example')

    db.session.rollback()
    db.session.expire_all()
    row = Call.query.get(offer_app.call.id)
    assert rung == [kim.id]
    assert (row.status, row.assigned_agent_id) == ('assigned', kim.id)


def test_an_agent_is_not_rung_for_a_caller_who_hung_up_during_dispatch(offer_app, monkeypatch):
    """The claim is committed before the last steps of dispatch, so a
    teardown can land in between: the call is ended and the agent released.
    Ringing them then would leave them busy on a call that is over."""
    from app.services import call_language, queue_dispatch
    from app.services.queue_service import QueueService
    kim = offer_app.kim
    if not kim.signalwire_address:
        kim.signalwire_address = '/private/kim'
    call = Call.query.get(offer_app.call.id)
    call.status, call.assigned_agent_id = 'waiting', None
    db.session.commit()
    busy = []
    monkeypatch.setattr(QueueService, 'get_available_agents', lambda self, slug: [str(kim.id)])
    monkeypatch.setattr(QueueService, 'select_agent', lambda self, **kw: str(kim.id))
    monkeypatch.setattr(QueueService, 'reserve_agent', lambda self, agent, sid: True)
    monkeypatch.setattr(QueueService, 'set_agent_status', lambda self, *a, **k: busy.append(a))
    monkeypatch.setattr(QueueService, 'remove_call_from_all_queues', lambda self, sid: None)

    def caller_hangs_up(row, _agent):
        row.status, row.assigned_agent_id = 'ended', None
    monkeypatch.setattr(call_language, 'flag_translation_if_mismatched', caller_hangs_up)
    rung = []
    monkeypatch.setattr(queue_dispatch, 'emit_call_assignment_to_agent',
                        lambda **kw: rung.append(kw['agent'].id) or True)

    queue_dispatch.enqueue_and_build_swml(call=call, queue_slug='support', context={},
                                          base_url='https://host.example')

    assert rung == [] and busy == []

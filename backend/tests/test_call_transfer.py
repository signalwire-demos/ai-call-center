"""Blind transfer to a named agent.

The interaction conference ends when the handling agent leaves, and the
caller's SWML then fetches /after-conference, which rejoins a caller whose
call is assigned to an agent. A transfer is therefore: reserve the target,
claim the call for them, the transferring agent hangs up, and when the
caller's after-conference fetch shows that conference is over, offer it.
Between the two the call is assigned with nobody on it; a marker keeps the
conference webhook, the survival check and the browser's end-of-leg write
from reading that as the call ending. A line that never hangs up hands the
call back; an offer nobody answers goes back to the queue.
"""
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import Flask

from app import db
from app.models import Call, CallLeg, HandlingSegment, User, Workspace
from app.utils.jwt_utils import generate_tokens

from test_coach_sidecar import FakeRedis


class XferRedis(FakeRedis):
    """Adds the agent-status surface and the reservation script."""

    def setex(self, key, ttl, value):
        self.set(key, value, ex=ttl)

    def exists(self, key):
        return 1 if self.get(key) is not None else 0

    def sadd(self, *_a):
        pass

    def srem(self, *_a):
        pass

    def eval(self, script, numkeys, *args):
        from app.services.queue_service import QueueService
        from app.api import calls as calls_api
        if script == calls_api._RELEASE_TAKE:
            key, token = args
            if self.get(key) == token:
                self.delete(key)
                return 1
            return 0
        if script in (QueueService._RESERVE_LUA, QueueService._UNRESERVE_LUA):
            key, call_sid, stamp = args
            raw = self.get(key)
            data = json.loads(raw) if raw else None
            if script == QueueService._RESERVE_LUA:
                if not isinstance(data, dict) or data.get('status') != 'available':
                    return 0
                data.update(status='busy', current_call_id=call_sid, last_status_change=stamp)
            else:
                if (not isinstance(data, dict) or data.get('status') != 'busy'
                        or data.get('current_call_id') != call_sid):
                    return 0
                data.update(status='available', current_call_id=None, last_status_change=stamp)
            self.set(key, json.dumps(data))
            return 1
        return super().eval(script, numkeys, *args)


@pytest.fixture()
def xfer_app(monkeypatch):
    redis = XferRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    import app.api.call_control as call_control
    monkeypatch.setattr(call_control, 'get_redis_client', lambda: redis)

    stops = []

    class FakeAPI:
        def stop_play(self, call_id, control_id):
            stops.append(control_id)
            return {}

    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: FakeAPI())
    offers = []
    import app.services.queue_dispatch as queue_dispatch
    monkeypatch.setattr(queue_dispatch, 'emit_call_assignment_to_agent', lambda **kw: offers.append(kw) or True)
    events = []
    monkeypatch.setattr(call_control, 'emit_call_event',
                        lambda call_id, event_type, data, call_sid=None: events.append((event_type, data)))
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(cc_sio, 'emit_call_update', lambda *a, **k: None)
    import app as app_pkg
    emits = []
    monkeypatch.setattr(app_pkg.socketio, 'emit', lambda event, data=None, **k: emits.append((event, data, k.get('room'))))
    # Background tasks are collected and run by the test.
    tasks = []
    monkeypatch.setattr(app_pkg.socketio, 'start_background_task', lambda fn, *a: tasks.append((fn, a)))
    monkeypatch.setattr(app_pkg.socketio, 'sleep', lambda _s: None)
    enqueued = []
    from app.services.queue_service import QueueService
    monkeypatch.setattr(QueueService, 'enqueue_call', lambda self, **kw: enqueued.append(kw))

    from app.api import calls_bp
    from app.api.call_control import call_control_bp
    from flask_jwt_extended import JWTManager
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='transfer-test-secret-32-bytes-long!', JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1), SECRET_KEY='transfer-test-secret', TESTING=True,
    )
    app.config['JWT_VERIFY_SUB'] = False
    JWTManager(app)
    db.init_app(app)
    app.register_blueprint(call_control_bp, url_prefix='/api/call-control')
    app.register_blueprint(calls_bp, url_prefix='/api/calls')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Transfer WS')
        elsewhere = Workspace(name='Other WS')
        db.session.add_all([ws, elsewhere])
        db.session.flush()

        def person(name, role='agent', workspace=ws, address=True):
            user = User(workspace_id=workspace.id, email=f'{name.lower()}@example.test', password_hash='x',
                        name=name, role=role, signalwire_address=f'/private/{name.lower()}' if address else None)
            db.session.add(user)
            return user

        dana, kim, lee, sam = person('Dana'), person('Kim'), person('Lee', address=False), person('Sam', role='admin')
        outsider = person('Ola', workspace=elsewhere)
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=dana.id, assigned_agent_id=dana.id, signalwire_call_sid='caller-leg-1',
                    destination='+15555550200', destination_type='phone', direction='inbound',
                    handler_type='human', status='active', conference_name='interaction-caller-leg-1',
                    queue_id='support')
        db.session.add(call)
        db.session.flush()
        db.session.add(CallLeg(call_id=call.id, leg_type='human_agent', leg_number=1, user_id=dana.id,
                               status='active', conference_name=call.conference_name))
        db.session.add(HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='human',
                                       agent_id=dana.id, started_at=datetime.utcnow() - timedelta(minutes=3)))
        db.session.commit()
        for user in (kim, lee, outsider):
            redis.set(f'agent:{user.id}', json.dumps({'status': 'available'}))
        client = app.test_client()

        def as_user(user):
            return {'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"}

        def transfer(to, by=None, note=None):
            return client.post(f'/api/call-control/{call.id}/transfer', json={'agent_id': to.id, 'note': note},
                               headers=as_user(by or dana))

        def run(name):
            for fn, args in [t for t in tasks if t[0].__name__ == name]:
                tasks.remove((fn, args))
                fn(*args)
            # The task ran in its own app context (its own session).
            db.session.expire_all()

        def caller_checks_in():
            from app.services.queue_dispatch import after_conference_swml
            return after_conference_swml('caller-leg-1', 'https://host.example')

        def status_of(user):
            return json.loads(redis.get(f'agent:{user.id}') or '{}').get('status')

        yield SimpleNamespace(client=client, call=call, dana=dana, kim=kim, lee=lee, sam=sam, outsider=outsider,
                              as_user=as_user, transfer=transfer, redis=redis, offers=offers, events=events,
                              stops=stops, emits=emits, tasks=tasks, run=run, enqueued=enqueued,
                              caller_checks_in=caller_checks_in, status_of=status_of)
        db.session.remove()
        db.drop_all()


def test_the_call_goes_to_the_named_agent_and_the_transferrer_hangs_up(xfer_app):
    resp = xfer_app.transfer(xfer_app.kim, note='Wants the refund status for order 4411')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['frontend_action'] == 'sdk_hangup' and body['to']['name'] == 'Kim'
    call = Call.query.get(xfer_app.call.id)
    assert call.status == 'assigned' and call.assigned_agent_id == xfer_app.kim.id
    assert xfer_app.status_of(xfer_app.kim) == 'busy'       # reserved
    # Not offered yet: Dana's line may still be open, and a quick Accept
    # would join the conference just before it ends under Kim.
    assert xfer_app.offers == []
    xfer_app.caller_checks_in()
    [offer] = xfer_app.offers
    assert offer['agent'].id == xfer_app.kim.id and offer['conference_name'] == 'interaction-caller-leg-1'
    assert offer['transfer'] == {'from': {'id': xfer_app.dana.id, 'name': 'Dana'},
                                 'note': 'Wants the refund status for order 4411'}
    assert CallLeg.query.filter_by(user_id=xfer_app.dana.id).one().transition_reason == 'transferred'
    # Dana's talk time ends here; Kim's starts when they join.
    [segment] = HandlingSegment.query.all()
    assert segment.ended_at is not None and segment.end_reason == 'transferred'
    assert xfer_app.events[-1] == ('transfer', {'action': 'transfer', 'from': 'Dana', 'to': 'Kim',
                                                'note': 'Wants the refund status for order 4411'})


def test_between_agents_the_call_reads_as_a_transfer_not_an_abandon(xfer_app):
    from app.services.call_transfer import transfer_pending
    assert not transfer_pending(xfer_app.call)
    xfer_app.transfer(xfer_app.kim)
    call = Call.query.get(xfer_app.call.id)
    assert transfer_pending(call)
    call.status = 'active'          # Kim answered
    assert not transfer_pending(call)


def test_the_transferrers_end_of_leg_write_does_not_end_the_call(xfer_app):
    # An admin passes the ownership check on any call: their browser's
    # 'ended' after handing the call on must not end the caller's call.
    call = xfer_app.call
    call.assigned_agent_id = xfer_app.sam.id
    CallLeg.query.filter_by(call_id=call.id).one().user_id = xfer_app.sam.id
    db.session.commit()
    assert xfer_app.transfer(xfer_app.kim, by=xfer_app.sam).status_code == 200
    resp = xfer_app.client.put(f'/api/calls/{call.id}/status', json={'status': 'ended'},
                               headers=xfer_app.as_user(xfer_app.sam))
    assert resp.status_code == 200 and resp.get_json()['ignored'] is True
    assert Call.query.get(call.id).status == 'assigned'


def test_the_handlers_end_button_ends_the_call_not_their_softphone(xfer_app, monkeypatch):
    # A queue-dispatched call's softphone 'ended' is only the agent's leg (a
    # dropped line re-queues the caller); End is what ends the call, and it
    # records that it was on purpose before hanging the caller up.
    resp = xfer_app.client.put(f'/api/calls/{xfer_app.call.id}/status', json={'status': 'ended'},
                               headers=xfer_app.as_user(xfer_app.dana))
    assert resp.status_code == 200 and resp.get_json()['ignored'] is True
    assert Call.query.get(xfer_app.call.id).status == 'active'

    ended = []
    import app.api.calls as calls_api
    monkeypatch.setattr(calls_api, 'get_signalwire_api',
                        lambda: SimpleNamespace(end_call=lambda sid: ended.append(sid) or {}))
    resp = xfer_app.client.post(f'/api/calls/{xfer_app.call.id}/end', headers=xfer_app.as_user(xfer_app.dana))
    assert resp.status_code == 200
    assert ended == ['caller-leg-1']
    assert xfer_app.redis.get('call_end_intent:caller-leg-1') == '1'
    assert Call.query.get(xfer_app.call.id).status in Call.TERMINAL_STATUSES


def test_answering_takes_the_banner_down_in_the_agents_other_tabs(xfer_app):
    call = xfer_app.call
    call.status = 'assigned'
    db.session.commit()
    resp = xfer_app.client.put(f'/api/calls/{call.id}/status', json={'status': 'active'},
                               headers=xfer_app.as_user(xfer_app.dana))
    assert resp.status_code == 200
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'answered'},
            str(xfer_app.dana.id)) in xfer_app.emits
    # Active once their line joins the conference, not on the browser's word:
    # a line lost during the pre-join summary would otherwise stay marked
    # active, past the offer's expiry that puts the caller back in line.
    assert Call.query.get(call.id).status == 'assigned'
    # Its briefing gets time on the offer's clock.
    from app.services.call_offers import _connected_key, _current_key
    offer_id = xfer_app.redis.get(_current_key(call.signalwire_call_sid, xfer_app.dana.id))
    assert xfer_app.redis.get(_connected_key(offer_id)) == '1'


def test_only_someone_who_can_take_it_now(xfer_app):
    xfer_app.redis.set(f'agent:{xfer_app.kim.id}', json.dumps({'status': 'busy'}))
    assert xfer_app.transfer(xfer_app.kim).status_code == 409          # busy
    assert xfer_app.transfer(xfer_app.lee).status_code == 409          # no phone
    assert xfer_app.transfer(xfer_app.dana).status_code == 400         # themselves
    assert xfer_app.transfer(xfer_app.outsider).status_code == 400     # another workspace
    assert xfer_app.offers == []
    assert Call.query.get(xfer_app.call.id).assigned_agent_id == xfer_app.dana.id


def test_only_the_agent_on_the_call_transfers_it(xfer_app):
    assert xfer_app.transfer(xfer_app.kim, by=xfer_app.sam).status_code == 403
    assert xfer_app.offers == []


def test_a_call_with_no_queue_to_fall_back_on_is_not_transferred(xfer_app):
    xfer_app.call.queue_id = None
    db.session.commit()
    assert xfer_app.transfer(xfer_app.kim).status_code == 400


def test_a_transfer_refused_leaves_the_held_caller_on_hold(xfer_app):
    # Kim is being rung for someone's backup, so the reservation refuses her.
    # The music keeps playing: stopped first, it would leave the caller in
    # silence while the agent's page still said On hold.
    xfer_app.redis.set(f'call_hold:{xfer_app.call.id}', json.dumps({'control_id': 'hold-abc', 'by_user_id': 1}))
    from app.services.call_offers import _ringing_key
    xfer_app.redis.set(_ringing_key(xfer_app.kim.id), 'another-call')

    assert xfer_app.transfer(xfer_app.kim).status_code == 409

    assert xfer_app.stops == []
    assert xfer_app.redis.get(f'call_hold:{xfer_app.call.id}') is not None


def test_someone_being_rung_is_not_listed_as_able_to_take_it(xfer_app):
    from app.services.call_offers import _ringing_key
    xfer_app.redis.set(_ringing_key(xfer_app.kim.id), 'another-call')
    agents = xfer_app.client.get(f'/api/call-control/{xfer_app.call.id}/transfer-targets',
                                 headers=xfer_app.as_user(xfer_app.dana)).get_json()['agents']
    assert ('Kim', False) in [(a['name'], a['available']) for a in agents]


def _says_active(xfer_app, user):
    return xfer_app.client.put(f'/api/calls/{xfer_app.call.id}/status', json={'status': 'active'},
                               headers=xfer_app.as_user(user))


def test_a_supervisor_joining_does_not_mark_a_transferred_call_active(xfer_app):
    # A backup or escalation ring accepted after Dana transferred the call
    # to Kim: the joiner's page says 'active', though Kim hasn't answered.
    assert xfer_app.transfer(xfer_app.kim).status_code == 200

    assert _says_active(xfer_app, xfer_app.sam).get_json().get('ignored') is True
    assert Call.query.get(xfer_app.call.id).status == 'assigned'


def test_the_assigned_agents_answer_leaves_active_to_the_join(xfer_app):
    assert xfer_app.transfer(xfer_app.kim).status_code == 200

    assert _says_active(xfer_app, xfer_app.kim).status_code == 200
    assert Call.query.get(xfer_app.call.id).status == 'assigned'
    assert ('call_assignment_withdrawn', {'call_db_id': xfer_app.call.id, 'reason': 'answered'},
            str(xfer_app.kim.id)) in xfer_app.emits


def test_a_language_change_whose_start_fails_leaves_no_pair_on_record(xfer_app, monkeypatch):
    # The running pair is stopped, then the new one refuses to start: the
    # old pair must not stay on record as translating while nothing does.
    import app.api.call_control as call_control

    class Translator:
        def stop_live_translate(self, sid):
            return {}

        def translate_in_place_of_transcription(self, sid, from_lang, to_lang, webhook,
                                                restore_lang=None):
            raise RuntimeError('unsupported language pair')

    monkeypatch.setattr(call_control, 'get_signalwire_api', lambda: Translator())
    xfer_app.redis.set(f'translate:{xfer_app.call.id}', json.dumps({'from_lang': 'es-ES', 'to_lang': 'en-US'}))

    resp = xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/translate/start',
                                json={'from_lang': 'xx-XX', 'to_lang': 'en-US'},
                                headers=xfer_app.as_user(xfer_app.dana))

    assert resp.status_code >= 500
    assert xfer_app.redis.get(f'translate:{xfer_app.call.id}') is None
    assert ('translate', {'action': 'stopped', 'reason': 'restart'}) in xfer_app.events


@pytest.mark.parametrize('handler, status', [('ai', 'ai_active'), (None, 'waiting')])
def test_a_line_that_never_took_the_call_does_not_end_it(xfer_app, handler, status):
    # Sam sent an outbound AI call, then a takeover of it was refused (or it
    # went to a queue): his line's end says 'ended', and being the call's
    # sender is not enough to be believed.
    call = Call(workspace_id=xfer_app.call.workspace_id, user_id=xfer_app.sam.id,
                signalwire_call_sid='outbound-ai-leg', destination='+15555550300', destination_type='phone',
                direction='outbound', handler_type=handler, status=status, queue_id='support')
    db.session.add(call)
    db.session.commit()

    resp = xfer_app.client.put(f'/api/calls/{call.id}/status', json={'status': 'ended'},
                               headers=xfer_app.as_user(xfer_app.sam))

    assert resp.get_json().get('ignored') is True
    assert Call.query.get(call.id).status == status


def test_a_held_caller_is_taken_off_hold_first(xfer_app):
    xfer_app.redis.set(f'call_hold:{xfer_app.call.id}', json.dumps({'control_id': 'hold-abc', 'by_user_id': 1}))
    assert xfer_app.transfer(xfer_app.kim).status_code == 200
    assert xfer_app.stops == ['hold-abc']
    assert xfer_app.redis.get(f'call_hold:{xfer_app.call.id}') is None


def test_the_picker_lists_who_can_take_it_now_first(xfer_app):
    resp = xfer_app.client.get(f'/api/call-control/{xfer_app.call.id}/transfer-targets',
                               headers=xfer_app.as_user(xfer_app.dana))
    assert resp.status_code == 200
    agents = resp.get_json()['agents']
    assert [(a['name'], a['available']) for a in agents] == [('Kim', True), ('Lee', False), ('Sam', False)]
    assert resp.get_json()['current_queue'] == 'support'


def _available_for_hours(xfer_app, user):
    # Their status record expired (8 h with no change); the pool kept them,
    # and presence and routing read that as Available.
    xfer_app.redis.delete(f'agent:{user.id}')
    xfer_app.redis.sismember = lambda key, member: key == 'agents:available' and member == str(user.id)


def test_an_agent_available_for_hours_is_listed_as_available(xfer_app):
    _available_for_hours(xfer_app, xfer_app.kim)
    agents = xfer_app.client.get(f'/api/call-control/{xfer_app.call.id}/transfer-targets',
                                 headers=xfer_app.as_user(xfer_app.dana)).get_json()['agents']
    assert ('Kim', 'available', True) in [(a['name'], a['status'], a['available']) for a in agents]


def test_an_agent_available_for_hours_can_be_transferred_to(xfer_app):
    _available_for_hours(xfer_app, xfer_app.kim)
    assert xfer_app.transfer(xfer_app.kim).status_code == 200


def _offered_to(xfer_app, user):
    xfer_app.call.status, xfer_app.call.assigned_agent_id = 'assigned', user.id
    db.session.commit()
    xfer_app.redis.set(f'agent:{user.id}', json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))


def _decline(xfer_app, user, call_id=None):
    return xfer_app.client.post(f'/api/calls/{call_id or xfer_app.call.id}/decline',
                                headers=xfer_app.as_user(user))


def test_declining_over_http_puts_the_caller_back_in_line(xfer_app):
    # The page declines over HTTP, so an expired token is refreshed and
    # retried; as a socket message an expired token dropped it.
    _offered_to(xfer_app, xfer_app.kim)

    resp = _decline(xfer_app, xfer_app.kim)

    assert resp.status_code == 200 and resp.get_json()['declined'] == 'requeued'
    call = Call.query.get(xfer_app.call.id)
    assert call.status == 'waiting' and call.assigned_agent_id is None
    assert json.loads(xfer_app.redis.get(f'agent:{xfer_app.kim.id}'))['status'] == 'available'


def test_a_decline_from_someone_not_offered_the_call_changes_nothing(xfer_app):
    _offered_to(xfer_app, xfer_app.kim)

    assert _decline(xfer_app, xfer_app.lee).status_code == 409

    assert Call.query.get(xfer_app.call.id).assigned_agent_id == xfer_app.kim.id


def test_another_workspaces_call_cannot_be_declined(xfer_app):
    _offered_to(xfer_app, xfer_app.kim)

    assert _decline(xfer_app, xfer_app.outsider).status_code == 404


def test_after_the_conference_a_transferred_caller_holds_for_the_target(xfer_app):
    from app.services.queue_dispatch import TRANSFER_HOLD_ANNOUNCEMENT
    xfer_app.transfer(xfer_app.kim)
    doc = xfer_app.caller_checks_in()
    main = doc['sections']['main']
    verbs = [next(iter(v)) if isinstance(v, dict) else v for v in main]
    # Never alone in a conference Kim may not answer: told, then held in
    # the hold cycle until Kim's Answer moves them in.
    assert 'join_conference' not in verbs
    assert {'play': {'url': f'say:{TRANSFER_HOLD_ANNOUNCEMENT}'}} in main
    transfer = next(v['transfer'] for v in main if isinstance(v, dict) and 'transfer' in v)
    assert '/api/queues/support/hold' in transfer['dest']
    # ...and checks in, for the survival check.
    assert xfer_app.redis.get('call_heartbeat:caller-leg-1') == '1'
    # Dana's leg is gone with the conference: she's free now, not before,
    # into wrap-up like any call she was talking on.
    assert xfer_app.status_of(xfer_app.dana) == 'after-call'
    # A second fetch doesn't offer twice.
    xfer_app.caller_checks_in()
    assert len(xfer_app.offers) == 1


def test_one_person_cannot_be_given_two_transfers(xfer_app):
    from app.services.call_transfer import reserve_agent
    from app.services.queue_service import QueueService
    qs = QueueService(xfer_app.redis, workspace_id=xfer_app.call.workspace_id)
    assert reserve_agent(qs, xfer_app.kim.id, 'some-other-call')
    assert xfer_app.transfer(xfer_app.kim).status_code == 409
    assert Call.query.get(xfer_app.call.id).assigned_agent_id == xfer_app.dana.id


def test_a_lost_claim_frees_the_reserved_agent(xfer_app, monkeypatch):
    import app.models.call as call_model
    monkeypatch.setattr(call_model, 'live_call_claim_guard', lambda prefix='term': ('AND 1 = 0 ', {}))
    assert xfer_app.transfer(xfer_app.kim).status_code == 409
    assert xfer_app.status_of(xfer_app.kim) == 'available'


def test_an_unanswered_transfer_goes_back_to_the_queue(xfer_app):
    # Like any offer (call_offers): re-queued, the target on Break, banner gone.
    from app.services.call_offers import _expire_queue_offer
    xfer_app.transfer(xfer_app.kim)
    xfer_app.caller_checks_in()
    _expire_queue_offer(Call.query.get(xfer_app.call.id), xfer_app.kim.id)
    call = Call.query.get(xfer_app.call.id)
    assert call.status == 'waiting' and call.assigned_agent_id is None
    assert xfer_app.enqueued[-1]['queue_id'] == 'support'
    assert xfer_app.status_of(xfer_app.kim) == 'break'
    # Back in the queue with its stay open, so the hold cap's clock runs
    # (Dana had answered it: there was no open stay to fall back to).
    from app.services.interaction_timeline import queue_wait
    assert queue_wait(call)[1] is not None
    assert ('call_assignment_withdrawn', {'call_db_id': call.id, 'reason': 'unanswered'},
            str(xfer_app.kim.id)) in xfer_app.emits
    assert ('agent_status', {'status': 'break', 'user_id': xfer_app.kim.id, 'reason': 'missed_offer'},
            str(xfer_app.kim.id)) in xfer_app.emits


def test_an_answered_transfer_is_left_alone(xfer_app):
    xfer_app.transfer(xfer_app.kim)
    xfer_app.caller_checks_in()
    call = Call.query.get(xfer_app.call.id)
    call.status = 'active'
    db.session.commit()
    from app.services.call_offers import _expire_queue_offer
    _expire_queue_offer(call, xfer_app.kim.id)
    assert Call.query.get(xfer_app.call.id).assigned_agent_id == xfer_app.kim.id
    assert xfer_app.status_of(xfer_app.kim) == 'busy'


def test_a_line_that_never_hangs_up_keeps_the_call(xfer_app):
    xfer_app.transfer(xfer_app.kim)
    # No after-conference fetch: Dana's leg never left the conference.
    xfer_app.run('_hangup_check')
    call = Call.query.get(xfer_app.call.id)
    assert call.status == 'active' and call.assigned_agent_id == xfer_app.dana.id
    assert xfer_app.status_of(xfer_app.kim) == 'available'
    assert xfer_app.offers == []
    assert HandlingSegment.query.filter_by(ended_at=None).one().agent_id == xfer_app.dana.id


def _dana_left(xfer_app, ago=30):
    """Dana's line left the conference ``ago`` seconds ago (its leave event,
    as conferences._note_member_left records it)."""
    import time
    from app.api.conferences import member_left_key
    leg = CallLeg.query.filter_by(call_id=xfer_app.call.id, user_id=xfer_app.dana.id).one()
    leg.signalwire_sid = 'dana-leg'
    db.session.commit()
    xfer_app.redis.set(member_left_key('dana-leg'), str(time.time() - ago))


def test_a_caller_lost_after_the_line_left_is_closed_not_handed_back(xfer_app):
    """When the caller is gone too, handing the call back, active, to an agent
    whose line has already hung up would leave a phantom call and the agent
    stuck busy on it."""
    xfer_app.redis.set(f'agent:{xfer_app.dana.id}', json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))
    xfer_app.transfer(xfer_app.kim)
    _dana_left(xfer_app)
    # The caller never fetched after the conference ended under them.

    xfer_app.run('_hangup_check')

    call = Call.query.get(xfer_app.call.id)
    assert call.ended_at is not None and call.assigned_agent_id != xfer_app.dana.id
    assert xfer_app.status_of(xfer_app.kim) == 'available'
    assert xfer_app.status_of(xfer_app.dana) == 'after-call'
    assert xfer_app.offers == []


def test_a_caller_who_fetched_after_the_line_left_is_left_to_their_offer(xfer_app):
    from app.services import caller_presence
    xfer_app.transfer(xfer_app.kim)
    _dana_left(xfer_app)
    caller_presence.touch('caller-leg-1', 'hold')

    xfer_app.run('_hangup_check')

    call = Call.query.get(xfer_app.call.id)
    assert call.ended_at is None
    assert call.status == 'assigned' and call.assigned_agent_id == xfer_app.kim.id


def test_an_agents_conference_leave_is_recorded(xfer_app, monkeypatch):
    import app.api.conferences as conferences
    monkeypatch.setattr(conferences, 'redis_client', xfer_app.redis)
    xfer_app.redis.set('conf_member:dana-leg', json.dumps(
        {'agent_id': xfer_app.dana.id, 'type': None, 'call_db_id': xfer_app.call.id}))

    conferences._track_interaction_member('interaction-caller-leg-1', 'leave', 'dana-leg')
    conferences._track_interaction_member('interaction-caller-leg-1', 'leave', 'stranger-leg')

    assert xfer_app.redis.get(conferences.member_left_key('dana-leg'))
    # Only legs we served a join document for.
    assert not xfer_app.redis.get(conferences.member_left_key('stranger-leg'))


def test_a_transfer_that_went_through_is_not_handed_back(xfer_app):
    xfer_app.transfer(xfer_app.kim)
    xfer_app.caller_checks_in()
    xfer_app.run('_hangup_check')
    assert Call.query.get(xfer_app.call.id).assigned_agent_id == xfer_app.kim.id


def test_return_to_queue_can_name_another_live_queue(xfer_app):
    from app.models.queue import Queue
    ws_id = xfer_app.call.workspace_id
    db.session.add_all([
        Queue(workspace_id=ws_id, slug='support', display_name='Support'),
        Queue(workspace_id=ws_id, slug='billing', display_name='Billing'),
        Queue(workspace_id=ws_id, slug='closed', display_name='Closed', is_active=False),
    ])
    db.session.commit()

    def give_back(slug):
        return xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/return-to-queue',
                                    json={'reason': 'wrong-queue', 'target_queue_slug': slug},
                                    headers=xfer_app.as_user(xfer_app.dana))
    assert give_back('nowhere').status_code == 400
    assert give_back('closed').status_code == 400
    assert give_back('billing').status_code == 200
    assert Call.query.get(xfer_app.call.id).queue_id == 'billing'
    targets = xfer_app.client.get(f'/api/call-control/{xfer_app.call.id}/transfer-targets',
                                  headers=xfer_app.as_user(xfer_app.sam)).get_json()
    assert [q['slug'] for q in targets['queues']] == ['billing', 'support']


def test_the_original_agents_leg_closes_only_when_the_old_conference_is_over(xfer_app):
    xfer_app.transfer(xfer_app.kim)
    # Dana's line may still be open: nothing of hers is closed yet.
    assert CallLeg.query.filter_by(user_id=xfer_app.dana.id).one().status == 'active'
    assert HandlingSegment.query.filter_by(ended_at=None).count() == 1
    xfer_app.caller_checks_in()
    assert CallLeg.query.filter_by(user_id=xfer_app.dana.id).one().status == 'completed'


def test_a_caller_lost_between_agents_frees_both_agents(xfer_app):
    from flask import current_app
    from app.services.queue_dispatch import _return_verify
    xfer_app.redis.set(f'agent:{xfer_app.dana.id}', json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))
    xfer_app.transfer(xfer_app.kim)
    # The caller's leg died with the conference: no after-conference fetch,
    # no heartbeat. The survival check closes the call.
    _return_verify(current_app._get_current_object(), 'caller-leg-1', xfer_app.call.workspace_id)
    db.session.expire_all()
    assert Call.query.get(xfer_app.call.id).status == 'ended'
    # Kim was only offered it; Dana was talking on it, so she wraps up.
    assert xfer_app.status_of(xfer_app.kim) == 'available'
    assert xfer_app.status_of(xfer_app.dana) == 'after-call'


def test_a_timeout_never_takes_a_call_from_someone_else(xfer_app):
    xfer_app.transfer(xfer_app.kim)
    xfer_app.caller_checks_in()
    call = Call.query.get(xfer_app.call.id)
    call.assigned_agent_id = xfer_app.sam.id
    db.session.commit()
    from app.services.queue_dispatch import requeue_declined_offer
    assert requeue_declined_offer(call, xfer_app.kim.id) is False
    assert Call.query.get(xfer_app.call.id).assigned_agent_id == xfer_app.sam.id


def test_a_platform_user_target_is_offered_the_call(xfer_app):
    # Clone-and-own agents are platform users (no workspace) while calls sit
    # in the default workspace. The offer runs in the call's workspace
    # context, where a scoped lookup can't see them.
    from app.tenancy import DEFAULT_WORKSPACE_ID
    assert xfer_app.call.workspace_id == DEFAULT_WORKSPACE_ID
    xfer_app.kim.workspace_id = None
    db.session.commit()
    assert xfer_app.transfer(xfer_app.kim).status_code == 200
    xfer_app.caller_checks_in()
    [offer] = xfer_app.offers
    assert offer['agent'].id == xfer_app.kim.id


def test_push_dispatch_finds_a_platform_user_inside_a_call_context(xfer_app, monkeypatch):
    from app.services.queue_service import QueueService
    from app.tenancy import workspace_context
    reached = []

    class Found(Exception):
        pass

    def first_step_after_the_lookup(self, slug, workspace_id=None):
        reached.append(workspace_id)
        raise Found()
    monkeypatch.setattr(QueueService, '_ws_agents_key', first_step_after_the_lookup)
    xfer_app.dana.workspace_id = None
    db.session.commit()
    with workspace_context(xfer_app.call.workspace_id):
        with pytest.raises(Found):
            QueueService(xfer_app.redis)._push_dispatch_waiting_call(str(xfer_app.dana.id))
    # The agent was found (a platform user: no workspace of their own).
    assert reached == [None]


def test_a_supervisor_leaving_a_live_call_does_not_end_it(xfer_app):
    # An escalation or backup leg ending writes 'ended' from the
    # supervisor's browser; only the handling agent's leg ends the call.
    resp = xfer_app.client.put(f'/api/calls/{xfer_app.call.id}/status', json={'status': 'ended'},
                               headers=xfer_app.as_user(xfer_app.sam))
    assert resp.status_code == 200 and resp.get_json()['ignored'] is True
    assert Call.query.get(xfer_app.call.id).status == 'active'


def test_the_owner_returning_a_call_does_not_end_it(xfer_app):
    # Inbound calls are owned by the first user (often the admin who also
    # takes calls). After a return to queue nobody handles the call, and the
    # owner's leg ending must not hang up on the re-queued caller.
    call = xfer_app.call
    call.assigned_agent_id = None
    call.status = 'waiting'
    CallLeg.query.filter_by(call_id=call.id).one().end_leg(reason='returned_to_queue:other')
    db.session.commit()
    assert call.user_id == xfer_app.dana.id
    resp = xfer_app.client.put(f'/api/calls/{call.id}/status', json={'status': 'ended'},
                               headers=xfer_app.as_user(xfer_app.dana))
    assert resp.get_json()['ignored'] is True
    assert Call.query.get(call.id).status == 'waiting'


def test_the_agent_who_placed_an_outbound_call_ends_it(xfer_app):
    outbound = Call(workspace_id=xfer_app.call.workspace_id, user_id=xfer_app.dana.id,
                    signalwire_call_sid='outbound-leg-1', destination='+15555550300', destination_type='phone',
                    direction='outbound', handler_type='human', status='active')
    db.session.add(outbound)
    db.session.commit()
    resp = xfer_app.client.put(f'/api/calls/{outbound.id}/status', json={'status': 'ended'},
                               headers=xfer_app.as_user(xfer_app.dana))
    assert resp.status_code == 200 and not resp.get_json().get('ignored')
    assert Call.query.get(outbound.id).status == 'ended'


def test_returning_a_call_starts_the_agents_wrap_up(xfer_app):
    """Return puts the agent in wrap-up, not straight to available, where
    dispatch would offer them the next caller while they were still finishing
    this one (a missed offer then puts them on Break), and the caller they
    just returned could be offered straight back to them."""
    from app.services.queue_service import QueueService
    xfer_app.redis.set(f'agent:{xfer_app.dana.id}',
                       json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))

    resp = xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/return-to-queue',
                                json={'reason': 'cannot-resolve'}, headers=xfer_app.as_user(xfer_app.dana))

    assert resp.status_code == 200
    assert xfer_app.status_of(xfer_app.dana) == 'after-call'
    # The server ends the wrap-up if no tab does.
    assert any(fn.__name__ == '_end_wrap_up' for fn, _args in xfer_app.tasks)
    qs = QueueService(xfer_app.redis, workspace_id=xfer_app.call.workspace_id)
    assert qs.has_recently_declined(str(xfer_app.dana.id), 'caller-leg-1')
    assert xfer_app.enqueued and xfer_app.enqueued[0]['call_id'] == 'caller-leg-1'


def test_an_agent_who_returns_a_call_to_take_a_break_goes_on_break(xfer_app):
    xfer_app.redis.set(f'agent:{xfer_app.dana.id}',
                       json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))

    resp = xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/return-to-queue',
                                json={'reason': 'taking-break'}, headers=xfer_app.as_user(xfer_app.dana))

    assert resp.status_code == 200
    assert xfer_app.status_of(xfer_app.dana) == 'break'


def test_two_returns_at_once_count_once_and_queue_the_caller_once(xfer_app, monkeypatch):
    # Both passed the checks; each counted a return and enqueued the caller.
    # Simulated by the other request committing between this one's read of
    # the call and its claim (the hold step sits in between).
    import app.services.call_hold as call_hold

    def the_other_return_lands(call):
        db.session.execute(db.text("UPDATE calls SET return_count = 1, status = 'waiting', "
                                   "assigned_agent_id = NULL WHERE id = :id"), {'id': call.id})
        db.session.commit()
    monkeypatch.setattr(call_hold, 'end_hold_for_handoff', the_other_return_lands)

    resp = xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/return-to-queue',
                                json={'reason': 'cannot-resolve'}, headers=xfer_app.as_user(xfer_app.dana))

    assert resp.status_code == 409
    assert Call.query.get(xfer_app.call.id).return_count == 1
    assert xfer_app.enqueued == []


def test_an_ended_call_cannot_be_returned_to_the_queue(xfer_app):
    xfer_app.call.status = 'completed'
    db.session.commit()
    resp = xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/return-to-queue',
                                json={'reason': 'other'}, headers=xfer_app.as_user(xfer_app.dana))
    assert resp.status_code == 409


def test_an_ended_call_left_in_the_queue_does_not_block_dispatch(xfer_app, monkeypatch):
    # The claim fails on an ended call. Push-dispatch moves past it rather
    # than returning, or every caller behind the stale entry would wait while
    # agents sat free.
    from app.services.queue_service import QueueService
    xfer_app.call.status = 'completed'
    xfer_app.call.assigned_agent_id = None
    db.session.commit()
    removed = []
    monkeypatch.setattr(QueueService, 'remove_call_from_all_queues', lambda self, sid: removed.append(sid) or 1)
    qs = QueueService(xfer_app.redis, workspace_id=xfer_app.call.workspace_id)
    activation_key = qs._ws_agents_key('support', xfer_app.kim.workspace_id)
    xfer_app.redis.scan_iter = lambda match=None: iter([activation_key])
    xfer_app.redis.sismember = lambda key, member: True
    xfer_app.redis.zrange = lambda *a, **k: [json.dumps({'call_id': 'caller-leg-1', 'queue_id': 'support'})]
    qs._push_dispatch_waiting_call(str(xfer_app.kim.id))
    assert removed == ['caller-leg-1']
    assert xfer_app.offers == []


def _queue_behind(xfer_app, monkeypatch, *waiting, **attrs):
    """The queue: caller-leg-1 (active with Dana: a stale entry) at the head,
    then a waiting call per sid in ``waiting``. Returns the removals."""
    from app.services.queue_service import QueueService
    for sid in waiting:
        db.session.add(Call(workspace_id=xfer_app.call.workspace_id, user_id=xfer_app.dana.id,
                            signalwire_call_sid=sid, destination='+15555550201', destination_type='phone',
                            direction='inbound', status='waiting', conference_name=f'interaction-{sid}',
                            queue_id='support', **attrs.get(sid, {})))
    db.session.commit()
    removed = []
    monkeypatch.setattr(QueueService, 'remove_call_from_all_queues', lambda self, sid: removed.append(sid) or 1)
    qs = QueueService(xfer_app.redis, workspace_id=xfer_app.call.workspace_id)
    activation_key = qs._ws_agents_key('support', xfer_app.kim.workspace_id)
    xfer_app.redis.scan_iter = lambda match=None: iter([activation_key])
    xfer_app.redis.sismember = lambda key, member: True
    entries = ['caller-leg-1', *waiting]
    xfer_app.redis.zrange = lambda *a, **k: [json.dumps({'call_id': s, 'queue_id': 'support'}) for s in entries]
    return qs, removed


def _offered(xfer_app):
    return [offer['call'].signalwire_call_sid for offer in xfer_app.offers]


def test_a_call_already_with_an_agent_left_in_the_queue_does_not_block_dispatch(xfer_app, monkeypatch):
    # The claim takes only an unassigned call. Push-dispatch skips the stale
    # entry rather than losing the claim and stopping for as long as that
    # call lasts.
    qs, removed = _queue_behind(xfer_app, monkeypatch, 'caller-leg-2')

    qs._push_dispatch_waiting_call(str(xfer_app.kim.id))

    assert removed[0] == 'caller-leg-1'
    assert _offered(xfer_app) == ['caller-leg-2']
    assert Call.query.filter_by(signalwire_call_sid='caller-leg-2').one().assigned_agent_id == xfer_app.kim.id


def test_a_caller_another_dispatch_claimed_first_moves_on_to_the_next(xfer_app, monkeypatch):
    qs, _ = _queue_behind(xfer_app, monkeypatch, 'caller-leg-2', 'caller-leg-3')
    # Push-dispatch has caller-leg-2 as unassigned; another dispatch claims it
    # before this one's claim runs.
    Call.query.filter_by(signalwire_call_sid='caller-leg-2').one()
    db.session.execute(db.text("UPDATE calls SET assigned_agent_id = :a, status = 'assigned' "
                               "WHERE signalwire_call_sid = 'caller-leg-2'"), {'a': xfer_app.lee.id})

    qs._push_dispatch_waiting_call(str(xfer_app.kim.id))

    assert _offered(xfer_app) == ['caller-leg-3']
    assert json.loads(xfer_app.redis.get(f'agent:{xfer_app.kim.id}'))['current_call_id'] == 'caller-leg-3'


def test_a_caller_being_released_at_the_hold_cap_is_passed_over(xfer_app, monkeypatch):
    qs, removed = _queue_behind(xfer_app, monkeypatch, 'caller-leg-2', 'caller-leg-3',
                                **{'caller-leg-2': {'end_reason': 'hold_ceiling'}})

    qs._push_dispatch_waiting_call(str(xfer_app.kim.id))

    assert _offered(xfer_app) == ['caller-leg-3']
    assert 'caller-leg-2' not in removed     # its release dequeues it


# A workspace-bound agent's requests are filtered to their workspace, and a
# platform user (no workspace) counts as the default workspace's in routing
# but fails that filter. The test session's identity map would hand the
# request back the users it already holds, so these tests drop it and the
# request looks people up the way a real one does.

def _platform_user(user):
    user.workspace_id = None
    db.session.commit()
    return user.id


def _fresh_session():
    db.session.commit()
    db.session.expunge_all()


def test_a_workspace_agent_can_transfer_to_a_platform_user(xfer_app):
    call_id, by_dana = xfer_app.call.id, xfer_app.as_user(xfer_app.dana)
    kim_id = _platform_user(xfer_app.kim)
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/transfer', json={'agent_id': kim_id},
                                headers=by_dana)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['to']['name'] == 'Kim'


def test_a_workspace_agents_picker_lists_platform_users(xfer_app):
    call_id, by_dana = xfer_app.call.id, xfer_app.as_user(xfer_app.dana)
    _platform_user(xfer_app.kim)
    _fresh_session()
    resp = xfer_app.client.get(f'/api/call-control/{call_id}/transfer-targets', headers=by_dana)
    assert [a['name'] for a in resp.get_json()['agents']] == ['Kim', 'Lee', 'Sam']


@pytest.fixture()
def backup_ring(xfer_app, monkeypatch):
    """request-backup with the routing pick stubbed to the first available
    agent; ``picks`` records what the pick was given."""
    from app.services import call_offers
    from app.services.queue_service import QueueService
    picks = []
    available = []
    monkeypatch.setattr(QueueService, 'get_available_agents', lambda self, slug=None: list(available))

    def select_agent(self, slug, strategy, candidates, skill_levels, **kw):
        picks.append(dict(strategy=strategy, candidates=candidates, **kw))
        return candidates[0] if candidates else None
    monkeypatch.setattr(QueueService, 'select_agent', select_agent)
    monkeypatch.setattr(call_offers, 'start_timer', lambda *a, **k: None)
    return SimpleNamespace(available=available, picks=picks)


def test_a_workspace_agents_backup_ring_can_pick_a_platform_user(xfer_app, backup_ring):
    # Routing counts a platform admin available on the workspace's queue, so
    # the backup ring has to be able to pick them.
    call_id, by_dana = xfer_app.call.id, xfer_app.as_user(xfer_app.dana)
    xfer_app.kim.languages = ['es-ES']
    kim_id = _platform_user(xfer_app.kim)
    backup_ring.available.append(str(kim_id))
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/request-backup', json={}, headers=by_dana)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['selected_agent_id'] == kim_id
    assert backup_ring.picks[0]['agent_languages'] == {str(kim_id): ['es-ES']}


def test_a_backup_ring_uses_the_calls_own_queue(xfer_app, backup_ring):
    # A platform user's request isn't filtered to any workspace, so a bare
    # slug lookup took whichever workspace's 'support' queue came first.
    from app.models.queue import Queue
    db.session.add(Queue(workspace_id=xfer_app.outsider.workspace_id, slug='support',
                         display_name='Their support', routing_strategy='fifo'))
    db.session.add(Queue(workspace_id=xfer_app.call.workspace_id, slug='support',
                         display_name='Support', routing_strategy='skill_based'))
    call_id = xfer_app.call.id
    _platform_user(xfer_app.dana)
    by_dana = xfer_app.as_user(xfer_app.dana)
    backup_ring.available.append(str(xfer_app.kim.id))
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/request-backup', json={}, headers=by_dana)
    assert resp.status_code == 200, resp.get_json()
    assert backup_ring.picks[0]['strategy'] == 'skill_based'


@pytest.fixture()
def escalation(xfer_app, monkeypatch):
    """escalate with the pick stubbed to the first candidate; ``candidates``
    records who it chose from."""
    import app.api.call_control as call_control
    from app.services import call_offers
    seen = []

    def pick(qs, candidates):
        seen.append(sorted(c.id for c in candidates))
        return candidates[0] if candidates else None
    monkeypatch.setattr(call_control, '_pick_supervisor', pick)
    monkeypatch.setattr(call_offers, 'start_timer', lambda *a, **k: None)
    return seen


def test_a_workspace_agent_can_escalate_to_a_platform_admin(xfer_app, escalation):
    call_id, by_dana = xfer_app.call.id, xfer_app.as_user(xfer_app.dana)
    sam_id = _platform_user(xfer_app.sam)
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/escalate', json={}, headers=by_dana)
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()['supervisor_id'] == sam_id


def test_an_escalation_never_rings_another_workspaces_supervisor(xfer_app, escalation):
    # A platform user's request sees every workspace's users.
    xfer_app.outsider.role = 'supervisor'
    call_id, sam_id = xfer_app.call.id, xfer_app.sam.id
    _platform_user(xfer_app.dana)
    by_dana = xfer_app.as_user(xfer_app.dana)
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/escalate', json={}, headers=by_dana)
    assert resp.status_code == 200, resp.get_json()
    assert escalation == [[sam_id]]


def test_an_escalation_records_the_join_its_supervisor_may_make(xfer_app, escalation):
    from app.services import call_offers
    call_id, by_dana = xfer_app.call.id, xfer_app.as_user(xfer_app.dana)
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/escalate', json={}, headers=by_dana)
    assert resp.status_code == 200, resp.get_json()
    assert call_offers.join_shape(resp.get_json()['leg_id']) == {'whisper_mode': False, 'agent_call_sid': None}


def test_a_whisper_escalation_records_whom_the_supervisor_coaches(xfer_app, escalation):
    # Dana is an agent on default permissions: asking to be coached needs none.
    from app.services import call_offers
    leg = CallLeg.query.filter_by(call_id=xfer_app.call.id, user_id=xfer_app.dana.id).one()
    leg.signalwire_sid = 'dana-leg'
    call_id, by_dana = xfer_app.call.id, xfer_app.as_user(xfer_app.dana)
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/escalate', json={'whisper': True}, headers=by_dana)
    assert resp.status_code == 200, resp.get_json()
    assert call_offers.join_shape(resp.get_json()['leg_id']) == {'whisper_mode': True, 'agent_call_sid': 'dana-leg'}


def test_a_whisper_escalation_rings_only_a_supervisor_who_may_coach(xfer_app, escalation):
    leg = CallLeg.query.filter_by(call_id=xfer_app.call.id, user_id=xfer_app.dana.id).one()
    leg.signalwire_sid = 'dana-leg'
    xfer_app.sam.permissions = {'can_whisper': False}
    call_id, by_dana = xfer_app.call.id, xfer_app.as_user(xfer_app.dana)
    _fresh_session()
    resp = xfer_app.client.post(f'/api/call-control/{call_id}/escalate', json={'whisper': True}, headers=by_dana)
    assert resp.status_code == 404
    assert escalation == []


def test_a_whisper_coaches_the_agent_on_the_call_not_an_earlier_one(xfer_app):
    # Kim's line dropped earlier on this call; Dana has it now.
    call = xfer_app.call
    db.session.add(CallLeg(call_id=call.id, leg_type='human_agent', leg_number=0, user_id=xfer_app.kim.id,
                           status='active', signalwire_sid='kim-dead-leg', conference_name=call.conference_name))
    dana_leg = CallLeg.query.filter_by(call_id=call.id, user_id=xfer_app.dana.id).one()
    dana_leg.signalwire_sid = 'dana-live-leg'
    db.session.commit()
    resp = xfer_app.client.post(f'/api/call-control/{call.id}/observe/whisper', headers=xfer_app.as_user(xfer_app.sam))
    assert resp.status_code == 200, resp.get_json()
    token = json.loads(xfer_app.redis.get(f"conference_join:{resp.get_json()['token']}"))
    assert token['agent_call_sid'] == 'dana-live-leg'

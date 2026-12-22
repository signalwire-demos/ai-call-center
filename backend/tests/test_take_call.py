"""POST /api/calls/<id>/take: an agent takes a waiting caller from the queue.

A Take is an offer with an answer deadline, so a taker whose line never joins
doesn't leave the caller holding on music until the watchdog. It makes a new
offer rather than reusing an earlier, already-answered one; it is refused
while the agent is on another call (both callers would hear them); and it
doesn't take calls still with the AI, which go through takeover's permission
and join checks.
"""
import json
from datetime import datetime, timedelta

from app import db
from app.models import Call

from test_call_transfer import xfer_app  # noqa: F401  (fixture)


def _waiting_call(env, sid='waiting-leg-1', status='waiting', handler_type='human', **fields):
    call = Call(workspace_id=env.call.workspace_id, user_id=env.sam.id, signalwire_call_sid=sid,
                destination='+15555550300', destination_type='phone', direction='inbound',
                handler_type=handler_type, status=status, queue_id='support', **fields)
    db.session.add(call)
    db.session.commit()
    return call


def _take(env, call, user):
    return env.client.post(f'/api/calls/{call.id}/take', headers=env.as_user(user))


def _status(call_id):
    db.session.expire_all()
    return db.session.get(Call, call_id)


def test_a_take_has_an_answer_deadline(xfer_app):
    call = _waiting_call(xfer_app)
    assert _take(xfer_app, call, xfer_app.kim).status_code == 200
    xfer_app.run('_expire')   # never answered
    after = _status(call.id)
    assert after.status == 'waiting' and after.assigned_agent_id is None
    assert xfer_app.enqueued and xfer_app.enqueued[-1]['call_id'] == 'waiting-leg-1'


def test_a_take_is_its_own_offer_not_an_earlier_answered_one(xfer_app):
    call = _waiting_call(xfer_app, assigned_at=datetime.utcnow() - timedelta(hours=1))
    redis, kim = xfer_app.redis, xfer_app.kim
    redis.set(f'offer_current:waiting-leg-1:{kim.id}', 'earlier')
    redis.set('offer_answered:earlier', '1')
    assert _take(xfer_app, call, kim).status_code == 200
    from app.services.call_offers import offer_answered
    after = _status(call.id)
    assert redis.get(f'offer_current:waiting-leg-1:{kim.id}') != 'earlier'
    assert not offer_answered(after)
    assert after.assigned_at > datetime.utcnow() - timedelta(minutes=1)


def test_an_agent_on_a_call_cannot_take_another(xfer_app):
    dana = xfer_app.dana
    xfer_app.redis.set(f'agent:{dana.id}', json.dumps({'status': 'busy', 'current_call_id': 'caller-leg-1'}))
    call = _waiting_call(xfer_app)
    resp = _take(xfer_app, call, dana)
    assert resp.status_code == 409
    after = _status(call.id)
    assert after.status == 'waiting' and after.assigned_agent_id is None


def test_a_call_still_with_the_ai_is_not_taken_from_the_queue(xfer_app):
    for status in ('ai_active', 'answered'):
        call = _waiting_call(xfer_app, sid=f'ai-leg-{status}', status=status, handler_type='ai')
        assert _take(xfer_app, call, xfer_app.kim).status_code in (400, 409)
        after = _status(call.id)
        assert after.status == status and after.assigned_agent_id is None


def test_taking_your_own_offered_call_again_keeps_its_offer(xfer_app):
    # A second Take (another tab, a retry) mustn't replace the offer whose
    # Answer claim stops a second tab joining too.
    call = _waiting_call(xfer_app)
    kim, redis = xfer_app.kim, xfer_app.redis
    assert _take(xfer_app, call, kim).status_code == 200
    offer = redis.get(f'offer_current:waiting-leg-1:{kim.id}')
    redis.set(f'offer_claim:{offer}', 'page-1')
    assert _take(xfer_app, call, kim).status_code == 200
    assert redis.get(f'offer_current:waiting-leg-1:{kim.id}') == offer
    from app.services.call_offers import claim_answer
    assert claim_answer(_status(call.id), kim.id, 'page-2') is False


def test_a_caller_being_released_at_the_hold_cap_cannot_be_taken(xfer_app):
    # The cap claims the call (end_reason) and plays the callback promise; the
    # line drops 15 s later. Taken in between, the caller would be connected
    # and then cut off, and called back anyway.
    call = _waiting_call(xfer_app, end_reason='callback_scheduled')
    assert _take(xfer_app, call, xfer_app.kim).status_code == 409
    after = _status(call.id)
    assert after.status == 'waiting' and after.assigned_agent_id is None


def test_a_caller_being_released_leaves_the_queue_list(xfer_app):
    from flask import current_app
    from app.api.queues import queues_bp
    current_app._get_current_object().register_blueprint(queues_bp, url_prefix='/api/queues')
    _waiting_call(xfer_app, sid='still-waiting')
    _waiting_call(xfer_app, sid='being-released', end_reason='callback_scheduled')
    resp = xfer_app.client.get('/api/queues/all/calls', headers=xfer_app.as_user(xfer_app.kim))
    assert resp.status_code == 200
    sids = {c['signalwireCallSid'] for c in resp.get_json()['calls']}
    assert 'still-waiting' in sids and 'being-released' not in sids


def test_an_agent_in_the_middle_of_one_take_cannot_start_another(xfer_app):
    """Two tabs taking two different calls can both pass the on-a-call check
    before either has marked the agent busy; the agent must not end up
    assigned both callers."""
    kim, redis = xfer_app.kim, xfer_app.redis
    first = _waiting_call(xfer_app, sid='waiting-leg-1')
    second = _waiting_call(xfer_app, sid='waiting-leg-2')
    redis.set(f'agent_taking:{kim.id}', f'{first.signalwire_call_sid}|tab-one')   # the first tab is mid-Take

    resp = _take(xfer_app, second, kim)
    assert resp.status_code == 409
    after = _status(second.id)
    assert after.status == 'waiting' and after.assigned_agent_id is None

    assert _take(xfer_app, first, kim).status_code == 200            # the same call, again: fine
    # the hold is the first tab's to let go, not this request's
    assert redis.get(f'agent_taking:{kim.id}') == f'{first.signalwire_call_sid}|tab-one'


def test_a_take_lets_go_of_its_own_hold(xfer_app):
    kim, redis = xfer_app.kim, xfer_app.redis
    call = _waiting_call(xfer_app, sid='waiting-leg-1')
    assert _take(xfer_app, call, kim).status_code == 200
    assert redis.get(f'agent_taking:{kim.id}') is None

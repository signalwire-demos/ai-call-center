"""Call history route: who handled a call, in order.

The history row reads Receptionist, then Support, then Dana Ortiz. Human
handling is recorded as handling segments (not legs) on the usual
answer-from-queue path, and AI segments often carry no agent name, so the
route has to combine segments, queue attempts and legs.
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.models import Call, CallLeg, HandlingSegment, Queue, QueueAttempt, User, WebhookEvent, Workspace
from app.services.call_route import call_routes


@pytest.fixture()
def route_app():
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Route WS')
        db.session.add(ws)
        db.session.flush()
        dana = User(workspace_id=ws.id, email='dana@example.test', password_hash='x', name='Dana Ortiz')
        nameless = User(workspace_id=ws.id, email='kim@example.test', password_hash='x', name=None)
        support = Queue(workspace_id=ws.id, slug='support', display_name='Support')
        db.session.add_all([dana, nameless, support])
        db.session.commit()
        yield ws, dana, nameless, support
        db.session.remove()
        db.drop_all()


T0 = datetime(2026, 10, 23, 15, 0, 0)


def _call(ws, user, **kwargs):
    call = Call(workspace_id=ws.id, user_id=user.id, signalwire_call_sid=f'sid-{datetime.now().timestamp()}',
                destination='+15555550200', destination_type='phone', direction='inbound',
                handler_type=kwargs.pop('handler_type', 'ai'), status='completed', created_at=T0, **kwargs)
    db.session.add(call)
    db.session.flush()
    return call


def test_ai_then_queue_then_agent(route_app):
    ws, dana, _nameless, support = route_app
    call = _call(ws, dana)
    db.session.add_all([
        CallLeg(workspace_id=ws.id, call_id=call.id, leg_type='ai_agent', leg_number=1,
                ai_agent_name='Receptionist', started_at=T0),
        HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='ai', started_at=T0),
        QueueAttempt(workspace_id=ws.id, call_id=call.id, queue_id=support.id, queue_slug='support',
                     attempt_number=1, entered_at=T0 + timedelta(minutes=1)),
        HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='human', agent_id=dana.id,
                        started_at=T0 + timedelta(minutes=2)),
    ])
    db.session.commit()
    assert call_routes([call])[call.id] == [
        {'kind': 'ai', 'name': 'Receptionist'},     # nameless AI segment takes the leg's name
        {'kind': 'queue', 'name': 'Support'},
        {'kind': 'agent', 'name': 'Dana Ortiz'},
    ]


def test_repeats_collapse_and_agents_without_a_name_show_their_email(route_app):
    ws, dana, nameless, support = route_app
    call = _call(ws, dana)
    db.session.add_all([
        HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='human', agent_id=nameless.id,
                        started_at=T0),
        HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='hold', agent_id=nameless.id,
                        started_at=T0 + timedelta(seconds=30)),
        HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='human', agent_id=nameless.id,
                        started_at=T0 + timedelta(minutes=1)),
    ])
    db.session.commit()
    assert call_routes([call])[call.id] == [{'kind': 'agent', 'name': 'kim@example.test'}]


def test_older_calls_fall_back_to_legs_then_to_the_call(route_app):
    ws, dana, _nameless, _support = route_app
    with_legs = _call(ws, dana)
    db.session.add_all([
        CallLeg(workspace_id=ws.id, call_id=with_legs.id, leg_type='ai_agent', leg_number=1,
                ai_agent_name='Receptionist', started_at=T0),
        CallLeg(workspace_id=ws.id, call_id=with_legs.id, leg_type='human_agent', leg_number=2,
                user_id=dana.id, started_at=T0 + timedelta(minutes=1)),
    ])
    bare_ai = _call(ws, dana, ai_agent_name='Outbound Sales')
    bare_human = _call(ws, dana, handler_type='human')
    db.session.commit()
    routes = call_routes([with_legs, bare_ai, bare_human])
    assert routes[with_legs.id] == [{'kind': 'ai', 'name': 'Receptionist'}, {'kind': 'agent', 'name': 'Dana Ortiz'}]
    assert routes[bare_ai.id] == [{'kind': 'ai', 'name': 'Outbound Sales'}]
    assert routes[bare_human.id] == []


def test_no_calls_no_queries(route_app):
    assert call_routes([]) == {}


def test_backup_and_supervisor_legs_join_a_route_built_from_segments(route_app):
    # request_backup / escalate_to_supervisor record only legs; the call's
    # own agent is a segment (and may also have a leg, which must not repeat).
    ws, dana, nameless, _support = route_app
    sam = User(workspace_id=ws.id, email='sam@example.test', password_hash='x', name='Sam Lee')
    db.session.add(sam)
    db.session.flush()
    call = _call(ws, dana, handler_type='human')
    db.session.add_all([
        HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='human', agent_id=dana.id,
                        started_at=T0),
        CallLeg(workspace_id=ws.id, call_id=call.id, leg_type='human_agent', leg_number=1,
                user_id=dana.id, started_at=T0),
        CallLeg(workspace_id=ws.id, call_id=call.id, leg_type='backup', leg_number=2,
                user_id=nameless.id, started_at=T0 + timedelta(minutes=1)),
        CallLeg(workspace_id=ws.id, call_id=call.id, leg_type='supervisor', leg_number=3,
                user_id=sam.id, started_at=T0 + timedelta(minutes=2)),
    ])
    db.session.commit()
    assert call_routes([call])[call.id] == [
        {'kind': 'agent', 'name': 'Dana Ortiz'},
        {'kind': 'agent', 'name': 'kim@example.test (backup)'},
        {'kind': 'agent', 'name': 'Sam Lee (supervisor)'},
    ]


def test_ai_sessions_name_every_ai_agent_including_specialists(route_app):
    # The receptionist handing to an AI specialist records an ai_session
    # event; there is no new segment or leg for the specialist.
    ws, dana, _nameless, _support = route_app
    call = _call(ws, dana)
    db.session.add_all([
        CallLeg(workspace_id=ws.id, call_id=call.id, leg_type='ai_agent', leg_number=1,
                ai_agent_name='Receptionist', started_at=T0),
        HandlingSegment(workspace_id=ws.id, call_id=call.id, segment_type='ai', started_at=T0),
        WebhookEvent(workspace_id=ws.id, call_id=call.id, event_type='ai_session',
                     payload={'agent_name': 'CallCenterTriageAgent'}, created_at=T0),
        WebhookEvent(workspace_id=ws.id, call_id=call.id, event_type='ai_session',
                     payload={'agent_name': 'SupportAISpecialist'}, created_at=T0 + timedelta(minutes=1)),
    ])
    db.session.commit()
    assert call_routes([call])[call.id] == [
        {'kind': 'ai', 'name': 'CallCenterTriageAgent'},
        {'kind': 'ai', 'name': 'SupportAISpecialist'},
    ]

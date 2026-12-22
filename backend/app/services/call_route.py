"""A call's route for the call history list: who handled it, in order.

The history row lists each handler in turn: Receptionist, then Support,
then Dana Ortiz. The pieces live in four places: AI session events (every AI agent that took the
call, specialists included, by class name), handling segments (AI and human
handling, with times), queue attempts (which queue, when it was entered)
and call legs (backup agents and supervisors; the AI agent's name on older
calls). One query per table for a whole page of calls, never one per call.
"""
from typing import Dict, Iterable, List

from app.models import CallLeg, HandlingSegment, Queue, QueueAttempt, User, WebhookEvent


def _person(user) -> str:
    return (user.name or user.email) if user else ''


# Leg types that are a person on the call, with how the route labels them.
_PERSON_LEGS = {'human_agent': '', 'backup': ' (backup)', 'supervisor': ' (supervisor)'}


def call_routes(calls: Iterable) -> Dict[int, List[Dict[str, str]]]:
    """``{call_id: [{'kind': 'ai'|'queue'|'agent', 'name': str}, ...]}``,
    in the order the call went. Repeats in a row are collapsed (an AI that
    held the call twice reads once)."""
    calls = list(calls)
    ids = [call.id for call in calls]
    if not ids:
        return {}

    segments = (HandlingSegment.query
                .filter(HandlingSegment.call_id.in_(ids),
                        HandlingSegment.segment_type.in_(('ai', 'human')))
                .all())
    attempts = QueueAttempt.query.filter(QueueAttempt.call_id.in_(ids)).all()
    legs = CallLeg.query.filter(CallLeg.call_id.in_(ids)).all()
    sessions = (WebhookEvent.query
                .filter(WebhookEvent.call_id.in_(ids), WebhookEvent.event_type == 'ai_session')
                .all())

    user_ids = {s.agent_id for s in segments if s.agent_id} | {l.user_id for l in legs if l.user_id}
    people = {u.id: _person(u) for u in User.query.filter(User.id.in_(user_ids)).all()} if user_ids else {}
    queue_ids = {a.queue_id for a in attempts if a.queue_id is not None}
    queues = {q.id: q.display_name for q in Queue.query.filter(Queue.id.in_(queue_ids)).all()} if queue_ids else {}

    by_call: Dict[int, dict] = {cid: {'segments': [], 'attempts': [], 'legs': [], 'sessions': []} for cid in ids}
    for s in segments:
        by_call[s.call_id]['segments'].append(s)
    for a in attempts:
        by_call[a.call_id]['attempts'].append(a)
    for l in legs:
        by_call[l.call_id]['legs'].append(l)
    for e in sessions:
        name = (e.payload or {}).get('agent_name') if isinstance(e.payload, dict) else None
        if name:
            by_call[e.call_id]['sessions'].append((e.created_at, name))

    routes = {}
    for call in calls:
        parts = by_call[call.id]
        ai_legs = sorted((l for l in parts['legs'] if l.leg_type == 'ai_agent'),
                         key=lambda l: (l.started_at is None, l.started_at))
        default_ai = next((l.ai_agent_name for l in ai_legs if l.ai_agent_name), None) \
            or call.ai_agent_name or 'AI'

        steps = []  # (time, kind, name)
        segment_agents = set()
        # The AI sessions name every AI agent that took the call (a
        # receptionist handing to a specialist starts no new segment or leg);
        # when they exist they are the AI steps.
        for at, name in parts['sessions']:
            steps.append((at, 'ai', name))
        has_ai_steps = bool(parts['sessions'])
        for s in parts['segments']:
            if s.segment_type == 'ai':
                if not parts['sessions']:
                    has_ai_steps = True
                    steps.append((s.started_at, 'ai', s.ai_agent_name or default_ai))
            else:
                segment_agents.add(s.agent_id)
                steps.append((s.started_at, 'agent', people.get(s.agent_id) or 'Agent'))
        for a in parts['attempts']:
            steps.append((a.entered_at, 'queue', queues.get(a.queue_id) or 'Queue'))

        # Legs add who the segments do not cover: AI handling on calls that
        # predate segments, and the backup agents and supervisors that
        # request_backup / escalate_to_supervisor record only as legs.
        for l in parts['legs']:
            if l.leg_type == 'ai_agent':
                if not has_ai_steps:
                    steps.append((l.started_at, 'ai', l.ai_agent_name or default_ai))
            elif l.leg_type in _PERSON_LEGS:
                if l.leg_type == 'human_agent' and l.user_id in segment_agents:
                    continue
                name = people.get(l.user_id) or 'Agent'
                steps.append((l.started_at, 'agent', name + _PERSON_LEGS[l.leg_type]))
        if not steps and call.handler_type == 'ai':
            steps.append((call.created_at, 'ai', default_ai))

        steps.sort(key=lambda step: (step[0] is None, step[0]))
        route: List[Dict[str, str]] = []
        for _time, kind, name in steps:
            if route and route[-1]['kind'] == kind and route[-1]['name'] == name:
                continue
            route.append({'kind': kind, 'name': name})
        routes[call.id] = route
    return routes

"""The AI's leg ends when it hands the caller to a person's queue.

The AI leg opened at the start of the call is closed at that handoff, not
left 'active' until a takeover or the call's end, which would show the AI
still on the call through the human conversation that follows.
"""
from types import SimpleNamespace

import pytest

from app import db
from app.models import CallLeg
from call_tokens import for_call

from test_end_reason_classification import _make_call, app  # noqa: F401  (fixture)


@pytest.fixture()
def route(app, monkeypatch):
    monkeypatch.setenv('WEBHOOK_AUTH_REQUIRED', 'false')
    monkeypatch.delenv('DEMO_MODE', raising=False)
    monkeypatch.delenv('TENANCY_MODE', raising=False)
    import app.api.queues as queues_api
    import app.services.call_transport as call_transport
    service = SimpleNamespace(get_available_agents=lambda slug: [],
                              get_skill_levels_for_queue=lambda *a: {},
                              get_languages_for_agents=lambda agents: {})
    monkeypatch.setattr(queues_api, 'get_queue_service', lambda **_k: service)
    monkeypatch.setattr(queues_api, 'get_base_url', lambda **_k: 'https://host.example')
    monkeypatch.setattr(call_transport, 'build_ingress_swml',
                        lambda **_k: {'version': '1.0.0', 'sections': {'main': [{'play': {'url': 'silence:1'}}]}})
    app.register_blueprint(queues_api.queues_bp, url_prefix='/api/queues')
    client = app.test_client()

    def hand_over(call):
        return client.post(for_call('/api/queues/sales/route', call.id), json={'call': {'call_id': call.signalwire_call_sid}})
    return hand_over


def _ai_leg(call):
    leg = CallLeg.create_initial_leg(call=call, leg_type='ai_agent', ai_agent_name='Receptionist')
    db.session.commit()
    return leg


def test_handing_the_caller_to_a_queue_ends_the_ais_leg(route):
    call = _make_call(status='ai_active')
    leg = _ai_leg(call)

    assert route(call).status_code == 200

    db.session.refresh(leg)
    assert leg.ended_at is not None and leg.status == 'completed'
    assert leg.transition_reason == 'handed_to_queue'
    db.session.refresh(call)
    assert call.status == 'waiting' and call.queue_id == 'sales'


def test_a_caller_with_no_ai_leg_routes_as_before(route):
    call = _make_call(status='ai_active')

    assert route(call).status_code == 200
    assert CallLeg.query.filter_by(call_id=call.id).count() == 0


def test_a_route_url_without_the_calls_token_queues_nobody(route):
    from flask import current_app
    call = _make_call(status='ai_active')
    client = current_app.test_client()
    body = {'call': {'call_id': call.signalwire_call_sid}}
    assert client.post('/api/queues/sales/route', json=body).status_code == 403
    assert client.post(for_call('/api/queues/sales/route', call.id + 1), json=body).status_code == 403
    db.session.expire_all()
    assert call.status == 'ai_active'

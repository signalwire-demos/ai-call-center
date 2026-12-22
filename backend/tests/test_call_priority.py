"""A caller's place in line: the queue's default, moved by urgency and VIP.

The backend works out the number from the queue's default priority, the
urgency the AI reports and Contact.is_vip. The AI does not set it itself
(it says 'medium' on nearly every call, which would give every caller the
same place whatever the queue's default).
"""
from types import SimpleNamespace

import pytest

from app import db
from app.models import Call, Contact
from app.models.queue import Queue
from app.services.call_priority import call_priority
from call_tokens import for_call

from test_end_reason_classification import _make_call, app  # noqa: F401  (fixture)


def _queue(default):
    return SimpleNamespace(default_priority=default)


def test_a_caller_starts_at_the_queue_default():
    assert call_priority(_queue(4)) == 4
    assert call_priority(_queue(4), 'medium') == 4
    assert call_priority(None) == 5
    assert call_priority(_queue(0)) == 5


def test_urgency_moves_a_caller_two_places_and_vip_one():
    vip = SimpleNamespace(is_vip=True)

    assert call_priority(_queue(5), 'high') == 3
    assert call_priority(_queue(5), 'LOW') == 7
    assert call_priority(_queue(5), None, vip) == 4
    assert call_priority(_queue(5), 'high', vip) == 2
    assert call_priority(_queue(5), 'medium', SimpleNamespace(is_vip=False)) == 5


def test_the_place_stays_between_1_and_10():
    vip = SimpleNamespace(is_vip=True)

    assert call_priority(_queue(1), 'high', vip) == 1
    assert call_priority(_queue(10), 'low') == 10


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
    built = []

    def build(**kwargs):
        built.append(kwargs)
        return {'version': '1.0.0', 'sections': {'main': [{'play': {'url': 'silence:1'}}]}}
    monkeypatch.setattr(call_transport, 'build_ingress_swml', build)
    app.register_blueprint(queues_api.queues_bp, url_prefix='/api/queues')
    client = app.test_client()

    def hand_over(call, global_data):
        resp = client.post(for_call('/api/queues/sales/route', call.id), json={
            'call': {'call_id': call.signalwire_call_sid}, 'global_data': global_data})
        assert resp.status_code == 200
        return built[-1]
    return hand_over


def _sales_queue(call, default):
    db.session.add(Queue(workspace_id=call.workspace_id, slug='sales', display_name='Sales',
                         default_priority=default))
    db.session.commit()


def test_the_ai_hand_off_ranks_the_caller_from_the_queue_default(route):
    call = _make_call(status='ai_active')
    _sales_queue(call, 6)

    built = route(call, {'urgency': 'high', 'urgency_reason': 'their service is down',
                         'priority': 9})

    # The AI's own number is ignored: high is two ahead of the queue's 6.
    assert built['priority'] == 4
    assert built['context']['priority'] == 4
    assert built['context']['urgency_reason'] == 'their service is down'
    # Saved with the call: a declined offer or a return re-enqueues from it.
    db.session.expire_all()
    assert db.session.get(Call, call.id).ai_context_dict['priority'] == 4


def test_a_vip_caller_the_ai_saw_nothing_urgent_in_goes_one_ahead(route):
    call = _make_call(status='ai_active')
    _sales_queue(call, 5)
    contact = Contact(workspace_id=call.workspace_id, phone='+15550002222', display_name='Val',
                      is_vip=True)
    db.session.add(contact)
    db.session.flush()
    call.contact_id = contact.id
    db.session.commit()

    assert route(call, {'urgency': 'medium'})['priority'] == 4


def test_the_agents_briefing_names_an_urgency_the_ai_judged_not_a_number():
    from app.api.conferences import build_whisper_text

    urgent = build_whisper_text({'reason': 'a billing question', 'urgency': 'high',
                                 'urgency_reason': 'charged twice today', 'priority': 3})
    plain = build_whisper_text({'reason': 'a billing question', 'urgency': 'medium', 'priority': 5})

    assert 'High urgency: charged twice today' in urgent
    assert 'urgency' not in plain.lower() and 'Priority' not in plain


def test_a_direct_dial_caller_keeps_the_queue_default_for_a_requeue(app, route, monkeypatch):
    # route registers the queues blueprint and stubs the onboarding.
    # The request is unsigned; a stack with a signing key set must not 403 it.
    monkeypatch.delenv('SIGNALWIRE_SIGNING_KEY', raising=False)
    from app.models import Workspace
    from app.tenancy import DEFAULT_WORKSPACE_ID
    if db.session.get(Workspace, DEFAULT_WORKSPACE_ID) is None:
        db.session.add(Workspace(id=DEFAULT_WORKSPACE_ID, name='Default'))
        db.session.commit()
    db.session.add(Queue(workspace_id=DEFAULT_WORKSPACE_ID, slug='vip', display_name='VIP line',
                         default_priority=2))
    db.session.commit()

    resp = app.test_client().post('/api/queues/vip/direct-inbound', json={
        'call': {'call_id': 'sid-direct-1', 'from_number': '+15550007777', 'to_number': '+15550001111'}})

    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    call = Call.query.filter_by(signalwire_call_sid='sid-direct-1').first()
    assert call.ai_context_dict['priority'] == 2

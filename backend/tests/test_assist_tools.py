"""Agent Assist tools: what the sidecar may call, and what the agent sees.

A lookup runs and becomes a panel in the agent's widget. A tool that changes
something waits for the agent's confirm and runs once. Turning Assist off
takes the panels with it.
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.models import Call, User, Workspace
from app.models.mcp_gateway_config import McpGatewayConfig
from app.services import assist_tools, coach
from app.utils.jwt_utils import generate_tokens

from test_coach_sidecar import FakeRedis


class HashRedis(FakeRedis):
    def __init__(self):
        super().__init__()
        self.hashes = {}

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def expire(self, *_args):
        pass

    def delete(self, *keys):
        super().delete(*keys)
        for key in keys:
            self.hashes.pop(key, None)


TOOLS = [
    {'name': 'get_order', 'description': 'Fetch an order.',
     'inputSchema': {'type': 'object', 'properties': {'order_id': {'type': 'integer'}}, 'required': ['order_id']}},
    {'name': 'start_return', 'description': 'Open a return.',
     'inputSchema': {'type': 'object',
                     'properties': {'order_id': {'type': 'integer'}, 'reason': {'type': 'string'}},
                     'required': ['order_id', 'reason']}},
    {'name': 'lookup_kb', 'description': 'Shadows the built-in.', 'inputSchema': {'type': 'object'}},
]


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        pass


@pytest.fixture()
def assist(monkeypatch):
    redis = HashRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    monkeypatch.setenv('COACH_ENABLED', 'true')
    monkeypatch.delenv('DEMO_MODE', raising=False)

    calls = []      # tool calls that reached the gateway
    state = {'fail': False, 'result': {'found': True, 'order_id': 17, 'status': 'delivered'}}

    def fake_request(row, method, path, **kwargs):
        if path == '/services':
            return FakeResponse({'shop': {'enabled': True}})
        if path == '/services/shop/tools':
            return FakeResponse({'tools': TOOLS})
        if state['fail']:
            raise RuntimeError('gateway down')
        body = kwargs['json']
        calls.append((body['tool'], body['arguments']))
        return FakeResponse({'result': state['result']})

    monkeypatch.setattr(assist_tools, '_gateway_request', fake_request)

    emitted = []
    import app as app_module
    monkeypatch.setattr(app_module.socketio, 'emit', lambda event, payload, room=None: emitted.append((event, payload, room)))

    from app.services import call_transport
    monkeypatch.setattr(call_transport, 'detach_sidecar', lambda call: None)

    from app.api import calls_bp
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='assist-tools-secret', SECRET_KEY='assist-tools-secret',
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1), JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
        TESTING=True,
    )
    db.init_app(app)
    app.register_blueprint(calls_bp, url_prefix='/api/calls')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Tools WS')
        other_ws = Workspace(name='Other WS')
        db.session.add_all([ws, other_ws])
        db.session.flush()
        agent = User(workspace_id=ws.id, email='agent@example.test', password_hash='x', name='Agent', role='agent')
        stranger = User(workspace_id=ws.id, email='other@example.test', password_hash='x', name='Other', role='agent')
        db.session.add_all([agent, stranger])
        db.session.flush()
        db.session.add_all([
            McpGatewayConfig(workspace_id=ws.id, name='Shop', gateway_url='http://shop.example',
                             auth_type='none', bound_agent_ids=['assist'], enabled=True),
            # Not bound to Assist, and another workspace's: neither may be used.
            McpGatewayConfig(workspace_id=ws.id, name='Agents only', gateway_url='http://agents.example',
                             auth_type='none', bound_agent_ids=['support-ai'], enabled=True),
            McpGatewayConfig(workspace_id=other_ws.id, name='Theirs', gateway_url='http://theirs.example',
                             auth_type='none', bound_agent_ids=['assist'], enabled=True),
        ])
        call = Call(workspace_id=ws.id, signalwire_call_sid='call-tools-1', user_id=agent.id,
                    assigned_agent_id=agent.id, from_number='+12025550145', destination='+15550001111', destination_type='phone', direction='inbound',
                    status='active', created_at=datetime.utcnow())
        db.session.add(call)
        db.session.commit()
        yield {
            'app': app, 'client': app.test_client(), 'call_id': call.id, 'ws': ws.id,
            'calls': calls, 'emitted': emitted, 'state': state, 'redis': redis,
            'agent': {'Authorization': f"Bearer {generate_tokens(agent.id)['access_token']}"},
            'stranger': {'Authorization': f"Bearer {generate_tokens(stranger.id)['access_token']}"},
        }


def _call(assist):
    return db.session.get(Call, assist['call_id'])


def test_which_tools_wait_for_the_agent():
    assert not assist_tools.needs_confirm('get_order')
    assert not assist_tools.needs_confirm('list_recent_orders')
    assert not assist_tools.needs_confirm('track_shipment')
    assert assist_tools.needs_confirm('start_return')
    # Not plainly a read: it waits.
    assert assist_tools.needs_confirm('process_order')
    assert assist_tools.needs_confirm('')


def test_a_panel_is_named_for_what_it_shows():
    assert assist_tools.panel_title('get_order', {'order_id': 17}) == 'Order 17'
    assert assist_tools.panel_title('track_shipment', {'order_id': 17}) == 'Shipment'
    assert assist_tools.panel_title('list_recent_orders', {'customer_id': 8}) == 'Recent orders'
    assert assist_tools.panel_title('find_customer_by_phone', {'phone': '+12025550145'}) == 'Customer'
    assert assist_tools.panel_title('start_return', {'order_id': 17, 'reason': 'x'}) == 'Start return'


def test_arguments_are_held_to_the_schema():
    schema = TOOLS[1]['inputSchema']
    args, missing = assist_tools.clean_arguments(schema, {'order_id': '17', 'reason': ' broken ', 'refund': 999})
    assert args == {'order_id': 17, 'reason': 'broken'} and missing == []
    args, missing = assist_tools.clean_arguments(schema, {'order_id': 'seventeen'})
    assert args == {} and missing == ['order_id', 'reason']
    assert assist_tools.clean_arguments(schema, 'nonsense') == ({}, ['order_id', 'reason'])


def test_only_this_workspaces_assist_gateways_offer_tools(assist):
    names = [t['name'] for t in assist_tools.list_tools(assist['ws'], fresh=True)]
    # The gateway's lookup_kb would shadow the built-in one: left out.
    assert names == ['get_order', 'start_return']
    functions = assist_tools.swaig_functions(assist['ws'], 'https://host.example')
    assert [f['function'] for f in functions] == names
    assert all('/api/webhooks/coach/tool' in f['web_hook_url'] for f in functions)
    section = assist_tools.prompt_section(functions, _call(assist))
    assert 'start_return' in section and '+12025550145' in section
    assert assist_tools.prompt_section([], _call(assist)) == ''


def test_a_lookup_runs_and_opens_a_panel(assist):
    reply = assist_tools.run_for_sidecar(_call(assist), 'get_order', {'order_id': '17'})
    assert assist['calls'] == [('get_order', {'order_id': 17})]
    assert '"order_id":17' in reply
    panels = assist_tools.list_panels('call-tools-1')
    assert [(p['title'], p['kind'], p['status']) for p in panels] == [('Order 17', 'result', 'done')]
    events = [e for e in assist['emitted'] if e[0] == 'assist_panel']
    # To the call's page and to the agent.
    assert {e[2] for e in events} == {'call-tools-1', str(_call(assist).assigned_agent_id)}

    # Asked again: the same panel, not a second one.
    assist_tools.run_for_sidecar(_call(assist), 'get_order', {'order_id': 17})
    assert len(assist_tools.list_panels('call-tools-1')) == 1


def test_a_lookup_that_cannot_run_says_so_and_opens_nothing(assist):
    call = _call(assist)
    assert 'not available' in assist_tools.run_for_sidecar(call, 'delete_everything', {})
    assert 'order_id is needed' in assist_tools.run_for_sidecar(call, 'get_order', {})
    assist['state']['fail'] = True
    assert 'failed' in assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17})
    assert assist_tools.list_panels('call-tools-1') == []


def test_an_action_waits_for_the_agent_and_runs_once(assist):
    call = _call(assist)
    reply = assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Will not pair'})
    assert 'NOT' in reply
    assert assist['calls'] == []                     # nothing ran
    panel, = assist_tools.list_panels('call-tools-1')
    assert (panel['kind'], panel['status']) == ('action', 'waiting')

    url = f"/api/calls/{assist['call_id']}/assist/panels/{panel['id']}"
    # Another agent cannot confirm it.
    assert assist['client'].post(f'{url}/confirm', headers=assist['stranger']).status_code == 403
    assist['state']['result'] = {'ok': True, 'rma': 'RMA-1'}
    done = assist['client'].post(f'{url}/confirm', headers=assist['agent'])
    assert done.status_code == 200 and done.get_json()['panel']['status'] == 'confirmed'
    assert assist['calls'] == [('start_return', {'order_id': 17, 'reason': 'Will not pair'})]

    # A second click does not run it again, and neither does the model.
    assert assist['client'].post(f'{url}/confirm', headers=assist['agent']).status_code == 409
    assert 'already confirmed' in assist_tools.run_for_sidecar(
        call, 'start_return', {'order_id': 17, 'reason': 'Will not pair'})
    assert len(assist['calls']) == 1


def test_a_refused_action_can_be_tried_again(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels('call-tools-1')
    assist['state']['result'] = {'ok': False, 'error': 'Outside the return window'}
    refused, error = assist_tools.confirm_panel(call, panel['id'])
    assert error is None and refused['status'] == 'failed'
    assert refused['error'] == 'Outside the return window'
    assist['state']['result'] = {'ok': True}
    again, _ = assist_tools.confirm_panel(call, panel['id'])
    assert again['status'] == 'confirmed'


def test_not_now_keeps_the_panel_and_runs_nothing(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels('call-tools-1')
    url = f"/api/calls/{assist['call_id']}/assist/panels/{panel['id']}"
    assert assist['client'].post(f'{url}/dismiss', headers=assist['agent']).get_json()['panel']['status'] == 'dismissed'
    assert assist['client'].post(f'{url}/confirm', headers=assist['agent']).status_code == 409
    assert assist['calls'] == []


def test_panels_survive_a_reload_and_go_when_assist_is_turned_off(assist):
    assist_tools.run_for_sidecar(_call(assist), 'get_order', {'order_id': 17})
    listing = f"/api/calls/{assist['call_id']}/assist/panels"
    assert len(assist['client'].get(listing, headers=assist['agent']).get_json()['panels']) == 1
    assert assist['client'].get(listing, headers=assist['stranger']).status_code == 403

    coach._set_attached_state('call-tools-1', 'auto', _call(assist).assigned_agent_id, 'g1')
    off = assist['client'].post(f"/api/calls/{assist['call_id']}/coach/detach", headers=assist['agent'])
    assert off.status_code == 200
    assert assist['client'].get(listing, headers=assist['agent']).get_json()['panels'] == []
    assert any(e[0] == 'assist_panels_cleared' for e in assist['emitted'])

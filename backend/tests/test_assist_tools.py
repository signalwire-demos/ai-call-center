"""Agent Assist tools: what the sidecar may call, and what the agent sees.

A lookup runs and becomes a panel in the agent's widget. A tool that changes
something waits for the agent's confirm and runs once. Turning Assist off
takes the panels with it.
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.models import Call, Queue, User, Workspace
from app.models.mcp_gateway_config import McpGatewayConfig
from app.services import assist_sidecars, assist_tools, coach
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

    def hdel(self, key, *fields):
        for field in fields:
            self.hashes.get(key, {}).pop(field, None)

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
    monkeypatch.setattr(call_transport, 'detach_sidecar',
                        lambda call: coach.clear_attached_state(call.signalwire_call_sid))

    from app.api import calls_bp
    from app.api.admin import admin_bp
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='assist-tools-secret', SECRET_KEY='assist-tools-secret',
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1), JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
        TESTING=True,
    )
    db.init_app(app)
    app.register_blueprint(calls_bp, url_prefix='/api/calls')
    app.register_blueprint(admin_bp, url_prefix='/api/admin')
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Tools WS')
        other_ws = Workspace(name='Other WS')
        db.session.add_all([ws, other_ws])
        db.session.flush()
        agent = User(workspace_id=ws.id, email='agent@example.test', password_hash='x', name='Agent', role='agent')
        stranger = User(workspace_id=ws.id, email='other@example.test', password_hash='x', name='Other', role='agent')
        admin = User(workspace_id=ws.id, email='admin@example.test', password_hash='x', name='Admin', role='admin')
        db.session.add_all([agent, stranger, admin])
        db.session.add_all([
            Queue(workspace_id=ws.id, slug='support', display_name='Support'),
            Queue(workspace_id=ws.id, slug='sales', display_name='Sales'),
        ])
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
                    assigned_agent_id=agent.id, queue_id='support', from_number='+12025550145', destination='+15550001111', destination_type='phone', direction='inbound',
                    status='active', created_at=datetime.utcnow())
        db.session.add(call)
        db.session.commit()
        # Assist is on for the call, as after the agent's rail attached it.
        coach._set_attached_state('call-tools-1', 'auto', agent.id, 'g1')
        assist_tools.pin_tools('call-tools-1', 'g1', assist_tools.tools_for(ws.id))
        yield {
            'app': app, 'client': app.test_client(), 'call_id': call.id, 'ws': ws.id,
            'calls': calls, 'emitted': emitted, 'state': state, 'redis': redis,
            'agent': {'Authorization': f"Bearer {generate_tokens(agent.id)['access_token']}"},
            'stranger': {'Authorization': f"Bearer {generate_tokens(stranger.id)['access_token']}"},
            'admin': {'Authorization': f"Bearer {generate_tokens(admin.id)['access_token']}"},
        }


CONTROLS = ['hold_call', 'start_recording', 'start_translation', 'create_callback']


def _call(assist):
    return db.session.get(Call, assist['call_id'])


def _reattach(assist, generation, agent_id=None):
    """A new attach on the call: a change of mode, or another agent's."""
    call = _call(assist)
    previous = coach.get_attached_state('call-tools-1')
    agent_id = agent_id or call.assigned_agent_id
    coach._set_attached_state('call-tools-1', 'auto', agent_id, generation)
    assist_tools.pin_tools('call-tools-1', generation, assist_tools.tools_for(
        assist['ws'], assist_sidecars.resolve_for_call(call)))
    assist_tools.session_started('call-tools-1', generation, previous=previous, agent_id=agent_id)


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
    # Then the call controls, which every workspace has.
    assert names == ['get_order', 'start_return'] + CONTROLS
    tools = assist_tools.tools_for(assist['ws'])
    functions = assist_tools.swaig_functions(tools, 'https://host.example')
    assert [f['function'] for f in functions] == names
    assert all('/api/webhooks/coach/tool' in f['web_hook_url'] for f in functions)
    section = assist_tools.prompt_section(tools, _call(assist))
    assert 'start_return' in section and '+12025550145' in section
    assert assist_tools.prompt_section([], _call(assist)) == ''


def test_a_lookup_runs_and_opens_a_panel(assist):
    reply = assist_tools.run_for_sidecar(_call(assist), 'get_order', {'order_id': '17'})
    assert assist['calls'] == [('get_order', {'order_id': 17})]
    assert '"order_id":17' in reply
    panels = assist_tools.list_panels(_call(assist))
    assert [(p['title'], p['kind'], p['status']) for p in panels] == [('Order 17', 'result', 'done')]
    events = [e for e in assist['emitted'] if e[0] == 'assist_panel']
    # To the agent whose Assist this is, and not to the call's room: people
    # who can read the transcript there have no claim on the order system.
    assert {e[2] for e in events} == {str(_call(assist).assigned_agent_id)}

    # Asked again: the same panel, not a second one.
    assist_tools.run_for_sidecar(_call(assist), 'get_order', {'order_id': 17})
    assert len(assist_tools.list_panels(_call(assist))) == 1


def test_a_lookup_that_cannot_run_says_so_and_opens_nothing(assist):
    call = _call(assist)
    assert 'not available' in assist_tools.run_for_sidecar(call, 'delete_everything', {})
    assert 'order_id is needed' in assist_tools.run_for_sidecar(call, 'get_order', {})
    assist['state']['fail'] = True
    assert 'failed' in assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17})
    assert assist_tools.list_panels(_call(assist)) == []


def test_an_action_waits_for_the_agent_and_runs_once(assist):
    call = _call(assist)
    reply = assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Will not pair'})
    assert 'NOT' in reply
    assert assist['calls'] == []                     # nothing ran
    panel, = assist_tools.list_panels(_call(assist))
    assert (panel['kind'], panel['status']) == ('action', 'waiting')

    url = f"/api/calls/{assist['call_id']}/assist/panels/{panel['id']}"
    # Another agent cannot confirm it.
    assert assist['client'].post(f'{url}/confirm', headers=assist['stranger'], json={'prep': panel['prep']}).status_code == 403
    assist['state']['result'] = {'ok': True, 'rma': 'RMA-1'}
    done = assist['client'].post(f'{url}/confirm', headers=assist['agent'], json={'prep': panel['prep']})
    assert done.status_code == 200 and done.get_json()['panel']['status'] == 'confirmed'
    assert assist['calls'] == [('start_return', {'order_id': 17, 'reason': 'Will not pair'})]

    # A second click does not run it again, and neither does the model.
    assert assist['client'].post(f'{url}/confirm', headers=assist['agent'], json={'prep': panel['prep']}).status_code == 409
    assert 'already confirmed' in assist_tools.run_for_sidecar(
        call, 'start_return', {'order_id': 17, 'reason': 'Will not pair'})
    assert len(assist['calls']) == 1


def test_a_refused_action_can_be_tried_again(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(_call(assist))
    assist['state']['result'] = {'ok': False, 'error': 'Outside the return window'}
    refused, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error is None and refused['status'] == 'failed'
    assert refused['error'] == 'Outside the return window'
    assist['state']['result'] = {'ok': True}
    again, _ = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert again['status'] == 'confirmed'


def test_not_now_keeps_the_panel_and_runs_nothing(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(_call(assist))
    url = f"/api/calls/{assist['call_id']}/assist/panels/{panel['id']}"
    assert assist['client'].post(f'{url}/dismiss', headers=assist['agent']).get_json()['panel']['status'] == 'dismissed'
    assert assist['client'].post(f'{url}/confirm', headers=assist['agent'], json={'prep': panel['prep']}).status_code == 409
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


# --- Sidecars: versions of Assist an admin sets up ---------------------------

def _sidecar(assist, **fields):
    sidecar, errors, status = assist_sidecars.save(assist['ws'], fields, known_queues=['support', 'sales'])
    assert errors == [] and status == 200, errors
    return sidecar


def test_a_call_uses_its_queues_sidecar_then_the_default(assist):
    call = _call(assist)
    assert assist_sidecars.resolve_for_call(call) is None
    _sidecar(assist, name='Everything else', is_default=True)
    assert assist_sidecars.resolve_for_call(call)['name'] == 'Everything else'
    _sidecar(assist, name='Support desk', queue_slugs=['support'])
    assert assist_sidecars.resolve_for_call(call)['name'] == 'Support desk'
    # A call in a queue that picked none, and a call with no queue.
    assert assist_sidecars.resolve_for_call(call, 'sales')['name'] == 'Everything else'
    call.queue_id = None
    assert assist_sidecars.resolve_for_call(call)['name'] == 'Everything else'


def test_a_sidecar_decides_each_tool(assist):
    call = _call(assist)
    _sidecar(assist, name='Read only', queue_slugs=['support'], tools={'start_return': 'off'})
    tools = assist_tools.tools_for(assist['ws'], assist_sidecars.resolve_for_call(call))
    assert [t['name'] for t in tools] == ['get_order'] + CONTROLS
    # Off is off even if the model asks anyway.
    assert 'not available' in assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'x'})
    assert assist['calls'] == []

    # The other way round: a lookup that waits, an action that runs at once.
    _sidecar(assist, name='Trusted', queue_slugs=['support'],
             tools={'get_order': 'confirm', 'start_return': 'auto'})
    assert 'NOT' in assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17})
    assert assist['calls'] == []
    # start_return was given to this call as something that waits. Settings
    # changed mid-call do not let it start running by itself.
    assert 'NOT' in assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    assert assist['calls'] == []
    # The next time Assist starts, it does.
    _reattach(assist, 'g2')
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 18, 'reason': 'Late'})
    assert assist['calls'] == [('start_return', {'order_id': 18, 'reason': 'Late'})]
    section = assist_tools.prompt_section(
        assist_tools.tools_for(assist['ws'], assist_sidecars.resolve_for_call(call)), call)
    assert 'These change something: get_order.' in section


def test_a_tool_turned_off_cannot_be_confirmed_afterwards(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(_call(assist))
    _sidecar(assist, name='Read only', is_default=True, tools={'start_return': 'off'})
    failed, _ = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert failed['status'] == 'failed' and assist['calls'] == []


def test_the_scope_reaches_the_sidecars_prompt(assist, monkeypatch):
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'signed_webhook_url', lambda url: url)
    call = _call(assist)
    agent = db.session.get(User, call.assigned_agent_id)
    _sidecar(assist, name='Returns desk', queue_slugs=['support'],
             scope='Only help with returns and refunds. Never suggest an upsell.')
    params = coach.build_sidecar_start_params(agent, call=call, mode='auto', queue_slug='support',
                                              base_url='https://host.example', generation='g1')
    assert 'Never suggest an upsell.' in params['prompt']
    assert 'BUSINESS TOOLS' in params['prompt']
    assert [f['function'] for f in params['SWAIG']['functions']] == ['lookup_kb', 'get_order', 'start_return'] + CONTROLS
    assert assist_sidecars.scope_prompt(None) == '' and assist_sidecars.scope_prompt({'scope': '  '}) == ''


def test_one_sidecar_per_queue_and_one_default(assist):
    first = _sidecar(assist, name='First', queue_slugs=['support', 'sales'], is_default=True)
    second = _sidecar(assist, name='Second', queue_slugs=['support'], is_default=True)
    by_name = {s['name']: s for s in assist_sidecars.list_all(assist['ws'])}
    assert by_name['First']['queue_slugs'] == ['sales'] and by_name['First']['is_default'] is False
    assert by_name['Second']['queue_slugs'] == ['support'] and by_name['Second']['is_default'] is True
    assert first['id'] != second['id']


def test_what_an_admin_cannot_save(assist):
    def errors(**fields):
        return assist_sidecars.save(assist['ws'], fields, known_queues=['support'])[1]
    assert errors(scope='no name')
    assert errors(name='  ')
    assert errors(name='Has a queue', queue_slugs=['nowhere'])
    assert errors(name='Bad tool', tools={'get_order': 'sometimes'})
    assert errors(name='Long', scope='x' * (assist_sidecars.MAX_SCOPE_CHARS + 1))
    _sidecar(assist, name='Taken')
    assert errors(name='taken')
    assert assist_sidecars.list_all(assist['ws']) and len(assist_sidecars.list_all(assist['ws'])) == 1


def test_the_settings_api_round_trip(assist):
    client, admin = assist['client'], assist['admin']
    listing = client.get('/api/admin/assist-sidecars', headers=admin).get_json()
    assert listing['sidecars'] == []
    assert [(t['name'], t['default']) for t in listing['tools']] == (
        [('get_order', 'auto'), ('start_return', 'confirm')] + [(name, 'confirm') for name in CONTROLS])
    assert [q['slug'] for q in listing['queues']] == ['sales', 'support']
    # Agents are not on the admin surface.
    assert client.get('/api/admin/assist-sidecars', headers=assist['agent']).status_code == 403

    made = client.post('/api/admin/assist-sidecars', headers=admin,
                       json={'name': 'Support desk', 'scope': 'Returns first.', 'queue_slugs': ['support']})
    assert made.status_code == 200
    sid = made.get_json()['sidecar']['id']
    assert client.post('/api/admin/assist-sidecars', headers=admin, json={'scope': 'x'}).status_code == 400
    changed = client.put(f'/api/admin/assist-sidecars/{sid}', headers=admin, json={'tools': {'start_return': 'off'}})
    assert changed.get_json()['sidecar'] == {**made.get_json()['sidecar'], 'tools': {'start_return': 'off'},
                                             'updated_at': changed.get_json()['sidecar']['updated_at']}
    assert client.put('/api/admin/assist-sidecars/9999', headers=admin, json={'name': 'x'}).status_code == 404
    assert client.delete(f'/api/admin/assist-sidecars/{sid}', headers=admin).get_json()['sidecars'] == []
    assert client.delete(f'/api/admin/assist-sidecars/{sid}', headers=admin).status_code == 404


def test_the_sidecar_is_told_what_the_agent_did(assist, monkeypatch):
    told = []
    from app.services import signalwire_api

    class Api:
        def poke_ai_sidecar(self, sid, text):
            told.append((sid, text))
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: Api())
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(call)
    assist['state']['result'] = {'ok': True, 'rma_number': 'RMA-1'}
    assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert len(told) == 1 and told[0][0] == 'call-tools-1'
    assert told[0][1].startswith('[AGENT ACTION] The agent confirmed start_return') and 'RMA-1' in told[0][1]
    assert '[AGENT ACTION]' in assist_tools.prompt_section(assist_tools.tools_for(assist['ws']), call)


# --- One Assist session at a time --------------------------------------------

def test_confirm_runs_under_a_lock_or_not_at_all(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(call)
    # Another confirm of the same action is under way.
    assist['redis'].set(f"assist:confirm:call-tools-1:{panel['id']}", '1')
    _same, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error and assist['calls'] == []
    assist['redis'].delete(f"assist:confirm:call-tools-1:{panel['id']}")

    # The lock cannot be taken (Redis refuses): nothing runs.
    real_set = assist['redis'].set

    def broken_set(key, *args, **kwargs):
        if key.startswith('assist:confirm:'):
            raise RuntimeError('redis down')
        return real_set(key, *args, **kwargs)
    assist['redis'].set = broken_set
    _same, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error and assist['calls'] == []
    assist['redis'].set = real_set

    # While it runs it is marked running, so a second read cannot find it waiting.
    seen = []
    real_request = assist_tools._gateway_request

    def watching(row, method, path, **kwargs):
        if path.endswith('/call'):
            seen.append(assist_tools.get_panel('call-tools-1', panel['id'])['status'])
        return real_request(row, method, path, **kwargs)
    assist_tools._gateway_request = watching
    try:
        assist['state']['result'] = {'ok': True}
        done, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    finally:
        assist_tools._gateway_request = real_request
    assert error is None and done['status'] == 'confirmed' and seen == ['running']
    assert len(assist['calls']) == 1


def test_nothing_from_a_stopped_assist_is_shown_run_or_confirmed(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'}, generation='g1')
    panel, = assist_tools.list_panels(call)

    # Assist is turned off. A tool call that was already on its way arrives.
    coach.clear_attached_state('call-tools-1')
    assert 'no longer on' in assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17}, generation='g1')
    assert assist_tools.list_panels(call) == []
    _same, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error and 'no longer on' in error and assist['calls'] == []

    # Another agent's Assist starts on the call: the first one's work is
    # not theirs to see or confirm, and its late requests still do nothing.
    _reattach(assist, 'g2', agent_id=9999)
    assert assist_tools.list_panels(call) == []
    assert 'no longer on' in assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17}, generation='g1')
    assert assist['client'].post(
        f"/api/calls/{assist['call_id']}/assist/panels/{panel['id']}/confirm",
        headers=assist['agent']).status_code in (404, 409)
    assert assist['calls'] == []


def test_a_change_of_mode_keeps_what_was_prepared(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    _reattach(assist, 'g2')
    panel, = assist_tools.list_panels(call)
    assist['state']['result'] = {'ok': True}
    done, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error is None and done['status'] == 'confirmed'


def test_a_confirm_runs_the_tool_it_was_prepared_for(assist):
    """The name is not the tool: a waiting action is for one gateway and
    service, and a tool taken off that gateway's filter stops at once."""
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(call)
    assert panel['service'] == 'shop' and panel['gateway_id']
    row = McpGatewayConfig.query.filter_by(name='Shop').first()
    row.services_filter = [{'name': 'shop', 'tools': ['get_order']}]
    db.session.commit()
    failed, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error is None and failed['status'] == 'failed' and assist['calls'] == []
    # A lookup taken off the filter stops too, though the tool list is cached.
    row.services_filter = [{'name': 'shop', 'tools': []}]
    db.session.commit()
    assert 'not available' in assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17}) \
        or 'failed' in assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17})
    assert assist['calls'] == []


def test_a_confirm_is_for_the_preparation_that_was_on_screen(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    first, = assist_tools.list_panels(call)
    # No preparation named, or the wrong one: nothing runs.
    assert assist_tools.confirm_panel(call, first['id'])[1]
    assert assist_tools.confirm_panel(call, first['id'], 'something-else')[1]
    # Assist stops and starts again, and prepares the same thing: same
    # panel id, a new preparation. The click meant for the first is refused.
    coach.clear_attached_state('call-tools-1')
    _reattach(assist, 'g2')
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    second, = assist_tools.list_panels(call)
    assert second['id'] == first['id'] and second['prep'] != first['prep']
    assert assist_tools.confirm_panel(call, first['id'], first['prep'])[1]
    assert assist['calls'] == []
    assist['state']['result'] = {'ok': True}
    done, error = assist_tools.confirm_panel(call, second['id'], second['prep'])
    assert error is None and done['status'] == 'confirmed'


def test_a_confirm_that_finishes_during_a_change_of_mode_lands_in_the_new_session(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(call)
    real_request = assist_tools._gateway_request

    def switching(row, method, path, **kwargs):
        if path.endswith('/call'):
            _reattach(assist, 'g2')        # the agent changes mode while it runs
        return real_request(row, method, path, **kwargs)
    assist_tools._gateway_request = switching
    try:
        assist['state']['result'] = {'ok': True}
        done, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    finally:
        assist_tools._gateway_request = real_request
    assert error is None and done['status'] == 'confirmed' and done['generation'] == 'g2'
    assert [(p['status']) for p in assist_tools.list_panels(call)] == ['confirmed']
    assert 'already confirmed' in assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})


def test_a_late_stop_clears_only_its_own_session(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 17})
    coach.clear_attached_state('call-tools-1')
    _reattach(assist, 'g2', agent_id=call.assigned_agent_id)   # previous is gone: nothing carried
    assist_tools.run_for_sidecar(call, 'get_order', {'order_id': 18})
    assist['emitted'].clear()
    assist_tools.clear_panels(call, generation='g1')            # g1's stop, reported late
    assert [p['title'] for p in assist_tools.list_panels(call)] == ['Order 18']
    assert not any(e[0] == 'assist_panels_cleared' for e in assist['emitted'])
    assist_tools.clear_panels(call, generation='g2')
    assert assist_tools.list_panels(call) == []


def test_what_is_sent_is_checked_against_the_tool_as_it_is_now(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_return', {'order_id': 17, 'reason': 'Late'})
    panel, = assist_tools.list_panels(call)
    # The gateway now requires one more value than when this was prepared.
    TOOLS[1]['inputSchema']['properties']['method'] = {'type': 'string'}
    TOOLS[1]['inputSchema']['required'].append('method')
    try:
        assist_tools.list_tools(assist['ws'], fresh=True)
        failed, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
        assert error is None and failed['status'] == 'failed' and assist['calls'] == []
    finally:
        TOOLS[1]['inputSchema']['properties'].pop('method')
        TOOLS[1]['inputSchema']['required'].remove('method')


# --- Call controls -----------------------------------------------------------

def test_a_call_control_is_offered_as_one_click_and_done_by_the_desktop(assist):
    call = _call(assist)
    answer = assist_tools.run_for_sidecar(call, 'hold_call', {})
    assert 'NOT been done' in answer
    panel, = assist_tools.list_panels(call)
    assert (panel['kind'], panel['control'], panel['status']) == ('control', 'hold', 'waiting')
    url = f"/api/calls/{assist['call_id']}/assist/panels/{panel['id']}"
    # The click takes it on (once), and nothing is sent to a gateway.
    taken = assist['client'].post(f'{url}/confirm', headers=assist['agent'], json={'prep': panel['prep']})
    assert taken.status_code == 200 and taken.get_json()['panel']['status'] == 'running'
    assert assist['client'].post(f'{url}/confirm', headers=assist['agent'],
                                 json={'prep': panel['prep']}).status_code == 409
    assert assist['calls'] == []
    # The desktop says what became of it.
    done = assist['client'].post(f'{url}/done', headers=assist['agent'], json={'prep': panel['prep'], 'ok': True})
    assert done.get_json()['panel']['status'] == 'confirmed'
    # Later in the call the agent holds again: a new offer, not a refusal.
    assert 'NOT been done' in assist_tools.run_for_sidecar(call, 'hold_call', {})
    assert 'already with the agent' in assist_tools.run_for_sidecar(call, 'hold_call', {})


def test_a_sidecar_can_let_assist_do_a_call_control_without_asking(assist):
    assist_sidecars.save(assist['ws'], {'name': 'Hands on', 'is_default': True,
                                        'tools': {'hold_call': 'auto', 'start_recording': 'off'}},
                         known_queues=['support', 'sales'])
    _reattach(assist, 'g2')
    call = _call(assist)
    assert 'doing it now' in assist_tools.run_for_sidecar(call, 'hold_call', {})
    panel, = assist_tools.list_panels(call)
    assert panel['status'] == 'auto'
    assert 'not available' in assist_tools.run_for_sidecar(call, 'start_recording', {})
    # A desktop that fails to do it says so, and it can be tried again.
    assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    failed = assist_tools.finish_control(call, panel['id'], panel['prep'], False, 'You are not on this call.')
    assert failed['status'] == 'failed' and failed['error'] == 'You are not on this call.'


def test_translation_is_not_offered_when_it_is_already_on(assist):
    call = _call(assist)
    assert 'needed' in assist_tools.run_for_sidecar(call, 'start_translation', {})
    assert 'NOT been done' in assist_tools.run_for_sidecar(call, 'start_translation', {'caller_language': 'es-ES'})
    panel, = assist_tools.list_panels(call)
    assert panel['title'] == 'Translate (Spanish)'
    # The agent turns it on themselves before clicking the card.
    assist['redis'].set(f'translate:{call.id}', '1')
    _same, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error == 'Translation is already on.'
    assert 'already on' in assist_tools.run_for_sidecar(call, 'start_translation', {'caller_language': 'fr-FR'})
    assert len(assist_tools.list_panels(call)) == 1
    # Stopped later in the call: it can be offered again, in another language too.
    assist['redis'].delete(f'translate:{call.id}')
    assert 'NOT been done' in assist_tools.run_for_sidecar(call, 'start_translation', {'caller_language': 'fr-FR'})
    assert assist_tools.list_panels(call)[0]['title'] == 'Translate (French)'
    assert 'CALL CONTROLS' in assist_tools.prompt_section(assist_tools.tools_for(assist['ws']), call)


def test_assist_can_offer_a_callback(assist):
    call = _call(assist)
    assert 'needed' in assist_tools.run_for_sidecar(call, 'create_callback', {})
    assert 'NOT been done' in assist_tools.run_for_sidecar(
        call, 'create_callback', {'reason': 'Replacement earbuds are out of stock until Friday.'})
    panel, = assist_tools.list_panels(call)
    assert (panel['control'], panel['title'], panel['status']) == ('callback', 'Callback', 'waiting')
    assert panel['args']['reason'] == 'Replacement earbuds are out of stock until Friday.'
    assert panel['args']['phone_number'] == call.customer_number
    # The same offer reworded is still the one card.
    assert 'already with the agent' in assist_tools.run_for_sidecar(call, 'create_callback', {'reason': 'Out of stock.'})
    assert len(assist_tools.list_panels(call)) == 1


def test_a_control_the_desktop_never_reported_on_can_be_tried_again(assist, monkeypatch):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'start_recording', {})
    panel, = assist_tools.list_panels(call)
    assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert assist_tools.list_panels(call)[0]['status'] == 'running'
    monkeypatch.setattr(assist_tools, '_CLAIM_STALE_S', -1)
    stale, = assist_tools.list_panels(call)
    assert stale['status'] == 'failed' and 'try again' in stale['error']
    again, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'])
    assert error is None and again['status'] == 'running'


def test_an_automatic_claim_cannot_stand_in_for_the_agents_click(assist):
    call = _call(assist)
    assist_tools.run_for_sidecar(call, 'hold_call', {})          # needs a click
    panel, = assist_tools.list_panels(call)
    _same, error = assist_tools.confirm_panel(call, panel['id'], panel['prep'], automatic=True)
    assert error == 'That needs your click.' and assist_tools.list_panels(call)[0]['status'] == 'waiting'

    # Offered as "runs at once", then the workspace changes its mind.
    sidecar, _errors, _status = assist_sidecars.save(assist['ws'], {'name': 'Hands on', 'is_default': True,
                                                  'tools': {'start_recording': 'auto'}},
                                   known_queues=['support', 'sales'])
    _reattach(assist, 'g2')
    assist_tools.run_for_sidecar(call, 'start_recording', {})
    record = next(p for p in assist_tools.list_panels(call) if p['control'] == 'record')
    assert record['status'] == 'auto'
    assist_sidecars.save(assist['ws'], {'name': 'Hands on', 'is_default': True,
                                        'tools': {'start_recording': 'confirm'}},
                         sidecar_id=sidecar['id'], known_queues=['support', 'sales'])
    _same, error = assist_tools.confirm_panel(call, record['id'], record['prep'], automatic=True)
    assert error == 'That needs your click.'
    assert next(p for p in assist_tools.list_panels(call) if p['control'] == 'record')['status'] == 'waiting'


def test_a_gateway_tool_cannot_take_a_call_controls_name(assist):
    TOOLS.append({'name': 'start_recording', 'description': 'A gateway tool by the same name', 'inputSchema': {}})
    try:
        tools = assist_tools.list_tools(assist['ws'], fresh=True)
    finally:
        TOOLS.pop()
    same = [t for t in tools if t['name'] == 'start_recording']
    assert len(same) == 1 and same[0].get('builtin')


def test_translation_goes_into_the_agents_own_language(assist):
    call = _call(assist)
    agent = db.session.get(User, call.assigned_agent_id)
    agent.languages = ['es-ES']
    db.session.commit()
    assert "the agent's own language" in assist_tools.run_for_sidecar(call, 'start_translation', {'caller_language': 'es-ES'})
    # And it is not among the choices the model is given for the caller's.
    published = assist_tools.swaig_functions(assist_tools.tools_for(assist['ws']), 'https://host.example', agent_language='es-ES')
    choices = next(f for f in published if f['function'] == 'start_translation')['parameters']['properties']['caller_language']['enum']
    assert 'es-ES' not in choices and 'en-US' in choices
    assist_tools.run_for_sidecar(call, 'start_translation', {'caller_language': 'fr-FR'})
    panel, = assist_tools.list_panels(call)
    assert panel['args'] == {'caller_language': 'fr-FR', 'agent_language': 'es-ES'}

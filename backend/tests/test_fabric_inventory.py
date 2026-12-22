"""Inventory + prune: ownership rules, address/number references, dry run, id narrowing."""
import pytest

from app.services import fabric_inventory as mod

CUR = 'cur.ngrok-free.app'
OLD = 'old.ngrok-free.app'


class _Http:
    def __init__(self, pages):
        self.pages = pages

    def get(self, path, params=None):
        key = path + ('?' + '&'.join(f'{k}={v}' for k, v in sorted(params.items())) if params else '')
        return self.pages[key]


class _Res:
    def __init__(self, base, pages, addresses=None):
        self._base_path = base
        self._http = _Http(pages)
        self.addresses = addresses or {}
        self.deleted = []

    def list(self, **params):
        return self._http.pages[self._base_path]

    def list_addresses(self, rid):
        if rid == 'boom':
            raise RuntimeError('502')
        page = self.addresses.get(rid, [])
        if isinstance(page, dict):          # multi-page fixture: {'data': [...], 'links': {...}}
            return page
        return {'data': page}

    def delete(self, rid):
        self.deleted.append(rid)


class _Fabric:
    def __init__(self, pages, addresses):
        self.swml_webhooks = _Res('/api/fabric/resources/swml_webhooks', pages, addresses)
        self.cxml_webhooks = _Res('/api/fabric/resources/cxml_webhooks', pages, addresses)
        self.resources = _Res('/api/fabric/resources', pages)


class _Client:
    def __init__(self, pages, addresses):
        self.phone_numbers = _Res('/api/relay/rest/phone_numbers', pages)
        self.fabric = _Fabric(pages, addresses)


def _wh(rid, url, name=None, rtype='swml_webhook'):
    return {'id': rid, 'type': rtype, 'display_name': name or rid,
            rtype: {'primary_request_url': url, 'fallback_request_url': '', 'status_callback_url': ''}}


@pytest.fixture()
def client(monkeypatch):
    pages = {
        '/api/relay/rest/phone_numbers': {'data': [
            {'id': 'n1', 'number': '+15550001', 'call_relay_script_url': f'https://{CUR}/api/swml/initial-call',
             'call_status_callback_url': f'https://u:p@{CUR}/api/webhooks/call-status',
             'calling_handler_resource_id': 'w-bound', 'messaging_handler_resource_id': 'c-bound'},
            {'id': 'n2', 'number': '+15550002', 'call_relay_script_url': f'https://{OLD}/api/swml/out-of-service',
             'calling_handler_resource_id': 'w-old-bound'},
            {'id': 'n3', 'number': '+15550003', 'call_relay_script_url': 'https://other.app.example/oss-model'},
            {'id': 'n4', 'number': '+15550004', 'call_relay_script_url': 'https://yourspace.signalwire.com/relay-bins/x'},
        ], 'links': {}},
        '/api/fabric/resources/swml_webhooks': {'data': [
            _wh('w-bound', f'https://{CUR}/api/swml/initial-call'),                    # current + bound
            _wh('w-old-bound', f'https://{OLD}/api/swml/out-of-service'),              # stale but bound to n2
            _wh('w-orphan', f'https://{OLD}/api/swml/initial-call', name=f'https://u:p@{OLD}/api/swml/initial-call'),  # candidate
            _wh('w-addr', f'https://{OLD}/api/conferences/agent-conference'),          # stale, unbound, named address
            _wh('w-auto', f'https://{OLD}/api/swml/initial-call'),                     # stale, unbound, auto-named address only
            _wh('w-page2', f'https://{OLD}/api/swml/initial-call'),                    # named address on the second page
            _wh('w-page-broken', f'https://{OLD}/api/swml/initial-call'),              # second address page fails
            _wh('w-foreign', f'https://{OLD}/agent'),                                  # not our path
            _wh('w-current-orphan', f'https://{CUR}/api/swml/ai-specialist/sales'),    # current host: never pruned
            _wh('boom', f'https://{OLD}/api/swml/initial-call'),                       # address listing fails
        ], 'links': {}},
        '/api/fabric/resources/cxml_webhooks': {'data': [
            _wh('c-bound', f'https://{CUR}/api/webhooks/sms-inbound', rtype='cxml_webhook'),
            _wh('c-orphan', f'https://{OLD}/api/webhooks/sms-inbound', rtype='cxml_webhook'),  # candidate
        ], 'links': {}},
    }
    pages['/api/fabric/resources/swml_webhooks/w-page2/addresses?page_number=1'] = {
        'data': [{'name': 'ops-named-this', 'type': 'app'}], 'links': {}}
    c = _Client(pages, addresses={
        'w-page2': {'data': [{'name': f'https-{OLD.replace(".", "-")}-api-swml-initial-call', 'type': 'app'}],
                    'links': {'next': '/api/fabric/resources/swml_webhooks/w-page2/addresses?page_number=1'}},
        'w-page-broken': {'data': [{'name': 'untitled-a1b2c3', 'type': 'app'}],
                          'links': {'next': '/api/fabric/resources/swml_webhooks/w-page-broken/addresses?page_number=1'}},
        'w-addr': [{'name': 'agent-conference-swml', 'type': 'app'}],
        'w-auto': [{'name': f'https-{OLD.replace(".", "-")}-api-swml-initial-call-ab12x', 'type': 'app'}],
        'c-orphan': [{'name': 'untitled-cc3f1z', 'type': 'app'}],
    })
    monkeypatch.setattr(mod.sw_client, 'is_configured', lambda: True)
    monkeypatch.setattr(mod.sw_client, 'get_client', lambda: c)
    return c


def test_inventory_managed_numbers_and_other_hosts(client):
    inv = mod.build_inventory(CUR)
    assert inv['current_host'] == CUR
    assert [(m['number'], m['current']) for m in inv['managed_numbers']] == [('+15550001', True), ('+15550002', False)]
    hosts = {h['host']: h for h in inv['other_hosts']}
    assert set(hosts) == {OLD, 'other.app.example'}            # signalwire.com bins are not "other hosts"
    assert hosts[OLD]['numbers'] == 1 and hosts[OLD]['resources'] == 9
    assert hosts['other.app.example'] == {'host': 'other.app.example', 'numbers': 1, 'resources': 0}


def test_prune_candidates_follow_every_rule(client):
    inv = mod.build_inventory(CUR)
    ids = {c['id'] for c in inv['prune_candidates']}
    assert ids == {'w-orphan', 'c-orphan', 'w-auto'}
    # excluded: bound (w-old-bound), named address (w-addr), foreign path (w-foreign),
    # current host (w-current-orphan), address listing failed (boom),
    # named address on the second address page (w-page2), second page unreadable (w-page-broken)
    orphan = next(c for c in inv['prune_candidates'] if c['id'] == 'w-orphan')
    assert orphan['name'] == f'https://***:***@{OLD}/api/swml/initial-call'   # redacted
    assert orphan['path'] == '/api/swml/initial-call' and orphan['host'] == OLD


def test_prune_dry_run_deletes_nothing(client):
    result = mod.prune_stale_resources(CUR)
    assert result['dry_run'] is True and {c['id'] for c in result['candidates']} == {'w-orphan', 'c-orphan', 'w-auto'}
    assert client.fabric.resources.deleted == [] and result['deleted'] == []


def test_prune_apply_deletes_only_recomputed_candidates(client):
    result = mod.prune_stale_resources(CUR, dry_run=False, ids=['w-orphan', 'w-bound', 'nope'])
    assert result['deleted'] == ['w-orphan']                    # w-bound is not a candidate; nope unknown
    assert result['not_candidates'] == ['nope', 'w-bound']
    assert client.fabric.resources.deleted == ['w-orphan']
    assert result['ok'] is True


def test_prune_apply_all_and_error_isolation(client):
    def flaky(rid):
        if rid == 'c-orphan':
            raise RuntimeError('409 in use')
        client.fabric.resources.deleted.append(rid)
    client.fabric.resources.delete = flaky
    result = mod.prune_stale_resources(CUR, dry_run=False)
    assert sorted(result['deleted']) == ['w-auto', 'w-orphan'] and result['ok'] is False
    assert [e['id'] for e in result['errors']] == ['c-orphan']


def test_no_current_host_means_nothing_is_current_and_nothing_is_pruned(client):
    inv = mod.build_inventory(None)
    assert all(m['current'] is False for m in inv['managed_numbers'])
    assert inv['prune_candidates'] == []   # without a known current host we cannot call anything stale


@pytest.mark.parametrize('name,auto', [
    ('https-3855-12-148-187-67-ngrok-free-app-api-swml-initial-call-wiplw', True),
    ('https-d612-2605-a601-908c-dc00-d11a-f4c9-9f5c-d079-ngrok-free-app-api-swml-initial-call', True),
    ('untitled-cc3f1z', True),
    ('agent-conference-swml', False),
    ('sales-line', False),
    ('', False), (None, False),
])
def test_is_auto_address(name, auto):
    assert mod.is_auto_address(name) is auto


def test_prune_endpoint_reads_the_host_fresh_inside_the_lock(monkeypatch):
    import types
    from contextlib import contextmanager
    from flask import Flask, request
    from app.api import admin as admin_api
    from app.services import fabric_lock
    order = []

    @contextmanager
    def _lock(**kw):
        order.append('lock')
        yield
        order.append('unlock')
    monkeypatch.setattr(fabric_lock, 'fabric_url_mutation', _lock)
    monkeypatch.setattr(admin_api, 'get_base_url', lambda fresh=False: order.append(('read', fresh)) or 'https://cur.example')
    monkeypatch.setattr(mod, 'prune_stale_resources',
                        lambda host, dry_run=True, ids=None: order.append(('prune', host, dry_run)) or
                        {'ok': True, 'dry_run': dry_run, 'candidates': [], 'not_candidates': [], 'deleted': [], 'errors': []})
    app = Flask(__name__)
    with app.test_request_context('/api/admin/fabric/prune', method='POST', json={}):
        request.current_user = types.SimpleNamespace(workspace_id=None, role='admin')
        resp = admin_api.prune_fabric_resources.__wrapped__.__wrapped__()
    status = resp[1] if isinstance(resp, tuple) else resp.status_code
    assert status == 200
    assert order == ['lock', ('read', True), ('prune', 'cur.example', True), 'unlock']

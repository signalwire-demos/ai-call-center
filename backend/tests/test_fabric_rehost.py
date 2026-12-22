"""Rehost: explicit field map, host swap semantics, paging, dry-run, redaction, validation."""
import pytest

from app.services import fabric_rehost as mod
from app.services.fabric_sync import is_managed_phone_path

OLD = 'old-1234.ngrok-free.app'
NEW = 'new-5678.ngrok-free.app'


# ---------------------------------------------------------------- unit: URL handling

def test_swap_host_preserves_everything_but_the_host():
    url = f'https://wh_user:s3cret@{OLD}/api/webhooks/call-status?x=1&token=abc#frag'
    assert mod.swap_host(url, OLD, NEW) == f'https://wh_user:s3cret@{NEW}/api/webhooks/call-status?x=1&token=abc#frag'


def test_swap_host_matches_host_and_port_exactly():
    assert mod.swap_host(f'https://{OLD}:8443/x', OLD, NEW) is None          # port differs
    assert mod.swap_host(f'https://{OLD}:8443/x', OLD + ':8443', NEW) == f'https://{NEW}/x'
    assert mod.swap_host(f'https://sub.{OLD}/x', OLD, NEW) is None            # not a suffix match
    assert mod.swap_host(f'https://{OLD.upper()}/x', OLD, NEW) == f'https://{NEW}/x'  # case-insensitive host
    assert mod.swap_host('', OLD, NEW) is None
    assert mod.swap_host('not a url', OLD, NEW) is None


@pytest.mark.parametrize('value,expected', [
    (' New-5678.ngrok-free.app ', 'new-5678.ngrok-free.app'),
    ('https://new-5678.ngrok-free.app', 'new-5678.ngrok-free.app'),
    ('https://new-5678.ngrok-free.app/', 'new-5678.ngrok-free.app'),
    ('example.com:8443', 'example.com:8443'),
])
def test_normalize_host_accepts_hosts_and_bare_origins(value, expected):
    assert mod.normalize_host(value, name='to_host') == expected


@pytest.mark.parametrize('value', [
    '', None, 'https://x.example/api', 'x.example?y=1', 'user@x.example',
    'https://u:p@x.example', 'bad host', 'x.example:99999', '-bad.example', 'a..b',
])
def test_normalize_host_rejects_paths_credentials_and_garbage(value):
    with pytest.raises(mod.RehostInputError):
        mod.normalize_host(value, name='to_host')


def test_redact_url_hides_the_apps_own_signed_token(monkeypatch):
    """A URL produced by the real signing helper in token mode must come back redacted."""
    from app.utils import url_utils
    monkeypatch.setenv('WEBHOOK_URL_AUTH', 'token')
    monkeypatch.setenv('INTERNAL_AUTH_PASSWORD', 'internal-secret-for-test')
    signed = url_utils.signed_webhook_url(f'https://{OLD}/api/webhooks/call-status', persistent=True)
    assert url_utils.WEBHOOK_TOKEN_PARAM + '=' in signed and 'internal-secret' not in signed
    out = mod.redact_url(signed)
    token_value = signed.split(url_utils.WEBHOOK_TOKEN_PARAM + '=', 1)[1].split('&', 1)[0]
    assert token_value not in out
    assert url_utils.WEBHOOK_TOKEN_PARAM + '=%2A%2A%2A' in out


def test_redacted_scrubs_url_shaped_resource_names():
    out = mod.redacted([{'kind': 'cxml_webhook', 'id': 'c', 'field': 'primary_request_url',
                         'name': f'https://u:p@{OLD}/api/webhooks/sms-inbound',
                         'before': f'https://u:p@{OLD}/x', 'after': f'https://u:p@{NEW}/x'}])
    assert out[0]['name'] == f'https://***:***@{OLD}/api/webhooks/sms-inbound'
    out = mod.redacted([{'kind': 'phone_number', 'id': 'n', 'field': 'call_relay_script_url',
                         'name': '+15550001', 'before': f'https://{OLD}/x', 'after': f'https://{NEW}/x'}])
    assert out[0]['name'] == '+15550001'


def test_redact_url_hides_credentials_and_signed_tokens():
    assert mod.redact_url(f'https://u:p@{OLD}/a?b=1&token=zzz&sig=q') == f'https://***:***@{OLD}/a?b=1&token=%2A%2A%2A&sig=%2A%2A%2A'
    assert mod.redact_url(f'https://{OLD}/a') == f'https://{OLD}/a'
    assert mod.redact_url(None) is None


def test_out_of_service_is_a_managed_route():
    assert is_managed_phone_path('/api/swml/out-of-service')
    assert is_managed_phone_path('/api/swml/initial-call')
    assert not is_managed_phone_path('/oss-model')


# ---------------------------------------------------------------- fakes for plan/apply

def _key(path, params):
    if not params:
        return path
    return path + '?' + '&'.join(f'{k}={v}' for k, v in sorted((str(k), str(v)) for k, v in params.items()))


class _Http:
    def __init__(self, pages):
        self.pages = pages

    def get(self, path, params=None):
        return self.pages[_key(path, params)]


class _Res:
    def __init__(self, base, pages):
        self._base_path = base
        self._http = _Http(pages)
        self.updates = []

    def list(self, **params):
        return self._http.pages[_key(self._base_path, params)]

    def update(self, rid, **fields):
        self.updates.append((rid, fields))


class _Fabric:
    def __init__(self, pages):
        self.swml_webhooks = _Res('/api/fabric/resources/swml_webhooks', pages)
        self.cxml_webhooks = _Res('/api/fabric/resources/cxml_webhooks', pages)


class _Client:
    def __init__(self, pages):
        self.phone_numbers = _Res('/api/relay/rest/phone_numbers', pages)
        self.fabric = _Fabric(pages)


def _one_page(base, rows, nxt=None):
    return {_key(base, {'page_size': 100}): {'data': rows, 'links': {'next': nxt}}}


@pytest.fixture()
def client(monkeypatch):
    pages = {}
    pn = '/api/relay/rest/phone_numbers'
    pages.update(_one_page(pn, [
        {'id': 'n1', 'number': '+15550001',
         'call_relay_script_url': f'https://{OLD}/oss-model',
         'call_status_callback_url': f'https://u:p@{OLD}/api/webhooks/call-status',
         'message_request_url': f'https://{NEW}/api/webhooks/sms-inbound',          # already new
         'call_fallback_url': f'https://{OLD}/not-in-field-map'},                    # not in the map
        {'id': 'n2', 'number': '+15550002',
         'call_relay_script_url': f'https://other.example/x'},                       # other host
    ], nxt=pn + '?page_number=1&page_size=100'))
    pages[_key(pn, {'page_number': '1', 'page_size': '100'})] = {
        'data': [{'id': 'n3', 'number': '+15550003', 'call_relay_script_url': f'https://{OLD}/order-agent'}],
        'links': {'next': None},
    }
    sw = '/api/fabric/resources/swml_webhooks'
    pages.update(_one_page(sw, [
        {'id': 'w1', 'display_name': 'Agent Resource', 'type': 'swml_webhook',
         'swml_webhook': {'primary_request_url': f'https://{OLD}/agent',
                          'fallback_request_url': '',
                          'status_callback_url': f'https://{OLD}/agent/status'}},
    ]))
    cx = '/api/fabric/resources/cxml_webhooks'
    pages.update(_one_page(cx, [
        {'id': 'c1', 'display_name': 'sms thing', 'type': 'cxml_webhook',
         'cxml_webhook': {'primary_request_url': f'https://{OLD}/sms', 'fallback_request_url': None,
                          'status_callback_url': None}},
    ]))
    c = _Client(pages)
    monkeypatch.setattr(mod.sw_client, 'is_configured', lambda: True)
    monkeypatch.setattr(mod.sw_client, 'get_client', lambda: c)
    return c


def test_plan_covers_mapped_fields_on_every_page_and_nothing_else(client):
    changes = mod.plan_rehost(OLD, NEW)
    got = {(c['kind'], c['id'], c['field']) for c in changes}
    assert got == {
        ('phone_number', 'n1', 'call_relay_script_url'),
        ('phone_number', 'n1', 'call_status_callback_url'),
        ('phone_number', 'n3', 'call_relay_script_url'),      # second page
        ('swml_webhook', 'w1', 'primary_request_url'),
        ('swml_webhook', 'w1', 'status_callback_url'),
        ('cxml_webhook', 'c1', 'primary_request_url'),
    }
    cb = next(c for c in changes if c['field'] == 'call_status_callback_url')
    assert cb['after'] == f'https://u:p@{NEW}/api/webhooks/call-status'   # userinfo kept, raw
    assert client.phone_numbers.updates == []                             # planning writes nothing


def test_plan_same_host_is_empty(client):
    assert mod.plan_rehost(OLD, OLD) == []


def test_apply_groups_fields_per_resource(client):
    result = mod.apply_rehost(mod.plan_rehost(OLD, NEW))
    assert result['ok'] is True and result['errors'] == []
    assert client.phone_numbers.updates == [
        ('n1', {'call_relay_script_url': f'https://{NEW}/oss-model',
                'call_status_callback_url': f'https://u:p@{NEW}/api/webhooks/call-status'}),
        ('n3', {'call_relay_script_url': f'https://{NEW}/order-agent'}),
    ]
    assert client.fabric.swml_webhooks.updates == [
        ('w1', {'primary_request_url': f'https://{NEW}/agent', 'status_callback_url': f'https://{NEW}/agent/status'})]
    assert client.fabric.cxml_webhooks.updates == [('c1', {'primary_request_url': f'https://{NEW}/sms'})]


def test_apply_stops_writing_once_the_lock_is_lost(client, monkeypatch):
    from app.services import fabric_lock
    calls = {'n': 0}

    def flaky_assert():
        calls['n'] += 1
        if calls['n'] > 1:
            raise fabric_lock.FabricLockLost('lost')
    monkeypatch.setattr(mod, 'assert_held', flaky_assert)
    result = mod.apply_rehost(mod.plan_rehost(OLD, NEW))
    assert len(result['applied']) == 1
    assert result['ok'] is False and all('lost' in e['error'] for e in result['errors'])


def test_apply_reports_per_resource_errors_and_continues(client):
    def boom(rid, **fields):
        raise RuntimeError('502 from SignalWire')
    client.fabric.swml_webhooks.update = boom
    result = mod.apply_rehost(mod.plan_rehost(OLD, NEW))
    assert result['ok'] is False
    assert [e['id'] for e in result['errors']] == ['w1']
    assert len(client.phone_numbers.updates) == 2 and len(client.fabric.cxml_webhooks.updates) == 1


def test_redacted_output_never_carries_credentials(client):
    out = mod.redacted(mod.plan_rehost(OLD, NEW))
    assert all('u:p@' not in (c['before'] or '') and 'u:p@' not in (c['after'] or '') for c in out)
    assert any('***:***@' in c['after'] for c in out)


def test_phone_webhook_follow_up_write_is_guarded(monkeypatch):
    """The swml_webhook update that follows phone_numbers.update re-checks the
    lease and lets FabricLockLost propagate (so the caller records an error)."""
    from app.services import fabric_lock, fabric_sync
    calls = []
    monkeypatch.setattr(fabric_sync, 'assert_held', lambda: (_ for _ in ()).throw(fabric_lock.FabricLockLost('lost')))
    monkeypatch.setattr(fabric_sync.sw_client, 'get_client', lambda: calls.append('client-built'))
    with pytest.raises(fabric_lock.FabricLockLost):
        fabric_sync.update_swml_webhook_for_phone(
            calling_handler_resource_id='wh1',
            primary_request_url='https://x.example/api/swml/initial-call')
    assert calls == []   # never reached the write


def test_name_too_long_is_retried_with_a_short_name(client):
    calls = []

    def update(rid, **fields):
        calls.append((rid, fields))
        if 'name' not in fields:
            raise RuntimeError("PATCH ... returned 422: {'message': 'Name is too long (maximum is 50 characters)', 'attribute': 'name'}")
    client.fabric.cxml_webhooks.update = update
    changes = [c for c in mod.plan_rehost(OLD, NEW) if c['kind'] == 'cxml_webhook']
    changes[0]['name'] = f'https://u:p@{OLD}/api/webhooks/sms-inbound'      # the auto-created URL name
    result = mod.apply_rehost(changes)
    assert result['ok'] is True and result['errors'] == []
    assert len(calls) == 2 and 'name' not in calls[0][1]
    assert calls[1][1]['name'] == f'https://***:***@{OLD}/api/webhooks/sms-inbound'[:mod.MAX_RESOURCE_NAME]
    assert 'u:p@' not in calls[1][1]['name'] and len(calls[1][1]['name']) <= 50
    assert 'name' in result['applied'][0]['fields']


def test_short_name_prefers_our_route_names():
    assert mod.short_name_for({'primary_request_url': f'https://{NEW}/api/swml/initial-call'}, 'https://u:p@x/y') == 'AI Receptionist (initial call)'
    assert mod.short_name_for({'primary_request_url': f'https://{NEW}/agent'}, None) == f'https://{NEW}/agent'[:50]


def test_other_errors_are_not_retried(client):
    calls = []

    def update(rid, **fields):
        calls.append(rid)
        raise RuntimeError('502 upstream')
    client.fabric.cxml_webhooks.update = update
    result = mod.apply_rehost([c for c in mod.plan_rehost(OLD, NEW) if c['kind'] == 'cxml_webhook'])
    assert result['ok'] is False and len(calls) == 1


def test_name_retry_rechecks_the_lease(client, monkeypatch):
    from app.services import fabric_lock
    checks = {'n': 0}

    def assert_then_lose():
        checks['n'] += 1
        if checks['n'] > 1:
            raise fabric_lock.FabricLockLost('lost during the first PATCH')
    monkeypatch.setattr(mod, 'assert_held', assert_then_lose)
    calls = []

    def update(rid, **fields):
        calls.append(fields)
        if 'name' not in fields:
            raise RuntimeError('422 Name is too long (maximum is 50 characters)')
    client.fabric.cxml_webhooks.update = update
    result = mod.apply_rehost([c for c in mod.plan_rehost(OLD, NEW) if c['kind'] == 'cxml_webhook'])
    assert result['ok'] is False and 'lost' in result['errors'][0]['error']
    assert len(calls) == 1                     # no retry write once the lease is gone

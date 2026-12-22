"""SMS-handler sync: only numbers already on our path, method repaired, all pages."""
from app.services import sms_webhook_sync as mod

NEW = 'https://new.ngrok.invalid'
DESIRED = NEW + '/api/webhooks/sms-inbound'
LIST_PATH = '/api/relay/rest/phone_numbers'


def _key(path, params):
    if not params:
        return path
    return path + '?' + '&'.join(f'{k}={v}' for k, v in sorted((str(k), str(v)) for k, v in params.items()))


class _Http:
    def __init__(self, pages):
        self.pages = pages

    def get(self, path, params=None):
        return self.pages[_key(path, params)]


class _PN:
    _base_path = LIST_PATH

    def __init__(self, pages):
        self._http = _Http(pages)
        self.pages = pages
        self.updates = []

    def list(self, **params):
        return self.pages[_key(LIST_PATH, params)]

    def update(self, sid, **fields):
        self.updates.append((sid, fields))


class _Client:
    def __init__(self, pages):
        self.phone_numbers = _PN(pages)


def _run(monkeypatch, rows_or_pages, external=NEW):
    if isinstance(rows_or_pages, list):
        pages = {_key(LIST_PATH, {'page_size': 100}): {'data': rows_or_pages, 'links': {}}}
    else:
        pages = rows_or_pages
    client = _Client(pages)
    monkeypatch.setattr(mod.sw_client, 'is_configured', lambda: True)
    monkeypatch.setattr(mod.sw_client, 'get_client', lambda: client)
    monkeypatch.setattr(mod, 'signed_webhook_url', lambda url, persistent=False: url)
    return mod.sync_sms_inbound_webhook(external), client.phone_numbers.updates


def _managed(sid, url, method='POST', handler='laml_webhooks'):
    return {'id': sid, 'number': '+1555000' + sid, 'message_handler': handler,
            'message_request_url': url, 'message_request_method': method}


def test_stale_host_is_repointed(monkeypatch):
    result, updates = _run(monkeypatch, [_managed('a', 'https://old.ngrok.invalid/api/webhooks/sms-inbound')])
    assert result['ok'] is True and result['synced'] == ['+1555000a']
    assert updates == [('a', {'message_handler': 'laml_webhooks',
                              'message_request_url': DESIRED,
                              'message_request_method': 'POST'})]


def test_never_assigns_the_handler_to_other_numbers(monkeypatch):
    rows = [
        _managed('a', 'https://old.ngrok.invalid/api/webhooks/sms-inbound', handler='relay_topic'),
        _managed('b', 'https://other.app.invalid/hooks/sms', handler='laml_application'),
        {'id': 'c', 'number': '+15550003', 'message_handler': None, 'message_request_url': None},
        _managed('d', 'https://other.app.invalid/hooks/sms'),
    ]
    result, updates = _run(monkeypatch, rows)
    assert result['synced'] == [] and result['unmanaged'] == 4
    assert updates == []


def test_wrong_method_is_repaired(monkeypatch):
    result, updates = _run(monkeypatch, [_managed('a', DESIRED, method='GET')])
    assert result['synced'] == ['+1555000a']
    assert updates[0][1]['message_request_method'] == 'POST'


def test_current_url_and_method_are_unchanged(monkeypatch):
    result, updates = _run(monkeypatch, [_managed('a', DESIRED)])
    assert result == {'ok': True, 'synced': [], 'unchanged': 1, 'unmanaged': 0, 'errors': []}
    assert updates == []


def test_follows_relative_and_absolute_next_links(monkeypatch):
    pages = {
        _key(LIST_PATH, {'page_size': 100}): {
            'data': [_managed('a', 'https://old.ngrok.invalid/api/webhooks/sms-inbound')],
            'links': {'next': LIST_PATH + '?page_number=1&page_size=100'},           # relative
        },
        _key(LIST_PATH, {'page_number': '1', 'page_size': '100'}): {
            'data': [_managed('b', 'https://old.ngrok.invalid/api/webhooks/sms-inbound')],
            'links': {'next': 'https://space.invalid' + LIST_PATH + '?page_number=2&page_size=100'},  # absolute
        },
        _key(LIST_PATH, {'page_number': '2', 'page_size': '100'}): {
            'data': [_managed('c', 'https://old.ngrok.invalid/api/webhooks/sms-inbound')],
            'links': {'next': None},
        },
    }
    result, updates = _run(monkeypatch, pages)
    assert result['synced'] == ['+1555000a', '+1555000b', '+1555000c']


def test_repeated_next_cursor_terminates(monkeypatch):
    loop = LIST_PATH + '?page_number=1&page_size=100'
    pages = {
        _key(LIST_PATH, {'page_size': 100}): {'data': [_managed('a', 'https://old.ngrok.invalid/api/webhooks/sms-inbound')], 'links': {'next': loop}},
        _key(LIST_PATH, {'page_number': '1', 'page_size': '100'}): {'data': [_managed('b', 'https://old.ngrok.invalid/api/webhooks/sms-inbound')], 'links': {'next': loop}},
    }
    result, updates = _run(monkeypatch, pages)
    assert result['synced'] == ['+1555000a', '+1555000b'] and len(updates) == 2


def test_no_external_url_skips(monkeypatch):
    result, updates = _run(monkeypatch, [], external='')
    assert result['skipped'] is True and result['ok'] is True and updates == []

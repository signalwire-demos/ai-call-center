"""Runtime public URL: env chain, SystemConfig precedence, validation, set flow, endpoints."""
import types
from contextlib import contextmanager

import pytest
from flask import Flask, request

from app.api import admin as admin_api
from app.services import deployment_url as dep
from app.services import fabric_lock
from app.utils import url_utils as uu


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in uu.PUBLIC_URL_ENV_VARS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(uu, '_read_configured_public_url', lambda: None)
    uu.invalidate_public_url_cache()
    yield
    uu.invalidate_public_url_cache()


# ------------------------------------------------------------------ url_utils

def test_env_chain_prefers_public_url_then_legacy_names(monkeypatch):
    assert uu.env_public_url() is None
    monkeypatch.setenv('AGENT_BASE_URL', 'https://c.example/')
    assert uu.env_public_url() == 'https://c.example'
    monkeypatch.setenv('EXTERNAL_URL', 'https://b.example')
    assert uu.env_public_url() == 'https://b.example'
    monkeypatch.setenv('PUBLIC_URL', 'https://a.example/')
    assert uu.env_public_url() == 'https://a.example'


def test_in_compose_agents_host_is_not_a_public_url(monkeypatch):
    monkeypatch.setenv('AGENT_BASE_URL', 'http://ai-agents:8080')
    assert uu.env_public_url() is None


def test_fresh_read_bypasses_the_cache(monkeypatch):
    values = iter(['https://a.example', 'https://b.example'])
    monkeypatch.setattr(uu, '_read_configured_public_url', lambda: next(values))
    assert uu.get_base_url() == 'https://a.example'
    assert uu.get_base_url() == 'https://a.example'             # cached
    assert uu.get_base_url(fresh=True) == 'https://b.example'   # mutation paths see the persisted value


def test_configured_value_wins_over_env_and_is_cached(monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://env.example')
    reads = []
    monkeypatch.setattr(uu, '_read_configured_public_url', lambda: reads.append(1) or 'https://cfg.example')
    assert uu.get_base_url() == 'https://cfg.example'
    assert uu.get_base_url() == 'https://cfg.example'
    assert len(reads) == 1                       # second call served from cache
    uu.invalidate_public_url_cache()
    uu.get_base_url()
    assert len(reads) == 2


def test_missing_everything_raises():
    with pytest.raises(RuntimeError):
        uu.get_base_url()


_REAL_READ = uu._read_configured_public_url   # captured before the autouse fixture stubs it


def _fake_sc(monkeypatch, rows: dict):
    """A SystemConfig whose GLOBAL rows are ``rows``; also records writes."""
    import sys

    class _SC:
        GLOBAL_WORKSPACE_ID = 0
        writes = []

        @staticmethod
        def get(key, default=None, workspace_id=None):
            assert workspace_id == 0
            return rows.get(key, default)

        @staticmethod
        def set(key, value, user_id=None, workspace_id=None):
            rows[key] = value
            _SC.writes.append((key, value))
    monkeypatch.setitem(sys.modules, 'app.models.system_config', types.SimpleNamespace(SystemConfig=_SC))
    return _SC


def test_env_change_after_runtime_set_supersedes_the_stored_value(monkeypatch):
    _fake_sc(monkeypatch, {uu.PUBLIC_URL_CONFIG_KEY: 'https://runtime.example',
                           uu.PUBLIC_URL_ENV_SEEN_KEY: 'https://env-then.example'})
    monkeypatch.setenv('PUBLIC_URL', 'https://env-then.example')
    assert _REAL_READ() == 'https://runtime.example'          # env unchanged: runtime wins
    assert uu.stored_public_url_is_stale() is False
    monkeypatch.setenv('PUBLIC_URL', 'https://env-now.example')  # operator edited .env + recreated
    assert _REAL_READ() is None                                # env wins again
    assert uu.stored_public_url_is_stale() is True


def test_legacy_runtime_row_without_env_seen_keeps_applying(monkeypatch):
    """A runtime value saved before env tracking existed has no env-seen row.
    That is not evidence the environment changed: the runtime value applies."""
    _fake_sc(monkeypatch, {uu.PUBLIC_URL_CONFIG_KEY: 'https://runtime.example'})
    monkeypatch.setenv('PUBLIC_URL', 'https://env.example')
    assert _REAL_READ() == 'https://runtime.example'
    assert uu.stored_public_url_is_stale() is False


def test_recorded_empty_env_matches_an_unset_env(monkeypatch):
    _fake_sc(monkeypatch, {uu.PUBLIC_URL_CONFIG_KEY: 'https://runtime.example',
                           uu.PUBLIC_URL_ENV_SEEN_KEY: ''})
    assert _REAL_READ() == 'https://runtime.example'         # env still unset: applies
    monkeypatch.setenv('PUBLIC_URL', 'https://env-now.example')
    assert _REAL_READ() is None                               # env appeared later: env wins


def test_stale_warning_is_logged_once_per_situation(monkeypatch, caplog):
    import logging
    _fake_sc(monkeypatch, {uu.PUBLIC_URL_CONFIG_KEY: 'https://runtime.example',
                           uu.PUBLIC_URL_ENV_SEEN_KEY: 'https://env-then.example'})
    monkeypatch.setenv('PUBLIC_URL', 'https://env-now.example')
    uu._stale_warned.clear()
    with caplog.at_level(logging.WARNING, logger=uu.__name__):
        for _ in range(5):
            assert _REAL_READ() is None
    assert sum('is stale' in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize('stored,expected', [
    ('https://u:p@bad.example', None),          # credentials in the stored value: ignored
    ('not a url', None),
    ('', None),
    (None, None),
    ('https://good.example/', 'https://good.example'),
])
def test_configured_reader_validates_the_stored_row(monkeypatch, stored, expected):
    class _SC:
        GLOBAL_WORKSPACE_ID = 0

        @staticmethod
        def get(key, default=None, workspace_id=None):
            assert key in (uu.PUBLIC_URL_CONFIG_KEY, uu.PUBLIC_URL_ENV_SEEN_KEY) and workspace_id == 0
            return stored if key == uu.PUBLIC_URL_CONFIG_KEY else None
    import sys
    monkeypatch.setitem(sys.modules, 'app.models.system_config', types.SimpleNamespace(SystemConfig=_SC))
    assert _REAL_READ() == expected


def test_status_reports_a_stale_runtime_value(monkeypatch):
    _fake_sc(monkeypatch, {uu.PUBLIC_URL_CONFIG_KEY: 'https://runtime.example',
                           uu.PUBLIC_URL_ENV_SEEN_KEY: 'https://env-then.example'})
    monkeypatch.setattr(uu, '_read_configured_public_url', _REAL_READ)
    monkeypatch.setenv('PUBLIC_URL', 'https://env-now.example')
    status = dep.public_url_status(detect=False)
    assert status['url'] == 'https://env-now.example' and status['source'] == 'env'
    assert status['configured_url'] is None
    assert status['stale_configured_url'] == 'https://runtime.example'


def test_configured_reader_survives_a_missing_table(monkeypatch):
    class _SC:
        GLOBAL_WORKSPACE_ID = 0

        @staticmethod
        def get(key, default=None, workspace_id=None):
            raise RuntimeError('relation "system_config" does not exist')
    import sys
    monkeypatch.setitem(sys.modules, 'app.models.system_config', types.SimpleNamespace(SystemConfig=_SC))
    assert _REAL_READ() is None


# ------------------------------------------------------------------ validation

@pytest.mark.parametrize('value,expected', [
    ('https://New.ngrok-free.app', 'https://new.ngrok-free.app'),
    (' https://new.ngrok-free.app/ ', 'https://new.ngrok-free.app'),
    ('https://calls.example.com:8443', 'https://calls.example.com:8443'),
    ('http://localhost:5000', 'http://localhost:5000'),
])
def test_normalize_public_origin_accepts(value, expected):
    assert dep.normalize_public_origin(value) == expected


@pytest.mark.parametrize('value', [
    '', None, 'new.ngrok-free.app', 'http://new.ngrok-free.app', 'https://u:p@x.example',
    'https://x.example/api', 'https://x.example?y=1', 'https://x.example#f', 'ftp://x.example',
    'https://bad host', 'https://x.example:99999',
])
def test_normalize_public_origin_rejects(value):
    with pytest.raises(dep.PublicUrlError):
        dep.normalize_public_origin(value)


# ------------------------------------------------------------------ ngrok detection

def test_detect_ngrok_failure_is_none(monkeypatch):
    import requests

    def boom(url, timeout, headers=None):
        raise OSError('no route')
    monkeypatch.setattr(requests, 'get', boom)
    assert dep.detect_ngrok_url() is None and dep.detect_ngrok_urls() == []


# ------------------------------------------------------------------ set flow

@pytest.fixture()
def flow(monkeypatch):
    """Fakes for SystemConfig, sync_all, rehost and the lock; records order."""
    import sys
    class _Events(list):
        rows: dict
    events = _Events()
    rows = events.rows = {}

    class _SC:
        GLOBAL_WORKSPACE_ID = 0

        @staticmethod
        def get(key, default=None, workspace_id=None):
            return rows.get(key, default)

        @staticmethod
        def set(key, value, user_id=None, workspace_id=None):
            rows[key] = value
            events.append(('persist', key, value, workspace_id))
            if key == uu.PUBLIC_URL_CONFIG_KEY:
                monkeypatch.setattr(uu, '_read_configured_public_url', lambda: value)

    monkeypatch.setitem(sys.modules, 'app.models.system_config', types.SimpleNamespace(SystemConfig=_SC))

    def commit_transition(SC, new_rows, user_id):
        rows.update(new_rows)
        events.append(('transition', dict(new_rows)))
        monkeypatch.setattr(uu, '_read_configured_public_url', lambda: new_rows[uu.PUBLIC_URL_CONFIG_KEY])
    monkeypatch.setattr(dep, '_commit_transition', commit_transition)
    import app.services.fabric_sync as fs
    monkeypatch.setattr(fs, 'sync_all', lambda url: events.append(('sync', url)) or {'phone_numbers': {'ok': True}})
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost',
                        lambda f, t: events.append(('plan', f, t)) or [
                            {'kind': 'phone_number', 'id': 'n', 'name': '+1', 'field': 'call_relay_script_url',
                             'before': f'https://{f}/x', 'after': f'https://{t}/x'}])
    monkeypatch.setattr(dep.fabric_rehost, 'apply_rehost',
                        lambda changes: events.append(('apply', len(changes))) or {'ok': True, 'applied': [1], 'errors': []})

    @contextmanager
    def _lock(**kw):
        events.append(('lock', 'acquire'))
        yield
        events.append(('lock', 'release'))
    monkeypatch.setattr(dep, 'fabric_url_mutation', _lock)
    return events


def test_set_public_url_persists_syncs_and_rehosts_under_the_lock(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://old.example')
    result = dep.set_public_url('https://new.example', user_id=1)
    kinds = [e[0] for e in flow]
    # url, env-seen and the owed host are one transaction before the slow sync; the owed set is cleared last
    assert kinds == ['lock', 'transition', 'sync', 'plan', 'apply', 'persist', 'lock']
    assert flow[1] == ('transition', {uu.PUBLIC_URL_CONFIG_KEY: 'https://new.example',
                                      uu.PUBLIC_URL_ENV_SEEN_KEY: 'https://old.example',
                                      uu.PUBLIC_URL_PENDING_REHOST_KEY: 'old.example',
                                      uu.PUBLIC_URL_LAST_SYNCED_KEY: 'https://new.example'})
    assert flow[2] == ('sync', 'https://new.example')
    assert flow[3] == ('plan', 'old.example', 'new.example')
    assert flow[5] == ('persist', uu.PUBLIC_URL_PENDING_REHOST_KEY, '', 0)
    assert result['ok'] is True and result['previous_url'] == 'https://old.example'
    assert result['rehost']['ok'] is True and result['rehost']['pending_after'] == []
    run = result['rehost']['runs'][0]
    assert run['change_count'] == 1 and run['changes'][0]['after'] == 'https://new.example/x'
    assert uu.get_base_url() == 'https://new.example'        # live immediately


def test_set_public_url_same_host_or_opt_out_skips_rehost(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://same.example')
    result = dep.set_public_url('https://same.example')
    assert result['rehost'] is None and 'plan' not in [e[0] for e in flow]
    flow.clear()
    monkeypatch.setattr(uu, '_read_configured_public_url', lambda: 'https://old.example')
    uu.invalidate_public_url_cache()
    result = dep.set_public_url('https://new.example', rehost_previous=False)
    assert result['rehost'] is None and 'plan' not in [e[0] for e in flow]


def test_failed_rehost_is_retried_by_the_next_put(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://old.example')

    def boom(f, t):
        raise RuntimeError('SignalWire 502')
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', boom)
    result = dep.set_public_url('https://new.example')
    assert result['ok'] is False
    assert result['rehost']['pending_after'] == ['old.example']
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == 'old.example'   # remembered
    assert dep.public_url_status(detect=False)['pending_rehost_from'] == ['old.example']

    # SignalWire is back; the operator simply PUTs again (same URL).
    plans = []
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: plans.append((f, t)) or [])
    result = dep.set_public_url('https://new.example')
    assert result['ok'] is True
    assert plans == [('old.example', 'new.example')]           # the owed host, not the (equal) previous
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == ''
    assert dep.public_url_status(detect=False)['pending_rehost_from'] == []


def test_two_rotations_with_a_failure_in_between_rehost_both_old_hosts(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://first.example')
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: (_ for _ in ()).throw(RuntimeError('down')))
    dep.set_public_url('https://second.example')                 # rehost from first to second fails, remembered
    plans = []
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: plans.append((f, t)) or [])
    result = dep.set_public_url('https://third.example')
    assert result['ok'] is True
    assert sorted(plans) == [('first.example', 'third.example'), ('second.example', 'third.example')]


def test_lost_lease_after_rehost_keeps_hosts_owed(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://old.example')
    calls = {'n': 0}

    def lost_after_rehost():
        calls['n'] += 1
        if calls['n'] > 1:             # the check before the transaction passes; the one after the re-host fails
            raise fabric_lock.FabricLockLost('lost')
    monkeypatch.setattr(dep, 'assert_held', lost_after_rehost)
    result = dep.set_public_url('https://new.example')
    assert result['ok'] is False
    assert result['rehost']['pending_after'] == ['old.example']
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == 'old.example'   # not cleared by the stale holder


def test_lease_lost_before_any_write_commits_nothing(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://old.example')

    def lost():
        raise fabric_lock.FabricLockLost('lost')
    monkeypatch.setattr(dep, 'assert_held', lost)
    with pytest.raises(fabric_lock.FabricLockLost):
        dep.set_public_url('https://new.example')
    assert flow.rows == {}                                 # a stale holder never overwrites the owed set


def test_put_back_to_an_owed_host_keeps_the_other_owed_host(flow, monkeypatch):
    """A move from A to B fails to re-host A; PUT back to A owes nothing for A
    (current again) but re-hosts B; with repeated failures both stay owed
    until a PUT to C re-hosts both."""
    monkeypatch.setenv('PUBLIC_URL', 'https://a.example')
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: (_ for _ in ()).throw(RuntimeError('down')))
    dep.set_public_url('https://b.example')                      # owed: {a}
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == 'a.example'
    plans = []
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: plans.append((f, t)) or [])
    dep.set_public_url('https://a.example')                      # owed {a,b} minus a = {b}; b re-hosted to a
    assert plans == [('b.example', 'a.example')]
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == ''
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: (_ for _ in ()).throw(RuntimeError('down')))
    dep.set_public_url('https://b.example')                      # a owed
    dep.set_public_url('https://a.example')                      # {a,b}-a = {b} owed, fails, so b stays owed
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == 'b.example'
    plans.clear()
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: plans.append((f, t)) or [])
    dep.set_public_url('https://c.example')
    assert sorted(plans) == [('a.example', 'c.example'), ('b.example', 'c.example')]


def test_lease_lost_during_sync_still_leaves_the_host_owed(flow, monkeypatch):
    """The owed host is recorded with the URL transition, before the slow
    sync, so a lease lost inside sync_all cannot erase it."""
    monkeypatch.setenv('PUBLIC_URL', 'https://old.example')
    import app.services.fabric_sync as fs

    def sync_lost(url):
        raise fabric_lock.FabricLockLost('lost during sync')
    monkeypatch.setattr(fs, 'sync_all', sync_lost)
    with pytest.raises(fabric_lock.FabricLockLost):
        dep.set_public_url('https://new.example')
    assert flow.rows[uu.PUBLIC_URL_CONFIG_KEY] == 'https://new.example'
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == 'old.example'
    # The retry (same URL) finishes the job.
    monkeypatch.setattr(fs, 'sync_all', lambda url: {'phone_numbers': {'ok': True}})
    plans = []
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: plans.append((f, t)) or [])
    result = dep.set_public_url('https://new.example')
    assert result['ok'] is True and plans == [('old.example', 'new.example')]
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == ''


def test_set_public_url_first_time_has_no_previous(flow):
    result = dep.set_public_url('https://first.example')
    assert result['previous_url'] is None and result['rehost'] is None and result['ok'] is True


# ------------------------------------------------------------------ boot sync

def test_boot_after_an_env_rotation_rehosts_the_previous_host(flow):
    flow.rows[uu.PUBLIC_URL_LAST_SYNCED_KEY] = 'https://old.example'
    result = dep.sync_on_boot('https://new.example')
    kinds = [e[0] for e in flow]
    # the owed host is recorded with the new URL before the slow sync, cleared once re-hosted
    assert kinds == ['transition', 'sync', 'plan', 'apply', 'persist']
    assert flow[0] == ('transition', {uu.PUBLIC_URL_LAST_SYNCED_KEY: 'https://new.example',
                                      uu.PUBLIC_URL_PENDING_REHOST_KEY: 'old.example'})
    assert flow[2] == ('plan', 'old.example', 'new.example')
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == ''
    assert result['phone_numbers'] == {'ok': True}
    assert result['rehost']['ok'] is True and result['rehost']['pending_after'] == []


def test_boot_on_the_same_host_or_the_first_boot_does_not_rehost(flow):
    flow.rows[uu.PUBLIC_URL_LAST_SYNCED_KEY] = 'https://same.example/'
    result = dep.sync_on_boot('https://same.example')
    assert result['rehost'] is None and 'plan' not in [e[0] for e in flow]
    flow.clear()
    del flow.rows[uu.PUBLIC_URL_LAST_SYNCED_KEY]
    result = dep.sync_on_boot('https://first.example')
    assert result['rehost'] is None and 'plan' not in [e[0] for e in flow]
    assert flow.rows[uu.PUBLIC_URL_LAST_SYNCED_KEY] == 'https://first.example'


def test_failed_boot_rehost_is_finished_by_the_next_boot(flow, monkeypatch):
    flow.rows[uu.PUBLIC_URL_LAST_SYNCED_KEY] = 'https://old.example'
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: (_ for _ in ()).throw(RuntimeError('down')))
    result = dep.sync_on_boot('https://new.example')
    assert result['rehost']['ok'] is False and result['rehost']['pending_after'] == ['old.example']
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == 'old.example'
    plans = []
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: plans.append((f, t)) or [])
    result = dep.sync_on_boot('https://new.example')       # same URL: the last sync no longer differs
    assert plans == [('old.example', 'new.example')] and result['rehost']['ok'] is True
    assert flow.rows[uu.PUBLIC_URL_PENDING_REHOST_KEY] == ''


def test_a_put_is_not_taken_for_a_rotation_by_the_next_boot(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://old.example')
    dep.set_public_url('https://new.example')
    flow.clear()
    result = dep.sync_on_boot('https://new.example')
    assert result['rehost'] is None and 'plan' not in [e[0] for e in flow]


def test_boot_rehost_finishes_what_a_failed_put_owed(flow, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://old.example')
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: (_ for _ in ()).throw(RuntimeError('down')))
    dep.set_public_url('https://new.example')
    plans = []
    monkeypatch.setattr(dep.fabric_rehost, 'plan_rehost', lambda f, t: plans.append((f, t)) or [])
    result = dep.sync_on_boot('https://new.example')
    assert plans == [('old.example', 'new.example')] and result['rehost']['ok'] is True


def test_boot_without_a_url_or_a_settings_table_just_syncs(flow, monkeypatch):
    result = dep.sync_on_boot('')
    assert [e[0] for e in flow] == ['sync'] and result['rehost'] is None
    flow.clear()

    def no_table(*a, **kw):
        raise RuntimeError('relation "system_config" does not exist')
    import sys
    monkeypatch.setattr(sys.modules['app.models.system_config'].SystemConfig, 'get', staticmethod(no_table))
    result = dep.sync_on_boot('https://new.example')
    assert [e[0] for e in flow] == ['sync'] and result['rehost'] is None


# ------------------------------------------------------------------ endpoints

def _ctx(method, json=None, workspace_id=None, query=''):
    app = Flask(__name__)
    app.config.update(TESTING=True)
    ctx = app.test_request_context('/api/admin/deployment/public-url' + query, method=method, json=json)
    ctx.push()
    request.current_user = types.SimpleNamespace(workspace_id=workspace_id, role='admin', id=1)
    return ctx


def _unwrap(resp):
    if isinstance(resp, tuple):
        return resp[0].get_json(), resp[1]
    return resp.get_json(), resp.status_code


def test_get_reports_source_and_detection(monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://env.example')
    monkeypatch.setattr(dep, 'detect_ngrok_urls', lambda: ['https://seen.ngrok-free.app'])
    ctx = _ctx('GET')
    try:
        body, status = _unwrap(admin_api.get_deployment_public_url.__wrapped__())
    finally:
        ctx.pop()
    assert status == 200
    assert body == {'url': 'https://env.example', 'source': 'env', 'configured_url': None,
                    'stale_configured_url': None, 'pending_rehost_from': [],
                    'env_url': 'https://env.example', 'detected_ngrok_url': 'https://seen.ngrok-free.app',
                    'detected_ngrok_urls': ['https://seen.ngrok-free.app']}


def test_put_validates_then_sets(monkeypatch):
    calls = []
    monkeypatch.setattr(dep, 'set_public_url',
                        lambda url, user_id=None, rehost_previous=True: calls.append((url, user_id, rehost_previous))
                        or {'ok': True, 'previous_url': None, 'url': url, 'sync': {}, 'rehost': None})
    ctx = _ctx('PUT', json={'url': 'https://x.example/'})
    try:
        body, status = _unwrap(admin_api.put_deployment_public_url.__wrapped__.__wrapped__())
    finally:
        ctx.pop()
    assert status == 200 and calls == [('https://x.example', 1, True)]

    ctx = _ctx('PUT', json={'url': 'http://x.example'})
    try:
        body, status = _unwrap(admin_api.put_deployment_public_url.__wrapped__.__wrapped__())
    finally:
        ctx.pop()
    assert status == 400 and body['code'] == 'invalid_url'


def test_put_busy_and_workspace_admin(monkeypatch):
    def busy(url, user_id=None, rehost_previous=True):
        raise fabric_lock.FabricLockBusy('busy')
    monkeypatch.setattr(dep, 'set_public_url', busy)
    ctx = _ctx('PUT', json={'url': 'https://x.example'})
    try:
        body, status = _unwrap(admin_api.put_deployment_public_url.__wrapped__.__wrapped__())
    finally:
        ctx.pop()
    assert status == 409 and body['code'] == 'fabric_busy'

    ctx = _ctx('PUT', json={'url': 'https://x.example'}, workspace_id=5)
    try:
        body, status = _unwrap(admin_api.put_deployment_public_url.__wrapped__.__wrapped__())
    finally:
        ctx.pop()
    assert status == 403 and body['code'] == 'platform_only'

"""POST /api/admin/fabric/rehost: validation, dry-run default, redaction, lock busy."""
import types
from contextlib import contextmanager

import pytest
from flask import Flask, request

from app.api import admin as admin_api
from app.services import fabric_lock, fabric_rehost


def _call(monkeypatch, body, *, plan=None, apply=None, busy=False):
    app = Flask(__name__)
    app.config.update(TESTING=True)
    monkeypatch.setattr(fabric_rehost, 'plan_rehost', plan or (lambda f, t: []))
    applied = []

    def _apply(changes):
        applied.append(changes)
        return (apply or (lambda c: {'ok': True, 'applied': [{'kind': x['kind'], 'id': x['id'], 'fields': [x['field']]} for x in c], 'errors': []}))(changes)
    monkeypatch.setattr(fabric_rehost, 'apply_rehost', _apply)

    @contextmanager
    def _lock(**kw):
        if busy:
            raise fabric_lock.FabricLockBusy('another webhook URL change is still running; retry shortly')
        yield
    monkeypatch.setattr(fabric_lock, 'fabric_url_mutation', _lock)

    with app.test_request_context('/api/admin/fabric/rehost', method='POST', json=body):
        request.current_user = types.SimpleNamespace(workspace_id=None, role='admin')
        resp = admin_api.rehost_fabric_urls.__wrapped__.__wrapped__()
    if isinstance(resp, tuple):
        return resp[0].get_json(), resp[1], applied
    return resp.get_json(), resp.status_code, applied


def test_rejects_bad_hosts(monkeypatch):
    body, status, _ = _call(monkeypatch, {'from_host': 'https://a.example/path', 'to_host': 'b.example'})
    assert status == 400 and body['code'] == 'invalid_host'
    body, status, _ = _call(monkeypatch, {'from_host': 'a.example', 'to_host': 'a.example'})
    assert status == 400 and body['code'] == 'same_host'
    body, status, _ = _call(monkeypatch, {'from_host': 'a.example', 'to_host': 'b.example', 'dry_run': 'no'})
    assert status == 400 and body['code'] == 'invalid_dry_run'


def test_dry_run_is_the_default_and_redacts(monkeypatch):
    plan = lambda f, t: [{'kind': 'phone_number', 'id': 'n1', 'name': '+1', 'field': 'call_status_callback_url',
                          'before': f'https://u:p@{f}/cb', 'after': f'https://u:p@{t}/cb'}]
    body, status, applied = _call(monkeypatch, {'from_host': 'A.example', 'to_host': 'b.example'}, plan=plan)
    assert status == 200 and body['dry_run'] is True and body['change_count'] == 1
    assert body['from_host'] == 'a.example'
    assert body['changes'][0]['after'] == 'https://***:***@b.example/cb'
    assert applied == [] and body['applied'] == []


def test_apply_when_dry_run_false(monkeypatch):
    plan = lambda f, t: [{'kind': 'swml_webhook', 'id': 'w1', 'name': 'x', 'field': 'primary_request_url',
                          'before': f'https://{f}/a', 'after': f'https://{t}/a'}]
    body, status, applied = _call(monkeypatch, {'from_host': 'a.example', 'to_host': 'b.example', 'dry_run': False}, plan=plan)
    assert status == 200 and body['dry_run'] is False
    assert len(applied) == 1 and body['applied'] == [{'kind': 'swml_webhook', 'id': 'w1', 'fields': ['primary_request_url']}]


def test_workspace_admin_is_refused(monkeypatch):
    app = Flask(__name__)
    with app.test_request_context('/api/admin/fabric/rehost', method='POST', json={'from_host': 'a.example', 'to_host': 'b.example'}):
        request.current_user = types.SimpleNamespace(workspace_id=7, role='admin')
        resp = admin_api.rehost_fabric_urls.__wrapped__.__wrapped__()
    assert resp[1] == 403 and resp[0].get_json()['code'] == 'platform_only'


def test_lock_busy_is_409(monkeypatch):
    body, status, _ = _call(monkeypatch, {'from_host': 'a.example', 'to_host': 'b.example'}, busy=True)
    assert status == 409 and body['code'] == 'fabric_busy'

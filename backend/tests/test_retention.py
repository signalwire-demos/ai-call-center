"""Stored caller data has a bound: the capture files rotate, and webhook
payloads are pruned when a retention period is set."""
import json
from datetime import datetime, timedelta

from app import db
from app.api import webhooks
from app.models.webhook_event import WebhookEvent
from app.services import retention

from test_end_reason_classification import app  # noqa: F401  (fixture)


def _event(age_days, event_type='transcription'):
    row = WebhookEvent(event_type=event_type, payload={'text': 'hello'},
                       created_at=datetime.utcnow() - timedelta(days=age_days))
    db.session.add(row)
    db.session.flush()
    return row.id


def test_nothing_is_pruned_unless_a_period_is_set(app, monkeypatch):
    monkeypatch.delenv('WEBHOOK_EVENT_RETENTION_DAYS', raising=False)
    _event(400)
    db.session.commit()
    assert retention.prune_webhook_events() == 0
    assert WebhookEvent.query.count() == 1


def test_only_events_past_the_period_go(app, monkeypatch):
    monkeypatch.setenv('WEBHOOK_EVENT_RETENTION_DAYS', '30')
    old, recent = _event(31), _event(29)
    db.session.commit()
    assert retention.prune_webhook_events() == 1
    assert [row.id for row in WebhookEvent.query.all()] == [recent]
    assert old != recent


def test_a_large_backlog_is_cleared_in_batches(app, monkeypatch):
    monkeypatch.setenv('WEBHOOK_EVENT_RETENTION_DAYS', '1')
    monkeypatch.setattr(retention, 'BATCH', 2)
    for _ in range(5):
        _event(10)
    db.session.commit()
    assert retention.prune_webhook_events() == 5
    assert WebhookEvent.query.count() == 0


def test_the_ai_handoff_record_is_kept(app, monkeypatch):
    # The call history's route is built from these rows.
    monkeypatch.setenv('WEBHOOK_EVENT_RETENTION_DAYS', '30')
    kept = _event(90, 'ai_session')
    _event(90)
    db.session.commit()
    assert retention.prune_webhook_events() == 1
    assert [row.id for row in WebhookEvent.query.all()] == [kept]


class _Redis:
    def __init__(self):
        self.keys = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = ex
        return True


def test_one_worker_prunes_per_hour(app, monkeypatch):
    monkeypatch.setenv('WEBHOOK_EVENT_RETENTION_DAYS', '1')
    redis = _Redis()
    _event(5)
    db.session.commit()
    assert retention.run_once(app, redis) == 1
    assert redis.keys == {retention.LOCK_KEY: 3600}
    _event(5)
    db.session.commit()
    assert retention.run_once(app, redis) == 0
    assert WebhookEvent.query.count() == 1


def test_no_period_claims_nothing(app, monkeypatch):
    monkeypatch.delenv('WEBHOOK_EVENT_RETENTION_DAYS', raising=False)
    redis = _Redis()
    assert retention.run_once(app, redis) == 0
    assert redis.keys == {}


def test_zero_or_nonsense_keeps_everything(monkeypatch):
    for raw in ('0', '-3', 'soon', ' '):
        monkeypatch.setenv('WEBHOOK_EVENT_RETENTION_DAYS', raw)
        assert retention.retention_days() is None


def test_a_full_capture_stream_is_rotated_once(tmp_path, monkeypatch):
    monkeypatch.setattr(webhooks, '_CAPTURE_DIR', str(tmp_path))
    monkeypatch.setattr(webhooks, '_capture_limit_bytes', lambda: 200)
    monkeypatch.setattr('app.utils.demo_config.tenancy_mode_active', lambda: False)
    for n in range(6):
        webhooks.capture_webhook_payload('postprompt', {'n': n, 'pad': 'x' * 60}, latest=False)
    stream = tmp_path / 'postprompt.jsonl'
    older = tmp_path / 'postprompt.jsonl.1'
    assert older.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ['.lock', 'postprompt.jsonl', 'postprompt.jsonl.1']
    assert stream.stat().st_size <= 200 and older.stat().st_size <= 200
    last = json.loads(stream.read_text().splitlines()[-1])
    assert last['payload']['n'] == 5


def test_a_record_larger_than_the_limit_is_still_written(tmp_path, monkeypatch):
    monkeypatch.setattr(webhooks, '_CAPTURE_DIR', str(tmp_path))
    monkeypatch.setattr(webhooks, '_capture_limit_bytes', lambda: 50)
    monkeypatch.setattr('app.utils.demo_config.tenancy_mode_active', lambda: False)
    webhooks.capture_webhook_payload('postprompt', {'pad': 'x' * 500}, latest=False)
    webhooks.capture_webhook_payload('postprompt', {'pad': 'y' * 500}, latest=False)
    assert 'y' * 500 in (tmp_path / 'postprompt.jsonl').read_text()
    assert 'x' * 500 in (tmp_path / 'postprompt.jsonl.1').read_text()

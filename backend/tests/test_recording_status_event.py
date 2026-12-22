"""The recording-status webhook files its event under our call id.

WebhookEvent.call_id is the numeric id of the call row. SignalWire's call id
is a string, and storing that in the column fails on Postgres.
"""
from app import db
from app.api.webhooks import webhooks_bp
from app.models import WebhookEvent

from test_caller_presence import webhook_auth  # noqa: F401  (fixture)
from test_end_reason_classification import _make_call, app  # noqa: F401  (fixture)


def _post(app, headers, sid, monkeypatch):
    monkeypatch.setattr('app.api.webhooks.socketio.emit', lambda *a, **k: None)
    if 'webhooks' not in app.blueprints:
        app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    return app.test_client().post('/api/webhooks/recording-status', headers=headers,
                                  json={'call_sid': sid, 'status': 'completed'})


def test_the_event_is_filed_under_the_calls_row(app, webhook_auth, monkeypatch):
    call = _make_call(signalwire_call_sid='sw-leg-1')
    db.session.commit()
    assert _post(app, webhook_auth, 'sw-leg-1', monkeypatch).status_code == 200
    event = WebhookEvent.query.filter_by(event_type='recording_completed').one()
    assert event.call_id == call.id


def test_an_unknown_call_is_still_recorded_with_no_call(app, webhook_auth, monkeypatch):
    assert _post(app, webhook_auth, 'never-seen', monkeypatch).status_code == 200
    event = WebhookEvent.query.filter_by(event_type='recording_completed').one()
    assert event.call_id is None

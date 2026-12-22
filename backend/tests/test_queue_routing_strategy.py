"""A queue's routing strategy is one dispatch knows.

Anything else is refused rather than stored and then routed as round_robin
with no word, which would leave the strategy the admin chose silently doing
nothing.
"""
from app import db
from app.models import Queue

from test_call_transfer import xfer_app  # noqa: F401  (fixture)


def _admin_api(xfer_app):
    from flask import current_app
    from app.api.admin import admin_bp
    current_app._get_current_object().register_blueprint(admin_bp, url_prefix='/api/admin')
    return xfer_app.as_user(xfer_app.sam)


def test_a_queue_with_an_unknown_strategy_is_refused(xfer_app):
    headers = _admin_api(xfer_app)
    resp = xfer_app.client.post('/api/admin/queues', json={
        'slug': 'returns', 'display_name': 'Returns', 'routing_strategy': 'least_busy',
    }, headers=headers)

    assert resp.status_code == 400 and 'routing_strategy' in resp.get_json()['error']
    assert Queue.query.filter_by(slug='returns').count() == 0


def test_a_known_strategy_is_kept(xfer_app):
    headers = _admin_api(xfer_app)
    resp = xfer_app.client.post('/api/admin/queues', json={
        'slug': 'returns', 'display_name': 'Returns', 'routing_strategy': 'skill_based',
    }, headers=headers)

    assert resp.status_code in (200, 201)
    assert Queue.query.filter_by(slug='returns').one().routing_strategy == 'skill_based'


def test_changing_a_queue_to_an_unknown_strategy_is_refused(xfer_app):
    headers = _admin_api(xfer_app)
    queue = Queue(workspace_id=xfer_app.call.workspace_id, slug='returns', display_name='Returns')
    db.session.add(queue)
    db.session.commit()

    resp = xfer_app.client.put(f'/api/admin/queues/{queue.id}', json={'routing_strategy': 'least_busy'},
                               headers=headers)

    assert resp.status_code == 400
    assert Queue.query.get(queue.id).routing_strategy == 'round_robin'


def test_a_priority_outside_1_to_10_is_refused(xfer_app):
    headers = _admin_api(xfer_app)
    for bad in (0, 11, '3', 2.5):
        resp = xfer_app.client.post('/api/admin/queues', json={
            'slug': 'returns', 'display_name': 'Returns', 'default_priority': bad,
        }, headers=headers)
        assert resp.status_code == 400, bad
    assert Queue.query.filter_by(slug='returns').count() == 0

"""A queue's busy-agent count covers only this workspace's agents on that queue.

``agents:busy`` is one global set of user ids. Counted raw, every queue's
/status and wallboard row would report every workspace's busy agents, which
in hosted mode tells one visitor how many other visitors are on calls.
"""
from app.services.queue_service import QueueService


class FakeRedis:
    def __init__(self):
        self.sets = {}

    def sadd(self, key, *values):
        self.sets.setdefault(key, set()).update(str(v) for v in values)

    def smembers(self, key):
        return set(self.sets.get(key, set()))


def _service(redis, workspace_id):
    return QueueService(redis, workspace_id=workspace_id)


def test_busy_agents_are_this_workspaces_agents_on_this_queue():
    redis = FakeRedis()
    ws_a, ws_b = _service(redis, 11), _service(redis, 12)
    # Agents 1 and 2 are A's, on A's sales queue; 3 is on A's support queue;
    # 4 is B's, on B's sales queue (same slug, different workspace).
    redis.sadd(ws_a._ws_agents_key('sales'), 1, 2)
    redis.sadd(ws_a._ws_agents_key('support'), 3)
    redis.sadd(ws_b._ws_agents_key('sales'), 4)
    redis.sadd('agents:busy', 1, 3, 4)
    redis.sadd('agents:available', 2)

    assert ws_a.get_busy_agents('sales') == ['1']
    assert ws_a.get_busy_agents('support') == ['3']
    assert ws_b.get_busy_agents('sales') == ['4']


def test_no_one_busy_on_a_queue_nobody_activated():
    redis = FakeRedis()
    redis.sadd('agents:busy', 1, 2)
    assert _service(redis, 11).get_busy_agents('billing') == []


def test_metrics_report_the_scoped_count(monkeypatch):
    redis = FakeRedis()
    ws_a, ws_b = _service(redis, 11), _service(redis, 12)
    redis.sadd(ws_a._ws_agents_key('sales'), 1)
    redis.sadd(ws_b._ws_agents_key('sales'), 2, 3)
    redis.sadd('agents:busy', 1, 2, 3)
    for svc in (ws_a, ws_b):
        monkeypatch.setattr(svc, 'get_queue_status', lambda q: {'queue_id': q, 'depth': 0})
        monkeypatch.setattr(svc, '_calculate_service_level', lambda q, threshold_seconds=60, **_k: None)
    monkeypatch.setattr('app.models.queue.Queue.find_by_slug', staticmethod(lambda slug: None))

    assert ws_a.get_queue_metrics('sales')['busy_agents'] == 1
    assert ws_b.get_queue_metrics('sales')['busy_agents'] == 2

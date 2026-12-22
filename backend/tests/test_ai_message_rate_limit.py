"""Injecting messages into a live AI call is rate-limited, like Say.

Both ways of speaking to the AI mid-call (an agent's ai-message, a
supervisor's inject-message) are bounded, because every request is a
SignalWire command and a moderation check.
"""
import pytest

from test_call_transfer import xfer_app  # noqa: F401  (fixture)


class CountingRedis:
    """Just the INCR/TTL/EXPIRE surface rate_limit uses."""

    def __init__(self):
        self.counts = {}

    def pipeline(self):
        redis, ops = self, []

        class Pipe:
            def incr(self, key):
                ops.append(('incr', key))

            def ttl(self, key):
                ops.append(('ttl', key))

            def execute(self):
                out = []
                for op, key in ops:
                    if op == 'incr':
                        redis.counts[key] = redis.counts.get(key, 0) + 1
                        out.append(redis.counts[key])
                    else:
                        out.append(60)
                return out
        return Pipe()

    def expire(self, key, seconds):
        return True


@pytest.mark.parametrize('path, blueprint', [
    ('/api/calls/{id}/ai-message', None),
    ('/api/ai/inject-message', 'ai_control'),
])
def test_speaking_to_a_live_ai_is_rate_limited(xfer_app, monkeypatch, path, blueprint):
    from flask import current_app
    if blueprint:
        from app.api.ai_control import ai_control_bp
        current_app._get_current_object().register_blueprint(ai_control_bp, url_prefix='/api/ai')
    import app.services.redis_service as redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: CountingRedis.shared)
    CountingRedis.shared = CountingRedis()
    url = path.format(id=xfer_app.call.id)
    statuses = [xfer_app.client.post(url, json={}, headers=xfer_app.as_user(xfer_app.sam)).status_code
                for _ in range(31)]
    assert 429 not in statuses[:30]
    assert statuses[30] == 429

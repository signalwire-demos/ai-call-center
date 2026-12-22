"""A short Redis lock: one holder at a time, across workers.

The holder's token keeps a slow holder from releasing a lock that already
expired and passed to another (RELEASE_LUA deletes the key only if it still
holds that token).
"""
import time
import uuid
from contextlib import contextmanager

RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@contextmanager
def redis_lock(redis_client, key, ttl_seconds, wait_seconds):
    """Yields True once this caller holds ``key`` (waiting up to
    ``wait_seconds`` for it), or False if it is still held by another after
    that, or Redis can't be reached. The caller decides what going ahead
    without it means."""
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait_seconds
    held = False
    while True:
        try:
            if redis_client.set(key, token, nx=True, ex=ttl_seconds):
                held = True
                break
        except Exception:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    try:
        yield held
    finally:
        if held:
            try:
                redis_client.eval(RELEASE_LUA, 1, key, token)
            except Exception:
                pass  # it expires on its own

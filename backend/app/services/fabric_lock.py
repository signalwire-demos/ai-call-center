"""One mutex around every change to SignalWire webhook URLs.

The boot sync, the on-demand sync endpoint and the rehost action all rewrite
the same phone-number and Fabric-resource fields. Without a shared lock a slow
boot sync can finish after an operator's re-point and put dead hosts back.

Redis ``SET NX`` with an owner token. The lease is short and renewed by a
heartbeat thread for as long as the holder is working (an inventory of a big
space is many sequential REST calls); renewal is owner-checked, so if the lease
was ever lost the holder learns about it and ``assert_held()`` stops further
writes instead of interleaving with the new holder. Release deletes the key
only if we still own it.

If Redis is unavailable the operation proceeds unlocked (single-process dev),
which is logged.
"""
import logging
import threading
import time
import uuid
from contextlib import contextmanager

logger = logging.getLogger(__name__)

LOCK_KEY = 'fabric_url_mutation_lock'
LOCK_TTL_SECONDS = 60           # short lease ...
RENEW_EVERY_SECONDS = 15        # ... kept alive while the holder works
ACQUIRE_TIMEOUT_SECONDS = 60    # how long a caller waits for the current holder

_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""
_RENEW = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""


class FabricLockBusy(RuntimeError):
    """Another URL mutation is still running."""


class FabricLockLost(RuntimeError):
    """Our lease expired or was taken; the caller must not write any more."""


EXPIRY_SAFETY_SECONDS = 2   # refuse writes this long before Redis would drop the key


class _Lease:
    def __init__(self, rc, token: str, acquired_at: float):
        self.rc = rc
        self.token = token
        self.lost = False
        # Conservative: measured from the moment before each SET/renew request
        # went out, so a slow round-trip can only make us stricter.
        self.expires_at = acquired_at + LOCK_TTL_SECONDS
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._heartbeat, name='fabric-lock-renew', daemon=True)

    def start(self):
        self._thread.start()

    def _heartbeat(self):
        while not self._stop.wait(RENEW_EVERY_SECONDS):
            if not self.renew():
                return

    def expired(self) -> bool:
        return time.monotonic() >= self.expires_at - EXPIRY_SAFETY_SECONDS

    def renew(self) -> bool:
        """Extend the lease if we still own it. Marks the lease lost otherwise."""
        started = time.monotonic()
        if self.expired():
            ok = False   # Redis may already have handed the key to someone else
        else:
            try:
                ok = bool(self.rc.eval(_RENEW, 1, LOCK_KEY, self.token, LOCK_TTL_SECONDS))
            except Exception as exc:
                logger.warning("[fabric_lock] renew failed (%s); treating the lease as lost", exc)
                ok = False
        if ok:
            self.expires_at = started + LOCK_TTL_SECONDS
        else:
            self.lost = True
            logger.error("[fabric_lock] lease lost while work was in progress; further writes are refused")
        return ok

    def release(self):
        self._stop.set()
        try:
            self.rc.eval(_RELEASE, 1, LOCK_KEY, self.token)
        except Exception as exc:
            logger.warning("[fabric_lock] release failed: %s", exc)


_current = threading.local()


def assert_held() -> None:
    """Call before every write made under ``fabric_url_mutation``.

    No-op when no lease is active on this thread (Redis unavailable, or a
    caller that never took the lock, e.g. tests). Raises FabricLockLost once
    the lease has been lost.
    """
    lease = getattr(_current, 'lease', None)
    if lease is None:
        return
    # Expiry is judged locally: a renewal that is still blocked on a slow
    # Redis round-trip must not let writes continue past the lease.
    if lease.lost or lease.expired():
        lease.lost = True
        raise FabricLockLost("the webhook URL mutation lock was lost; aborting before writing")


def _redis():
    try:
        from app.services.redis_service import get_redis_client
        return get_redis_client()
    except Exception:
        return None


@contextmanager
def fabric_url_mutation(*, wait_seconds: float = ACQUIRE_TIMEOUT_SECONDS):
    rc = _redis()
    if rc is None:
        logger.warning("[fabric_lock] Redis unavailable; proceeding without the URL mutation lock")
        yield
        return
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait_seconds
    while True:
        attempt_started = time.monotonic()
        try:
            if rc.set(LOCK_KEY, token, nx=True, ex=LOCK_TTL_SECONDS):
                break
        except Exception as exc:
            logger.warning("[fabric_lock] Redis error (%s); proceeding without the lock", exc)
            yield
            return
        if time.monotonic() >= deadline:
            raise FabricLockBusy("another webhook URL change is still running; retry shortly")
        time.sleep(0.25)
    lease = _Lease(rc, token, attempt_started)
    lease.start()
    _current.lease = lease
    try:
        yield lease
    finally:
        _current.lease = None
        lease.release()

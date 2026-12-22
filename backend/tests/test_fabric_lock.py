"""fabric_url_mutation: owner-token lease, renewal, loss detection, release."""
import time

import pytest

from app.services import fabric_lock as mod


class FakeRedis:
    """Just enough: SET NX EX, GET, EVAL of the two scripts, and a clock we control."""

    def __init__(self):
        self.store = {}
        self.ttl = {}
        self.now = 1000.0

    def _alive(self, key):
        exp = self.ttl.get(key)
        if exp is not None and exp <= self.now:
            self.store.pop(key, None); self.ttl.pop(key, None)
        return key in self.store

    def set(self, key, value, nx=False, ex=None):
        if nx and self._alive(key):
            return False
        self.store[key] = value
        self.ttl[key] = self.now + ex if ex else None
        return True

    def get(self, key):
        return self.store.get(key) if self._alive(key) else None

    def eval(self, script, numkeys, key, token, *args):
        if self.get(key) != token:
            return 0
        if 'expire' in script:
            self.ttl[key] = self.now + int(args[0])
            return 1
        del self.store[key]; self.ttl.pop(key, None)
        return 1


@pytest.fixture()
def rc(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(mod, '_redis', lambda: fake)
    monkeypatch.setattr(mod, 'RENEW_EVERY_SECONDS', 3600)   # no background renewals during tests
    return fake


def test_lock_is_taken_released_and_owner_checked(rc):
    with mod.fabric_url_mutation() as lease:
        assert rc.get(mod.LOCK_KEY) == lease.token
        mod.assert_held()                       # fine while held
    assert rc.get(mod.LOCK_KEY) is None         # released


def test_second_holder_waits_then_gets_busy(rc, monkeypatch):
    monkeypatch.setattr(mod.time, 'sleep', lambda s: None)
    with mod.fabric_url_mutation():
        with pytest.raises(mod.FabricLockBusy):
            with mod.fabric_url_mutation(wait_seconds=0):
                pass


def test_renew_extends_our_lease_only(rc):
    with mod.fabric_url_mutation() as lease:
        rc.now += mod.LOCK_TTL_SECONDS - 5
        assert lease.renew() is True
        assert rc.ttl[mod.LOCK_KEY] == rc.now + mod.LOCK_TTL_SECONDS
        assert lease.lost is False


def test_lost_lease_refuses_further_writes(rc):
    with mod.fabric_url_mutation() as lease:
        # Lease expires and someone else takes the key.
        rc.now += mod.LOCK_TTL_SECONDS + 1
        assert rc.set(mod.LOCK_KEY, 'someone-else', nx=True, ex=60)
        assert lease.renew() is False and lease.lost is True
        with pytest.raises(mod.FabricLockLost):
            mod.assert_held()
    # Release must not delete the other holder's key.
    assert rc.get(mod.LOCK_KEY) == 'someone-else'


def test_assert_held_is_a_noop_outside_a_lease():
    mod.assert_held()


def test_without_redis_the_operation_still_runs(monkeypatch):
    monkeypatch.setattr(mod, '_redis', lambda: None)
    with mod.fabric_url_mutation() as lease:
        assert lease is None
        mod.assert_held()


def test_expired_lease_is_rejected_even_before_the_heartbeat_notices(rc, monkeypatch):
    clock = {'t': 5000.0}
    monkeypatch.setattr(mod.time, 'monotonic', lambda: clock['t'])
    with mod.fabric_url_mutation() as lease:
        clock['t'] += mod.LOCK_TTL_SECONDS - mod.EXPIRY_SAFETY_SECONDS - 1
        mod.assert_held()                                   # still inside the lease
        clock['t'] += 2                                     # past the safety margin, heartbeat silent
        with pytest.raises(mod.FabricLockLost):
            mod.assert_held()
        assert lease.lost is True
        assert lease.renew() is False                       # a late renewal does not resurrect it


def test_successful_renewal_moves_the_local_expiry(rc, monkeypatch):
    clock = {'t': 7000.0}
    monkeypatch.setattr(mod.time, 'monotonic', lambda: clock['t'])
    with mod.fabric_url_mutation() as lease:
        first = lease.expires_at
        clock['t'] += 20
        assert lease.renew() is True
        assert lease.expires_at == first + 20

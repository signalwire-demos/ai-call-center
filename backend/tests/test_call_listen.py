"""Listen: one SignalWire tap per call, shared, and actually stopped.

Listeners on a call share one tap, so two of them don't put two taps into
one audio room (every frame heard twice). The tap's id is the control_id we
send, because the command's reply is the call record and carries no tap id,
and Stop uses it, so a tap doesn't stream on until its call ends.
"""
from types import SimpleNamespace

import pytest

from app.services import call_listen

SID = 'call-1'


class ListenRedis:
    def __init__(self):
        self.kv, self.sets, self.plain, self.expiries = {}, {}, {}, []

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True

    def delete(self, *keys):
        for key in keys:
            self.kv.pop(key, None)
            self.sets.pop(key, None)
            self.plain.pop(key, None)

    def sadd(self, key, *members):
        self.plain.setdefault(key, set()).update(members)

    def srem(self, key, *members):
        self.plain.get(key, set()).difference_update(members)

    def smembers(self, key):
        return set(self.plain.get(key, set()))

    def expire(self, key, seconds):
        self.expiries.append(key)

    def eval(self, script, numkeys, key, token):
        assert script == call_listen._RELEASE_LOCK_LUA
        if self.kv.get(key) == token:
            del self.kv[key]
            return 1
        return 0

    def zadd(self, key, mapping, xx=False):
        zset = self.sets.setdefault(key, {})
        if xx:
            zset.update({m: s for m, s in mapping.items() if m in zset})
            return 0
        added = sum(1 for m in mapping if m not in zset)
        zset.update(mapping)
        return added

    def zrem(self, key, *members):
        for m in members:
            self.sets.get(key, {}).pop(m, None)

    def zremrangebyscore(self, key, low, high):
        zset = self.sets.get(key, {})
        for m in [m for m, score in zset.items() if score <= high]:
            del zset[m]

    def zrange(self, key, start, end):
        return list(self.sets.get(key, {}))

    def zcard(self, key):
        return len(self.sets.get(key, {}))

    def zscore(self, key, member):
        return self.sets.get(key, {}).get(member)


class TapAPI:
    """The command endpoint's reply is the call record, never a tap id."""

    def __init__(self, fail=False):
        self.taps, self.stops, self.fail = [], [], fail

    def tap_call(self, sid, uri, *, control_id, direction):
        if self.fail:
            raise RuntimeError('tap refused')
        self.taps.append((sid, control_id))
        return {'id': sid, 'status': 'answered'}

    def stop_tap(self, sid, control_id):
        self.stops.append((sid, control_id))
        return {'id': sid, 'status': 'answered'}


@pytest.fixture()
def env():
    return SimpleNamespace(call=SimpleNamespace(signalwire_call_sid=SID), redis=ListenRedis(), api=TapAPI())


def _start(env, user, now, session='panel-a'):
    """(control_id, started); the panel's ``joined`` is checked separately."""
    control_id, started, _joined = call_listen.start(
        env.call, user, session, 'wss://host/ws/tap-stream/call-1', env.api, env.redis, now=now)
    return control_id, started


def _stop(env, user, session='panel-a', now=None):
    return call_listen.stop(env.call, user, env.api, env.redis, session=session, now=now)


def test_stop_ends_the_tap_by_the_id_it_was_started_with(env):
    control_id, started = _start(env, 1, now=100)
    assert started and env.api.taps == [(SID, control_id)]
    assert call_listen.listening(env.call, 1, env.redis, session='panel-a')

    assert _stop(env, 1, now=101) is True
    assert env.api.stops == [(SID, control_id)]
    assert not call_listen.listening(env.call, 1, env.redis)


def test_listening_alongside_someone_else_shares_the_tap(env):
    first, _ = _start(env, 1, now=100)
    assert _start(env, 2, now=102) == (first, False)
    assert len(env.api.taps) == 1

    assert _stop(env, 1, now=103) is False
    assert env.api.stops == []                           # 2 still listening
    assert _stop(env, 2, now=104) is True
    assert env.api.stops == [(SID, first)]


def test_a_second_panel_of_the_same_person_keeps_listening_when_the_first_stops(env):
    first, _ = _start(env, 1, now=100, session='panel-a')
    assert _start(env, 1, now=101, session='panel-b') == (first, False)
    assert _stop(env, 1, session='panel-a', now=102) is False
    assert env.api.stops == []
    assert call_listen.listening(env.call, 1, env.redis, session='panel-b')


def test_stop_with_no_panel_ends_all_of_that_persons_listening(env):
    # What the desktop sends as the person answers a ring into the call.
    first, _ = _start(env, 1, now=100, session='panel-a')
    _start(env, 1, now=101, session='panel-b')
    assert call_listen.listening(env.call, 1, env.redis)
    assert _stop(env, 1, session=None, now=102) is True
    assert env.api.stops == [(SID, first)]


def test_listening_again_from_the_same_panel_is_not_a_new_listener(env):
    first = call_listen.start(env.call, 1, 'panel-a', 'wss://t', env.api, env.redis, now=100)
    call_listen.mark_live(env.redis, SID)
    again = call_listen.start(env.call, 1, 'panel-a', 'wss://t', env.api, env.redis, now=130)
    assert first[2] is True and again == (first[0], False, False)
    assert len(env.api.taps) == 1


def test_a_renewal_answered_after_stop_leaves_the_panel_stopped(env):
    _start(env, 1, now=100)
    call_listen.mark_live(env.redis, SID)
    assert call_listen.renew(env.call, 1, 'panel-a', 'wss://t', env.api, env.redis, now=130) is True
    assert _stop(env, 1, now=131) is True
    # The renewal sent before Stop, answered after it.
    assert call_listen.renew(env.call, 1, 'panel-a', 'wss://t', env.api, env.redis, now=132) is False
    assert not call_listen.listening(env.call, 1, env.redis)
    assert len(env.api.taps) == 1


def test_renewing_restarts_a_tap_that_went_quiet(env):
    # The tap's stream closed mid-call (a restart): its panel, still
    # listening, would otherwise wait on a silent tap for good.
    first, _ = _start(env, 1, now=100)
    call_listen.mark_live(env.redis, SID)
    call_listen.mark_closed(env.redis, SID)
    assert call_listen.renew(env.call, 1, 'panel-a', 'wss://t', env.api, env.redis, now=130) is True
    second = env.api.taps[-1][1]
    assert second != first and env.api.stops == [(SID, first)]
    # With audio, a renewal leaves the tap alone.
    call_listen.mark_live(env.redis, SID)
    assert call_listen.renew(env.call, 1, 'panel-a', 'wss://t', env.api, env.redis, now=160) is True
    assert len(env.api.taps) == 2


def test_a_reloaded_panel_does_not_keep_the_tap_running(env):
    # Listening, then a reload: the first panel never says Stop, and the new
    # one (a new name) listens and stops.
    first, _ = _start(env, 1, now=100, session='before-reload')
    call_listen.mark_live(env.redis, SID)
    _start(env, 1, now=110, session='after-reload')
    assert _stop(env, 1, session='after-reload', now=120) is False   # the first panel may still be there
    stale = 100 + call_listen.LISTENER_STALE_SECONDS + 1
    # Its audio still flowing, the relay finds nobody left and stops it.
    assert call_listen.stop_if_unheard(env.redis, SID, lambda: env.api, now=stale) is True
    assert env.api.stops == [(SID, first)]


def test_a_panel_that_keeps_saying_so_is_kept(env):
    _start(env, 1, now=100)
    call_listen.mark_live(env.redis, SID)
    assert call_listen.renew(env.call, 1, 'panel-a', 'wss://t', env.api, env.redis, now=150) is True
    assert call_listen.stop_if_unheard(env.redis, SID, lambda: env.api, now=220) is False
    assert env.api.stops == []


def test_the_relay_check_skips_a_round_while_the_tap_is_changing(env):
    _start(env, 1, now=100)
    env.redis.set(call_listen._lock_key(SID), 'someone-else')
    assert call_listen.stop_if_unheard(env.redis, SID, lambda: env.api, now=1000) is False
    assert env.api.stops == []


def test_a_stop_that_fails_keeps_the_tap_to_try_again(env):
    first, _ = _start(env, 1, now=100)
    call_listen.mark_live(env.redis, SID)

    def refused(sid, control_id):
        raise RuntimeError('stop refused')
    env.api.stop_tap = refused
    assert _stop(env, 1, now=101) is False
    # Still recorded: a Listen meanwhile shares the tap still streaming ...
    assert _start(env, 2, now=102) == (first, False)
    assert _stop(env, 2, now=103) is False
    # ... and the relay's next check, nobody listening, stops it.
    del env.api.stop_tap
    assert call_listen.stop_if_unheard(env.redis, SID, lambda: env.api, now=104) is True
    assert env.api.stops == [(SID, first)]
    assert env.redis.get(call_listen._control_key(SID)) is None


def test_a_tap_with_audio_is_shared_however_old(env):
    first, _ = _start(env, 1, now=100)
    call_listen.mark_live(env.redis, SID)
    assert _start(env, 2, now=100 + 3600) == (first, False)


def test_audio_keeps_the_tap_and_its_listeners_from_expiring(env):
    _start(env, 1, now=100)
    env.redis.expiries.clear()
    call_listen.mark_live(env.redis, SID)
    assert {call_listen._control_key(SID), call_listen._listeners_key(SID)} <= set(env.redis.expiries)


def test_a_tap_that_went_quiet_is_replaced(env):
    first, _ = _start(env, 1, now=100)
    call_listen.mark_live(env.redis, SID)
    call_listen.mark_closed(env.redis, SID)  # its stream closed (e.g. a restart)

    second, started = _start(env, 2, now=100 + call_listen.START_GRACE_SECONDS + 1)
    assert started and second != first
    assert env.api.stops == [(SID, first)]
    assert env.api.taps == [(SID, first), (SID, second)]


def test_starts_and_stops_wait_for_one_another(env, monkeypatch):
    # Another request is starting or stopping this call's tap.
    monkeypatch.setattr(call_listen, 'LOCK_WAIT_SECONDS', 0.1)
    env.redis.set(call_listen._lock_key(SID), 'someone-else')
    with pytest.raises(call_listen.ListenBusy):
        _start(env, 1, now=100)
    with pytest.raises(call_listen.ListenBusy):
        _stop(env, 1, now=100)
    assert env.api.taps == [] and env.api.stops == []

    del env.redis.kv[call_listen._lock_key(SID)]
    assert _start(env, 1, now=100)[1] is True
    assert env.redis.get(call_listen._lock_key(SID)) is None  # released


def test_a_refused_tap_leaves_nobody_listening(env):
    env.api.fail = True
    with pytest.raises(RuntimeError):
        _start(env, 1, now=100)
    assert not call_listen.listening(env.call, 1, env.redis)
    assert env.redis.get(call_listen._control_key(SID)) is None
    assert env.redis.get(call_listen._lock_key(SID)) is None
    env.api.fail = False
    assert _start(env, 1, now=101)[1] is True


class LostReplyAPI(TapAPI):
    """The tap starts, but its reply is lost; a stop then fails too."""

    def tap_call(self, sid, uri, *, control_id, direction):
        self.taps.append((sid, control_id))
        if len(self.taps) == 1:
            raise RuntimeError('timed out')
        return {'id': sid, 'status': 'answered'}

    def stop_tap(self, sid, control_id):
        self.stops.append((sid, control_id))
        if len(self.stops) == 1:
            raise RuntimeError('timed out')
        return {'id': sid, 'status': 'answered'}


def _lost_reply(env):
    env.api = LostReplyAPI()
    with pytest.raises(RuntimeError):
        _start(env, 1, now=100)
    return env.api.taps[0][1]


def test_a_tap_whose_reply_was_lost_is_stopped_when_nobody_listens(env):
    orphan = _lost_reply(env)
    call_listen.mark_live(env.redis, SID)            # it did start: audio arrives

    assert call_listen.stop_if_unheard(env.redis, SID, lambda: env.api, now=101) is True
    assert env.api.stops[-1] == (SID, orphan)


def test_a_listen_shares_a_tap_whose_reply_was_lost_instead_of_doubling_it(env):
    orphan = _lost_reply(env)
    call_listen.mark_live(env.redis, SID)

    assert _start(env, 1, now=101) == (orphan, False)
    assert len(env.api.taps) == 1


def test_a_tap_whose_reply_was_lost_and_that_never_streamed_is_replaced(env):
    orphan = _lost_reply(env)

    control_id, started = _start(env, 1, now=101)

    assert started and control_id != orphan
    assert (SID, orphan) in env.api.stops


def test_the_lock_outlasts_the_longest_tap_change():
    # Replacing a quiet tap can send three requests: stop it, start one, and
    # stop that one if its reply is lost. A lock that ran out first let
    # another Listen in to overwrite the tap record mid-change.
    from app.services.signalwire_api import REQUEST_TIMEOUT_SECONDS
    assert call_listen.LOCK_TTL_SECONDS > 3 * REQUEST_TIMEOUT_SECONDS


def test_the_tap_commands_are_the_documented_ones():
    from app.services.signalwire_api import SignalWireAPI
    api = SignalWireAPI.__new__(SignalWireAPI)
    sent = []
    api._call_command = lambda call_id, command, params=None: sent.append((call_id, command, params)) or {}

    api.tap_call(SID, 'wss://host/ws/tap-stream/call-1', control_id='c1', direction='both')
    api.stop_tap(SID, 'c1')
    (_, tap, tap_params), (_, stop, stop_params) = sent
    assert tap == 'calling.tap' and tap_params['control_id'] == 'c1'
    assert tap_params['tap'] == {'type': 'audio', 'params': {'direction': 'both'}}
    # The relay and the page decode PCMU; unset, it's the call's own codec.
    assert tap_params['device'] == {'type': 'ws', 'params': {'uri': 'wss://host/ws/tap-stream/call-1',
                                                              'codec': 'PCMU'}}
    assert (stop, stop_params) == ('calling.tap.stop', {'control_id': 'c1'})


def test_the_relay_marks_the_tap_live_while_audio_arrives(monkeypatch):
    from app.services import redis_service, tap_relay
    redis = ListenRedis()
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: redis)
    monkeypatch.setattr(tap_relay, 'verify_tap_stream_signature', lambda *_a: True)
    monkeypatch.setattr(tap_relay.socketio, 'emit', lambda *_a, **_k: None)
    seen = []
    frames = iter([b'\xff' * 160, b'\xff' * 160, None])

    class Socket:
        def receive(self):
            frame = next(frames)
            seen.append(redis.get(call_listen._live_key(SID)))
            return frame

    from flask import Flask
    with Flask(__name__).test_request_context('/ws/tap-stream/call-1?expires=1&signature=x'):
        tap_relay._handle_tap_stream(Socket(), SID)
    assert seen[1] == '1'                                    # live once audio came in
    assert redis.get(call_listen._live_key(SID)) is None     # and not after the stream closed


# -- the renew endpoint -------------------------------------------------------

from test_call_transfer import xfer_app  # noqa: E402,F401  (fixture)


def _endpoint_env(xfer_app, monkeypatch, permissions):
    """Kim, with ``permissions``, and the transfer fixture's call: one a
    person (Dana) is handling, in its conference."""
    from app import db
    import app.api.call_control as call_control
    xfer_app.kim.permissions = permissions
    db.session.commit()
    env = SimpleNamespace(call=xfer_app.call, redis=ListenRedis(), api=TapAPI())
    monkeypatch.setattr(call_control, 'get_redis_client', lambda: env.redis)
    monkeypatch.setattr(call_control, 'get_signalwire_api', lambda: env.api)
    # The relay's address comes from the deployment's public URL.
    monkeypatch.setattr(call_control, '_tap_uri', lambda _call: 'wss://host.example/ws/tap-stream/caller-leg-1')
    return env


def _listen_env(xfer_app, monkeypatch, permissions):
    """As _endpoint_env, with Kim listening from panel-a."""
    import time
    env = _endpoint_env(xfer_app, monkeypatch, permissions)
    call_listen.start(env.call, xfer_app.kim.id, 'panel-a', 'wss://t', env.api, env.redis, now=time.time())
    call_listen.mark_live(env.redis, env.call.signalwire_call_sid)
    return env


def _renew(xfer_app):
    return xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/monitor/renew', json={'session': 'panel-a'},
                                headers=xfer_app.as_user(xfer_app.kim))


def test_a_renewal_after_the_call_went_to_a_person_needs_that_permission(xfer_app, monkeypatch):
    # Listening began while the AI had the call; Kim may listen to AI calls only.
    env = _listen_env(xfer_app, monkeypatch, {'can_listen_ai_calls': True})
    resp = _renew(xfer_app)
    assert resp.status_code == 200 and resp.get_json()['listening'] is False
    assert not call_listen.listening(env.call, xfer_app.kim.id, env.redis)
    assert len(env.api.stops) == 1   # she was the only listener


def test_a_renewal_with_the_permission_keeps_listening(xfer_app, monkeypatch):
    env = _listen_env(xfer_app, monkeypatch, {'can_listen_ai_calls': True, 'can_listen_human_calls': True})
    resp = _renew(xfer_app)
    assert resp.status_code == 200 and resp.get_json()['listening'] is True
    assert env.api.stops == [] and len(env.api.taps) == 1


def _monitor(xfer_app, action):
    return xfer_app.client.post(f'/api/call-control/{xfer_app.call.id}/monitor/{action}', json={'session': 'panel-a'},
                                headers=xfer_app.as_user(xfer_app.kim))


def test_listening_to_a_call_a_person_is_handling_taps_the_callers_leg(xfer_app, monkeypatch):
    # A tap, not a conference join: the page never dials one.
    env = _endpoint_env(xfer_app, monkeypatch, {'can_listen_human_calls': True})
    resp = _monitor(xfer_app, 'start')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['monitor_type'] == 'tap' and 'dial_address' not in body
    assert env.api.taps == [('caller-leg-1', body['control_id'])]
    assert call_listen.listening(env.call, xfer_app.kim.id, env.redis, session='panel-a')
    assert not [k for k in env.redis.kv if k.startswith('conference_join:')]
    assert [e for e in xfer_app.events if e[0] == 'monitor'][-1][1]['action'] == 'start'

    assert _monitor(xfer_app, 'stop').status_code == 200
    assert env.api.stops == [('caller-leg-1', body['control_id'])]


def test_listening_to_a_call_a_person_is_handling_needs_that_permission(xfer_app, monkeypatch):
    env = _endpoint_env(xfer_app, monkeypatch, {'can_listen_ai_calls': True})
    resp = _monitor(xfer_app, 'start')
    assert resp.status_code == 403
    assert resp.get_json()['missing_permissions'] == ['can_listen_human_calls']
    assert env.api.taps == []


# -- their own line joining a call ends their listening -----------------------
# A Listen leaves the listener Available, so routing can offer them a call
# mid-listen. Once they take one, its audio is on their line: the Listen
# stops, on every call, rather than playing over it.

def test_joining_a_call_stops_every_listen_of_theirs(env):
    other = SimpleNamespace(signalwire_call_sid='call-2')
    call_listen.start(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=100)
    call_listen.start(env.call, 7, 'panel-b', 'wss://t', env.api, env.redis, now=100)
    call_listen.start(other, 7, 'panel-c', 'wss://t', env.api, env.redis, now=100)
    call_listen.start(other, 8, 'panel-d', 'wss://t', env.api, env.redis, now=100)

    left = call_listen.stop_everywhere(7, env.api, env.redis, now=110)

    assert sorted(left) == [SID, 'call-2']
    assert not call_listen.listening(env.call, 7, env.redis)
    assert not call_listen.listening(other, 7, env.redis)
    assert call_listen.listening(other, 8, env.redis, session='panel-d')
    assert [sid for sid, _ in env.api.stops] == [SID]      # call-2 still has a listener
    assert call_listen.stop_everywhere(7, env.api, env.redis, now=120) == []


def test_a_listen_already_dropped_is_not_reported(env):
    call_listen.start(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=100)
    call_listen.start(env.call, 8, 'panel-b', 'wss://t', env.api, env.redis,
                      now=100 + call_listen.LISTENER_STALE_SECONDS + 1)    # panel-a pruned as stale
    assert call_listen.stop_everywhere(7, env.api, env.redis, now=200) == []
    assert env.redis.smembers(call_listen._user_calls_key(7)) == set()


def test_a_busy_tap_still_ends_their_listening(env, monkeypatch):
    # Someone else holds the call's tap lock past the wait (a worker that
    # died holding it, say). Their listening ends anyway, and their panel's
    # renewal says so; the relay stops the tap once nobody is listening.
    call_listen.start(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=100)
    monkeypatch.setattr(call_listen, 'LOCK_WAIT_SECONDS', 0.1)
    env.redis.set(call_listen._lock_key(SID), 'someone-else')

    assert call_listen.stop_everywhere(7, env.api, env.redis, now=110) == [SID]
    assert not call_listen.listening(env.call, 7, env.redis)
    assert env.api.stops == []

    del env.redis.kv[call_listen._lock_key(SID)]
    assert call_listen.renew(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=120) is False
    assert call_listen.stop_if_unheard(env.redis, SID, lambda: env.api, now=120) is True


def test_a_renewal_cannot_bring_back_a_listener_the_join_removed(env):
    # The join's lock-free removal lands between a renewal's check and its
    # update: the renewal must not re-add them.
    call_listen.start(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=100)
    zscore = env.redis.zscore
    checks = []

    def zscore_then_removed(key, member):
        score = zscore(key, member)
        if not checks:
            checks.append(score)
            env.redis.zrem(call_listen._listeners_key(SID), call_listen._member(7, 'panel-a'))
        return score
    env.redis.zscore = zscore_then_removed

    assert call_listen.renew(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=110) is False
    assert not call_listen.listening(env.call, 7, env.redis)


def test_a_renewal_keeps_their_listening_findable(env):
    # A Listen renewed past the index's expiry is still found when they join.
    call_listen.start(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=100)
    env.redis.delete(call_listen._user_calls_key(7))
    call_listen.mark_live(env.redis, SID)
    assert call_listen.renew(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=110) is True
    assert call_listen.stop_everywhere(7, env.api, env.redis, now=120) == [SID]


def test_one_panel_stopping_keeps_the_others_call_on_record(env):
    call_listen.start(env.call, 7, 'panel-a', 'wss://t', env.api, env.redis, now=100)
    call_listen.start(env.call, 7, 'panel-b', 'wss://t', env.api, env.redis, now=100)
    call_listen.stop(env.call, 7, env.api, env.redis, session='panel-a', now=110)
    assert env.redis.smembers(call_listen._user_calls_key(7)) == {SID}
    call_listen.stop(env.call, 7, env.api, env.redis, session='panel-b', now=110)
    assert env.redis.smembers(call_listen._user_calls_key(7)) == set()


def test_the_join_tells_their_panels_and_the_call(xfer_app, monkeypatch):
    env = _listen_env(xfer_app, monkeypatch, {'can_listen_human_calls': True})
    from app.services import redis_service, signalwire_api
    import app.services.callcenter_socketio as cc_sio
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: env.redis)
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api', lambda: env.api)
    call_events = []
    monkeypatch.setattr(cc_sio, 'emit_call_event',
                        lambda call_id, event_type, data, call_sid=None: call_events.append((event_type, data)))

    call_listen.stop_for_join(xfer_app.kim.id)
    assert env.api.stops == []                    # not on the join's own request
    xfer_app.run('_stop_for_join')

    assert len(env.api.stops) == 1
    assert ('listen_ended', {'call_id': xfer_app.call.id, 'call_sid': 'caller-leg-1', 'reason': 'joined_a_call'},
            str(xfer_app.kim.id)) in xfer_app.emits
    assert call_events == [('monitor', {'action': 'stop', 'monitor_type': 'tap', 'agent': 'kim@example.test',
                                        'reason': 'joined_a_call'})]


def test_stop_when_not_listening_tells_the_call_nothing(xfer_app, monkeypatch):
    # The desktop sends it on every answer, listening or not.
    env = _endpoint_env(xfer_app, monkeypatch, {'can_listen_human_calls': True})
    resp = _monitor(xfer_app, 'stop')
    assert resp.status_code == 200 and resp.get_json()['listening'] is False
    assert env.api.stops == []
    assert not [e for e in xfer_app.events if e[0] == 'monitor']

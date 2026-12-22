"""A hangup SignalWire did not take is tried again.

The teardown is recorded before the leg is hung up and is never repeated,
so a timeout or a 5xx on the hangup request has to be retried; dropped, it
leaves the caller on a line the desktop shows as ended.
"""
from types import SimpleNamespace

import pytest

from app.services import call_watchdog


@pytest.fixture
def api(monkeypatch):
    calls = SimpleNamespace(answers=[], asked=[], background=[], slept=[])

    def end_call(sid):
        calls.asked.append(sid)
        answer = calls.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    import app.services.signalwire_api as signalwire_api
    monkeypatch.setattr(signalwire_api, 'get_signalwire_api',
                        lambda: SimpleNamespace(end_call=end_call))
    import app as app_pkg
    monkeypatch.setattr(app_pkg.socketio, 'start_background_task',
                        lambda fn, *a: calls.background.append((fn, a)))
    monkeypatch.setattr(app_pkg.socketio, 'sleep', lambda s: calls.slept.append(s))
    return calls


def _in_app(fn):
    from flask import Flask
    with Flask(__name__).app_context():
        return fn()


def test_a_hangup_that_is_taken_is_not_retried(api):
    api.answers = [{}]
    _in_app(lambda: call_watchdog._hang_up_leg('leg-1'))
    assert api.asked == ['leg-1'] and api.background == []


@pytest.mark.parametrize('status', [404, 410, 422])
def test_a_leg_that_is_already_gone_is_not_retried(api, status):
    api.answers = [Exception(f'Failed to end call: {status}')]
    _in_app(lambda: call_watchdog._hang_up_leg('leg-1'))
    assert api.background == []


@pytest.mark.parametrize('error', [Exception('Failed to end call: 503'), TimeoutError('timed out')])
def test_a_hangup_that_was_not_taken_is_tried_again_until_it_is(api, error):
    api.answers = [error]
    _in_app(lambda: call_watchdog._hang_up_leg('leg-1'))
    assert len(api.background) == 1

    fn, args = api.background[0]
    api.answers = [Exception('Failed to end call: 500'), {}]
    fn(*args)
    assert api.asked == ['leg-1', 'leg-1', 'leg-1']
    assert api.slept == list(call_watchdog.HANGUP_RETRY_DELAYS[:2])


def test_the_retries_stop_after_the_last_delay(api):
    from flask import Flask
    api.answers = [Exception('Failed to end call: 500')] * len(call_watchdog.HANGUP_RETRY_DELAYS)
    call_watchdog._retry_hang_up(Flask(__name__), 'leg-1')
    assert len(api.asked) == len(call_watchdog.HANGUP_RETRY_DELAYS)

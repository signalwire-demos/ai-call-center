"""The caller bot's verdict keeps the bot's own log (/api/testing/verdict).

The bot stops talking when it hears the far end, and only its own log
(interrupted / barged / text_heard_approx) shows how much got out. Kept with
the finished run, it tells the product missing the caller's words apart from
the bot cutting itself off.
"""
import json

import pytest
from flask import Flask

from app.api import testing_harness as harness
from test_queue_delegation import FakeRedis


@pytest.fixture()
def redis(monkeypatch):
    client = FakeRedis()
    from app.services import redis_service
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: client)
    return client


def _post(body, run_id='run1'):
    app = Flask(__name__)
    with app.test_request_context(f'/?run_id={run_id}', method='POST', json=body):
        resp = harness.receive_verdict.__wrapped__()
    return resp


CUT_OFF = {
    'role': 'assistant',
    'content': 'Hi, this is Marcus Reed. I was charged twice for my last order.',
    'interrupted': True, 'barged': True, 'barge_elapsed_ms': 1180,
    'text_heard_approx': 'Hi, this is Marcus',
}


def test_the_bots_own_log_is_kept_without_its_prompts(redis):
    body = {
        'call_id': 'c1',
        'post_prompt_data': {'raw': '{}', 'parsed': [{'mission': 'm'}]},
        'raw_call_log': [
            {'role': 'system', 'content': 'You are Marcus Reed ...'},
            {'role': 'user', 'content': 'This call may be recorded.'},
            CUT_OFF,
        ],
        'call_log': [{'role': 'assistant', 'content': 'flattened, no barge fields'}],
    }
    _post(body)
    record = json.loads(redis.get(harness._verdict_key('run1')))
    assert record['parsed'] == {'mission': 'm'}
    assert record['call_log'] == [
        {'role': 'user', 'content': 'This call may be recorded.'}, CUT_OFF]


def test_call_log_is_the_fallback_and_junk_is_ignored(redis):
    _post({'call_log': [CUT_OFF]}, run_id='run2')
    assert json.loads(redis.get(harness._verdict_key('run2')))['call_log'] == [CUT_OFF]
    _post({'raw_call_log': {'not': 'a list'}}, run_id='run3')
    assert json.loads(redis.get(harness._verdict_key('run3')))['call_log'] == []

"""Privileged conference-join shapes must come from a server-minted token.

``/api/conferences/agent-conference`` is an unauthenticated SWML webhook (only
SignalWire is supposed to call it) that harvests params from ~10 request
locations, including the raw query string of the dialled address. Every
privileged member shape (silent monitor, whisper/coach audio, barge, takeover)
is authorized by a separate endpoint that mints a ``conference_join:<token>``
Redis entry. These tests pin that the webhook honours those shapes only from
such a token, so the permission gates on the observer endpoints can't be
side-stepped by dialling the public resource with your own query string.
"""
import json

import pytest
from flask import Flask

from app.api import conferences as conferences_api


class _FakeRedis:
    """Only ``get`` is exercised by the webhook."""

    def __init__(self, entries=None):
        self.entries = entries or {}

    def get(self, key):
        value = self.entries.get(key)
        return None if value is None else json.dumps(value)


@pytest.fixture()
def webhook_client(monkeypatch, listen_stops):
    """Bare app with the conferences blueprint; DB/base-URL stubbed out.

    Returns ``(client, set_token)``: call ``set_token(token, payload)`` to
    stage a Redis join token, or leave it unset for the no-token case.
    """
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(conferences_api.conferences_bp, url_prefix='/api/conferences')

    store = _FakeRedis()
    monkeypatch.setattr(conferences_api, 'redis_client', store)
    monkeypatch.setattr(conferences_api, 'get_base_url', lambda: 'https://demo.invalid')

    def set_token(token, payload):
        store.entries[f'conference_join:{token}'] = payload

    return app.test_client(), set_token


@pytest.fixture()
def listen_stops(monkeypatch):
    """Whose Listen a join stopped (call_listen.stop_for_join)."""
    from app.services import call_listen
    stops = []
    monkeypatch.setattr(call_listen, 'stop_for_join', stops.append)
    return stops


def _join_params(swml):
    """Pull the join_conference params out of a webhook SWML response."""
    main = swml['sections']['main']
    for step in main:
        if isinstance(step, dict) and 'join_conference' in step:
            return step['join_conference']
    return None


# ---------------------------------------------------------------------------
# Untrusted params can only produce a normal join
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('privileged_type', ['whisper', 'barge', 'monitor', 'escalation'])
def test_dialled_address_cannot_request_a_privileged_join(webhook_client, privileged_type):
    """The real vector: SignalWire hands us the dialled address in ``To``,
    query string and all, and that string is parsed into parsed_params, so
    dialling ``/public/agent-conference-swml?type=whisper&…`` would bring an
    attacker-chosen join type to the SWML builder. Every join needs a token,
    so here the attacker holds one for an ordinary join and adds the rest.
    """
    client, set_token = webhook_client
    set_token('tok-normal', {'agent_id': '4', 'conf': 'interaction-abc123'})

    resp = client.post(
        '/api/conferences/agent-conference',
        data={'To': (
            f'/public/agent-conference-swml?token=tok-normal&conf=interaction-abc123&agent_id=4'
            f'&type={privileged_type}&whisper_mode=true'
            f'&agent_call_sid=call-victim-leg'
        )},
    )

    assert resp.status_code == 200
    params = _join_params(resp.get_json())
    assert params is not None
    assert params['name'] == 'interaction-abc123'
    # No coach audio, and none of the silent/persistent-membership flags.
    assert 'coach' not in params
    assert params.get('muted') is not True
    # Falls through to the ordinary agent join.
    assert params['end_on_exit'] is True
    assert params['beep'] == 'onEnter'


@pytest.mark.parametrize('privileged_type', ['whisper', 'barge', 'monitor'])
def test_direct_query_string_cannot_request_a_privileged_join(
    webhook_client, privileged_type,
):
    """Belt-and-braces on the endpoint's own query string.

    `type` is not read from request.args, so this passes as the handler
    stands; it keeps it that way if someone ever wires request.args into
    parsed_params.
    """
    client, set_token = webhook_client
    set_token('tok-normal', {'agent_id': '4', 'conf': 'interaction-abc123'})

    resp = client.post(
        '/api/conferences/agent-conference'
        f'?token=tok-normal&conf=interaction-abc123&agent_id=4&type={privileged_type}'
        '&agent_call_sid=call-victim-leg'
    )

    params = _join_params(resp.get_json())
    assert 'coach' not in params
    assert params['end_on_exit'] is True


def test_json_body_cannot_request_takeover(webhook_client):
    """Takeover ends the AI leg and bridges the caller to the customer: the
    single most damaging shape to leave reachable from raw params."""
    client, set_token = webhook_client
    set_token('tok-normal', {'agent_id': '4', 'conf': 'interaction-abc123'})

    resp = client.post(
        '/api/conferences/agent-conference?token=tok-normal',
        json={
            'conf': 'interaction-abc123',
            'agent_id': 4,
            'vars': {'type': 'takeover', 'call_sid': 'call-customer'},
        },
    )

    body = resp.get_json()
    rendered = json.dumps(body)
    assert 'execute_rpc' not in rendered
    assert 'call:call-customer' not in rendered
    assert _join_params(body)['name'] == 'interaction-abc123'


def test_context_pii_is_not_played_from_the_query_string(webhook_client):
    """`context` becomes pre-join TTS of AI-collected caller details."""
    client, set_token = webhook_client
    set_token('tok-normal', {'agent_id': '4', 'conf': 'interaction-abc123'})

    resp = client.post(
        '/api/conferences/agent-conference?token=tok-normal',
        json={
            'conf': 'interaction-abc123',
            'agent_id': 4,
            'vars': {'context': {'customer_name': 'Jane Doe', 'account_number': '9911'}},
        },
    )

    rendered = json.dumps(resp.get_json())
    assert 'Jane Doe' not in rendered
    assert '9911' not in rendered


# ---------------------------------------------------------------------------
# A minted token still works
# ---------------------------------------------------------------------------


def test_token_grants_whisper_coach_shape(webhook_client):
    client, set_token = webhook_client
    set_token('tok-whisper', {
        'agent_id': '7',
        'conf': 'interaction-abc123',
        'type': 'whisper',
        'agent_call_sid': 'call-agent-leg',
    })

    resp = client.post('/api/conferences/agent-conference?token=tok-whisper')

    params = _join_params(resp.get_json())
    assert params['coach'] == 'call-agent-leg'
    assert params['beep'] == 'false'
    assert params['end_on_exit'] is False


@pytest.mark.parametrize('whisper_on', [True, False])
def test_the_agent_whisper_plays_only_when_the_workspace_wants_it(webhook_client, monkeypatch, whisper_on):
    """Settings > Call Handling > Agent Whisper: the AI's summary is read to
    the agent before the join (the caller waits while it plays) unless the
    workspace turns it off."""
    seen = []
    monkeypatch.setattr(conferences_api, '_agent_whisper_on',
                        lambda call_db_id, agent_id: seen.append((call_db_id, agent_id)) or whisper_on)
    client, set_token = webhook_client
    set_token('tok-answer', {
        'agent_id': '7', 'conf': 'interaction-abc123', 'call_id': 42,
        'context': {'customer_name': 'Ana', 'reason': 'a refund'},
    })

    main = client.post('/api/conferences/agent-conference?token=tok-answer').get_json()['sections']['main']
    plays = [step['play']['url'] for step in main if isinstance(step, dict) and 'play' in step]
    assert seen == [(42, 7)]
    if whisper_on:
        assert len(plays) == 1 and plays[0].startswith('say:') and 'Ana' in plays[0]
    else:
        assert plays == []
    assert _join_params({'sections': {'main': main}})['name'] == 'interaction-abc123'


def test_token_grants_monitor_shape(webhook_client):
    client, set_token = webhook_client
    set_token('tok-monitor', {
        'agent_id': '7', 'conf': 'interaction-abc123', 'type': 'monitor',
    })

    params = _join_params(
        client.post('/api/conferences/agent-conference?token=tok-monitor').get_json()
    )
    assert params['muted'] is True
    assert params['start_on_enter'] is False


def test_token_conference_wins_over_query_string(webhook_client):
    """Otherwise a valid token for your own call could be re-pointed at
    someone else's conference with `?token=<valid>&conf=<other>`."""
    client, set_token = webhook_client
    set_token('tok-monitor', {
        'agent_id': '7', 'conf': 'interaction-mine', 'type': 'monitor',
    })

    resp = client.post(
        '/api/conferences/agent-conference'
        '?token=tok-monitor&conf=interaction-someone-else'
    )

    assert _join_params(resp.get_json())['name'] == 'interaction-mine'


@pytest.mark.parametrize('query', [
    'conf=interaction-abc123&agent_id=4',
    'agent_id=4',
    'token=no-such-token&conf=interaction-abc123&agent_id=4',
])
def test_a_join_without_a_valid_token_joins_nobody(webhook_client, query):
    """The bare ``?conf=&agent_id=`` join, and the per-agent ``?agent_id=``
    one, are anyone's to send: honoured, a subscriber could join any call as
    its handling agent, and their leaving would hang the caller up."""
    client, _set_token = webhook_client

    body = client.post(f'/api/conferences/agent-conference?{query}').get_json()

    assert _join_params(body) is None
    assert 'hangup' in body['sections']['main']


# ---------------------------------------------------------------------------
# A join ends the joiner's Listen (on any call): its audio is on their line
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('join_type', [None, 'barge', 'backup'])
def test_joining_a_call_ends_the_joiners_listening(webhook_client, listen_stops, join_type):
    client, set_token = webhook_client
    payload = {'agent_id': '7', 'conf': 'interaction-abc123'}
    if join_type:
        payload['type'] = join_type
    set_token('tok-join', payload)

    resp = client.post('/api/conferences/agent-conference?token=tok-join')

    assert _join_params(resp.get_json())['name'] == 'interaction-abc123'
    assert listen_stops == [7]


def test_a_join_without_a_token_cannot_end_someones_listening(webhook_client, listen_stops):
    """The bare legacy join is anyone's to send: naming agent 7 must not stop
    agent 7's Listen."""
    client, _set_token = webhook_client
    resp = client.post('/api/conferences/agent-conference?conf=interaction-abc123&agent_id=7')
    assert _join_params(resp.get_json()) is None
    assert listen_stops == []


def test_a_token_speaks_for_its_own_agent_only(webhook_client, listen_stops):
    client, set_token = webhook_client
    set_token('tok-join', {'agent_id': '7', 'conf': 'interaction-abc123'})
    client.post('/api/conferences/agent-conference?token=tok-join&agent_id=8')
    assert listen_stops == [7]


def test_a_second_takeover_line_is_turned_away_before_it_joins(webhook_client, listen_stops, monkeypatch):
    """Refused after joining, it would be hung up as a member whose leaving
    ends the conference (call_takeover.admit_join)."""
    from app.services import call_takeover
    monkeypatch.setattr(call_takeover, 'admit_join', lambda call_id, token: token == 'tok-a')
    client, set_token = webhook_client
    for token in ('tok-a', 'tok-b'):
        set_token(token, {'agent_id': '7', 'conf': 'interaction-abc123', 'call_id': 41, 'type': 'takeover'})

    admitted = client.post('/api/conferences/agent-conference?token=tok-a').get_json()
    refused = client.post('/api/conferences/agent-conference?token=tok-b').get_json()

    assert _join_params(admitted)['name'] == 'interaction-abc123'
    assert _join_params(refused) is None
    assert 'hangup' in refused['sections']['main']
    assert listen_stops == [7]


def test_a_silent_monitor_join_is_a_listen_itself(webhook_client, listen_stops):
    client, set_token = webhook_client
    set_token('tok-monitor', {'agent_id': '7', 'conf': 'interaction-abc123', 'type': 'monitor'})
    client.post('/api/conferences/agent-conference?token=tok-monitor')
    assert listen_stops == []


def test_a_refused_whisper_leaves_their_listening_alone(webhook_client, listen_stops):
    client, set_token = webhook_client
    set_token('tok-whisper', {'agent_id': '7', 'conf': 'interaction-abc123', 'type': 'whisper'})
    resp = client.post('/api/conferences/agent-conference?token=tok-whisper')
    assert _join_params(resp.get_json()) is None
    assert listen_stops == []

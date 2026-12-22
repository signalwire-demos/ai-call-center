"""The reserved hangup_hook: forward hangups to the backend, never handoffs.

SignalWire calls an AI session's hangup_hook whenever the session ends, a
handoff to another agent or the queue included. The hook at an AI-to-AI
handoff carries channel_active true; the one at the caller's hangup carries
false. Forwarding a handoff's hook would close (and hang up) a call whose
caller is still on the line.
"""
import os
import sys

import pytest

AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

main_agent = pytest.importorskip(
    'main_agent',
    reason='needs the signalwire SDK; runs in the agents image',
)


class _Probe(main_agent.CallCenterAgent):
    pass


@pytest.fixture
def hook(monkeypatch):
    posts = []

    class _Thread:
        def __init__(self, target, daemon=None):
            self._target = target

        def start(self):
            self._target()

    import requests
    monkeypatch.setattr(main_agent.threading, 'Thread', _Thread)
    monkeypatch.setattr(requests, 'post', lambda url, json=None, **kw: posts.append((url, json)))
    agent = _Probe(name='probe', route='/probe')
    fn = agent._tool_registry._swaig_functions['hangup_hook']
    return (lambda raw: fn.handler({}, raw)), posts


def _hook_data(channel_active, **global_data):
    return {
        'call_id': 'leg-1',
        'channel_active': channel_active,
        'global_data': {'call_db_id': 7, 'ctk': 'tok', **global_data},
    }


def test_a_hangup_is_forwarded(hook):
    fire, posts = hook
    fire(_hook_data(False))
    assert len(posts) == 1
    url, body = posts[0]
    assert url.endswith('/api/internal/caller-hung-up')
    assert body == {'call_db_id': 7, 'ctk': 'tok', 'call_id': 'leg-1', 'agent': 'probe'}


@pytest.mark.parametrize('channel_active', [True, None, 'true', 'yes'])
def test_a_handoff_or_an_unreadable_hook_is_not(hook, channel_active):
    fire, posts = hook
    fire(_hook_data(channel_active))
    assert posts == []


def test_a_string_false_counts_as_a_hangup(hook):
    fire, posts = hook
    fire(_hook_data('false'))
    assert len(posts) == 1


def test_a_hook_without_a_call_row_is_not_forwarded(hook):
    fire, posts = hook
    data = _hook_data(False)
    data['global_data'].pop('call_db_id')
    fire(data)
    assert posts == []

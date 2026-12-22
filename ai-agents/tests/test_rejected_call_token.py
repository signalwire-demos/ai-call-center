"""A request naming a call it cannot prove it is handling gets nothing of
that call's, and nothing of the template workspace's either.

The agent routes are public and call ids are sequential. The backend mints a
token per call and the agent only forwards it, so a call id whose token the
backend refuses is somebody guessing. Such a request is not served the
template config (the operator's own knowledge base and external tools on a
self-hosted install), the call id is not kept for the tools to write with,
and the render registers no leg on the call.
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
import backend_link  # noqa: E402
import knowledge  # noqa: E402
import mcp_tools  # noqa: E402


class _Resp:
    def __init__(self, status):
        self.status_code = status
        self.ok = status == 200

    def json(self):
        return {'workspace_id': 3}


def test_a_refused_token_is_reported_as_rejected_and_not_cached(monkeypatch):
    import requests
    calls = []
    monkeypatch.setattr(requests, 'get', lambda *a, **k: calls.append(k) or _Resp(403))
    assert backend_link.fetch_call_context('41', 'forged') is main_agent._CTX_REJECTED
    assert backend_link.fetch_call_context('41', 'forged') is main_agent._CTX_REJECTED
    assert len(calls) == 2


@pytest.fixture
def render(monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://cc.example.test')
    seen = {'mcp': [], 'kb': [], 'posts': []}
    monkeypatch.setattr(knowledge, 'attach_knowledge_search',
                        lambda agent, collection_override=None: seen['kb'].append(collection_override))
    monkeypatch.setattr(mcp_tools, 'attach_mcp_gateways',
                        lambda agent, ctx: seen['mcp'].append(ctx) or [])
    monkeypatch.setattr(mcp_tools, 'preload_mcp_context', lambda *a, **k: None)
    import requests
    monkeypatch.setattr(requests, 'post', lambda url, **k: seen['posts'].append((url, k.get('json'))))

    def _render(ctx, body=None):
        monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: ctx)
        agent = main_agent.SupportAISpecialist()._create_ephemeral_copy()
        main_agent.capture_base_url(
            {'call_db_id': '41', 'ctk': 'forged'},
            body if body is not None else {'call': {'call_id': 'their-leg'}}, {}, agent)
        return agent, agent._render_swml(), seen

    return _render


def test_a_rejected_call_gets_no_tools_no_callback_and_is_forgotten(render):
    agent, swml, seen = render(main_agent._CTX_REJECTED)
    assert seen['mcp'] == [] and seen['kb'] == []
    assert 'call_db_id' not in (agent._global_data or {})
    assert 'ctk' not in (agent._global_data or {})
    assert '/api/webhooks/post-prompt' not in swml
    import time
    time.sleep(0.2)          # the leg registration runs on a thread
    assert seen['posts'] == []


def test_a_call_the_backend_vouches_for_is_served_as_before(render):
    agent, swml, seen = render({'workspace_id': 3, 'public_url': 'https://cc.example.test'})
    assert agent._global_data['call_db_id'] == '41'
    assert '/api/webhooks/post-prompt' in swml
    import time
    time.sleep(0.2)
    assert [(u.rsplit('/', 1)[-1], b['ctk']) for u, b in seen['posts']] == [('register-ai-leg', 'forged')]


def test_a_render_naming_no_call_gets_no_knowledge_base_or_tools(monkeypatch):
    """Anyone can fetch an agent route. With no call there is no workspace
    to answer for, and the template is the operator's own on a self-hosted
    install."""
    seen = []
    monkeypatch.setattr(knowledge, 'attach_knowledge_search',
                        lambda agent, collection_override=None: seen.append('kb'))
    monkeypatch.setattr(mcp_tools, 'attach_mcp_gateways',
                        lambda agent, ctx: seen.append('mcp') or [])
    monkeypatch.setattr(mcp_tools, 'preload_mcp_context', lambda *a, **k: None)
    agent = main_agent.SupportAISpecialist()._create_ephemeral_copy()
    main_agent.capture_base_url({}, {}, {}, agent)
    assert seen == []

"""The agents' callback URLs carry the webhook password and the agent's own
basic-auth login, so their host comes from the operator: the call-context's
public URL, else PUBLIC_URL. Never X-Forwarded-Host or Host, which any
requester sets.

The SDK also builds its SWAIG webhook URLs from X-Forwarded-Host, which it
stores on the shared agent at the top of every request, before its auth
check; a request landing while another reads its body leaves its host there
for that render. Each render pins its own copy to the operator URL.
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

FORGED = {'x-forwarded-host': 'evil.example', 'x-forwarded-proto': 'https',
          'host': 'evil.example'}


@pytest.fixture
def render(monkeypatch):
    monkeypatch.delenv('PUBLIC_URL', raising=False)
    monkeypatch.delenv('AGENT_BASE_URL', raising=False)
    monkeypatch.setattr(knowledge, 'attach_knowledge_search',
                        lambda agent, collection_override=None: None)
    monkeypatch.setattr(mcp_tools, 'attach_mcp_gateways', lambda *a, **k: [])
    monkeypatch.setattr(mcp_tools, 'preload_mcp_context', lambda *a, **k: None)

    def _render(ctx, master_proxy=None):
        monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: ctx)
        master = main_agent.SupportAISpecialist()
        # What the SDK's header detection left on the shared agent.
        master._proxy_url_base = master_proxy
        agent = master._create_ephemeral_copy()
        main_agent.capture_base_url({'call_db_id': '7', 'ctk': 'tok'}, {}, FORGED, agent)
        return master, agent, agent._render_swml()

    return _render


def test_the_call_context_url_wins_over_forwarded_headers(render):
    _, agent, swml = render({'public_url': 'https://cc.example.test'})

    assert 'evil.example' not in swml
    assert 'cc.example.test/api/webhooks/post-prompt' in swml
    assert 'cc.example.test/support-ai/swaig' in swml
    assert agent._global_data['agent_base_url'] == 'https://cc.example.test'


def test_a_host_left_on_the_shared_agent_does_not_reach_this_render(render):
    master, _, swml = render({'public_url': 'https://cc.example.test'},
                             master_proxy='https://evil.example')

    assert 'evil.example' not in swml
    assert 'cc.example.test/support-ai/swaig' in swml
    # Pinned on the copy only.
    assert master._proxy_url_base == 'https://evil.example'


def test_without_a_call_context_the_env_url_is_used(render, monkeypatch):
    monkeypatch.setenv('PUBLIC_URL', 'https://env.example.test/')
    _, agent, swml = render(None)

    assert 'evil.example' not in swml
    assert 'env.example.test/api/webhooks/post-prompt' in swml
    assert agent._global_data['agent_base_url'] == 'https://env.example.test'


def test_with_no_operator_url_the_headers_are_not_used(render, monkeypatch):
    # The compose default is the agents' internal address, not a public URL.
    monkeypatch.setenv('AGENT_BASE_URL', 'http://ai-agents:8080')
    _, agent, swml = render(None)

    assert 'evil.example' not in swml
    assert 'post-prompt' not in swml
    assert 'agent_base_url' not in (agent._global_data or {})

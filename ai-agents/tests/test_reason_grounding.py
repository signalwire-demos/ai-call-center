"""Reason-grounded preload: the KB passages matching the caller's
stated reason ride in the specialist prompt, so the first answer is grounded
without the model having to elect a tool call. Mirrors the sales catalog
preload; see preload_reason_grounding for why it exists.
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
import knowledge  # noqa: E402


class _Agent:
    _inbound_caller_memory = True

    def __init__(self):
        self.sections = []

    def prompt_add_section(self, title, body=None, **kw):
        self.sections.append((title, body))


def test_formatter_names_the_reason_and_every_passage():
    text = knowledge._format_grounding_section('return process', [
        {'content': 'Returns within 30 days.', 'section': 'Returns'},
        {'content': 'Refunds take 5 days.', 'filename': 'policy.md'},
    ])
    assert 'transferred about: return process' in text
    assert '- [Returns] Returns within 30 days.' in text
    assert '- [policy.md] Refunds take 5 days.' in text
    assert 'Never describe a process' in text


def test_formatter_is_empty_when_nothing_matched():
    assert knowledge._format_grounding_section('anything', []) == ''
    assert knowledge._format_grounding_section('anything', [{'content': ''}]) == ''


def test_preload_injects_a_section_for_a_matching_reason(monkeypatch):
    monkeypatch.setattr(knowledge, 'DATABASE_URL', 'postgresql://x')
    calls = []

    def fake_search(collection, query, top_k, conn, contact_id=None):
        calls.append((collection, query, top_k))
        return [{'content': 'Returns within 30 days.', 'score': 0.61},
                {'content': 'noise', 'score': 0.05}]

    monkeypatch.setattr(knowledge, 'do_search', fake_search)
    agent = _Agent()
    knowledge.preload_reason_grounding(
        agent, 'support_knowledge', {'global_data': {'reason': 'how to return a product'}})
    assert calls == [('support_knowledge', 'how to return a product', 3)]
    assert len(agent.sections) == 1
    title, body = agent.sections[0]
    assert title == 'Company Knowledge For This Call'
    assert 'Returns within 30 days.' in body
    assert 'noise' not in body, 'below KB_MIN_SCORE must be dropped'


@pytest.mark.parametrize('body_params', [
    {}, {'global_data': {}}, {'global_data': {'reason': 'hi'}},
])
def test_no_usable_reason_means_no_query(monkeypatch, body_params):
    monkeypatch.setattr(knowledge, 'DATABASE_URL', 'postgresql://x')
    monkeypatch.setattr(knowledge, 'do_search',
                        lambda *a, **k: pytest.fail('must not query'))
    agent = _Agent()
    knowledge.preload_reason_grounding(agent, 'support_knowledge', body_params)
    assert agent.sections == []


def test_outbound_agents_are_left_alone(monkeypatch):
    monkeypatch.setattr(knowledge, 'DATABASE_URL', 'postgresql://x')
    monkeypatch.setattr(knowledge, 'do_search',
                        lambda *a, **k: pytest.fail('must not query'))
    agent = _Agent()
    agent._inbound_caller_memory = False
    knowledge.preload_reason_grounding(agent, 'sales_knowledge',
                                        {'global_data': {'reason': 'pricing question'}})
    assert agent.sections == []


def test_a_search_failure_is_non_fatal(monkeypatch):
    monkeypatch.setattr(knowledge, 'DATABASE_URL', 'postgresql://x')

    def boom(*a, **k):
        raise RuntimeError('db down')

    monkeypatch.setattr(knowledge, 'do_search', boom)
    agent = _Agent()
    knowledge.preload_reason_grounding(agent, 'support_knowledge',
                                        {'global_data': {'reason': 'return process'}})
    assert agent.sections == []


def test_transfer_to_ai_specialist_drops_a_phone_number_name():
    """The queue path already scrubbed this; the AI path forwarded it raw."""
    assert main_agent.CallCenterAgent._clean_customer_name('+12025550149') == ''
    assert main_agent.CallCenterAgent._clean_customer_name('Fred Jamison') == 'Fred Jamison'


def test_executions_do_not_query(monkeypatch):
    """The callback runs before every SWAIG POST too; only renders need it."""
    monkeypatch.setattr(knowledge, 'DATABASE_URL', 'postgresql://x')
    monkeypatch.setattr(knowledge, 'do_search',
                        lambda *a, **k: pytest.fail('must not query on an execution'))
    agent = _Agent()
    knowledge.preload_reason_grounding(
        agent, 'support_knowledge',
        {'function': 'search_knowledge', 'global_data': {'reason': 'return process'}})
    assert agent.sections == []


def test_the_same_reason_is_queried_once(monkeypatch):
    monkeypatch.setattr(knowledge, 'DATABASE_URL', 'postgresql://x')
    knowledge._grounding_cache.clear()
    calls = []
    monkeypatch.setattr(knowledge, 'do_search',
                        lambda *a, **k: calls.append(1) or [{'content': 'Returns within 30 days.', 'score': 0.7}])
    for _ in range(3):
        agent = _Agent()
        knowledge.preload_reason_grounding(
            agent, 'support_knowledge', {'global_data': {'reason': 'Return Process'}})
        assert len(agent.sections) == 1
    assert len(calls) == 1


def test_the_section_scopes_policies_to_the_catalog():
    text = knowledge._format_grounding_section('smartphone warranty', [
        {'content': 'One-year warranty on all products.', 'section': 'Warranty'},
    ])
    assert 'ONLY to products in our catalog' in text
    assert 'we do not sell it' in text

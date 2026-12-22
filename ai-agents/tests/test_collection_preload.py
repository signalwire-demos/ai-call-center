"""Whole-collection preload: a knowledge-base collection small enough to
carry rides in the specialist prompt entire, so a policy answer never
depends on the model electing a search_knowledge call. Bigger collections
fall back to the reason-matched passages (test_reason_grounding.py).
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


class _Agent:
    def __init__(self):
        self.sections = []

    def prompt_add_section(self, title, body=None, **kw):
        self.sections.append((title, body))


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.result = None

    def execute(self, sql, params=None):
        self.db.statements.append(sql)
        if sql.startswith('SELECT to_regclass'):
            self.result = [(None if self.db.rows is None else params[0],)]
        elif 'sum(length(content))' in sql:
            self.result = [(sum(len(r[2]) for r in self.db.rows),)]
        else:
            self.result = list(self.db.rows)

    def fetchone(self):
        return self.result[0]

    def fetchall(self):
        return self.result


class _Db:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def close(self):
        self.closed = True


@pytest.fixture
def db(monkeypatch):
    psycopg2 = pytest.importorskip('psycopg2', reason='installed in the agents image')

    holder = {}

    def connect(dsn):
        return holder['db']

    monkeypatch.setattr(psycopg2, 'connect', connect)

    def use(rows):
        holder['db'] = _Db(rows)
        return holder['db']

    return use


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(knowledge, 'DATABASE_URL', 'postgresql://x')
    knowledge._collection_cache.clear()
    yield
    knowledge._collection_cache.clear()


ROWS = [
    ('Returns', 'Returns', 'Return anything within 30 days.'),
    ('Warranty', 'Warranty', 'Two years on headphones.'),
    ('Returns', 'Returns', 'Refunds land in 3 to 5 days.'),
]


def test_reader_groups_passages_by_document_in_index_order(db):
    conn = db(ROWS)
    docs = knowledge.read_whole_collection('support_knowledge', 'dsn', 1000)
    assert docs == [
        ('Returns', 'Return anything within 30 days. Refunds land in 3 to 5 days.'),
        ('Warranty', 'Two years on headphones.'),
    ]
    assert any('chunks_support_knowledge' in s and 'ORDER BY id' in s for s in conn.statements)
    assert conn.closed


def test_reader_says_none_when_the_collection_is_too_big(db):
    conn = db(ROWS)
    assert knowledge.read_whole_collection('support_knowledge', 'dsn', 20) is None
    assert not any('ORDER BY id' in s for s in conn.statements), 'must not read the rows'


def test_reader_returns_nothing_for_an_unindexed_collection(db):
    db(None)
    assert knowledge.read_whole_collection('support_knowledge', 'dsn', 1000) == []


def test_reader_rejects_a_collection_name_that_is_not_an_identifier():
    with pytest.raises(ValueError):
        knowledge.read_whole_collection('x; drop table users', 'dsn', 1000)


def test_a_small_collection_lands_whole_in_the_prompt(db):
    db(ROWS)
    agent = _Agent()
    assert knowledge.preload_collection_knowledge(agent, 'support_knowledge', {}) is True
    [(title, body)] = agent.sections
    assert title == 'Company Knowledge'
    assert '### Returns\nReturn anything within 30 days. Refunds land in 3 to 5 days.' in body
    assert '### Warranty\nTwo years on headphones.' in body
    assert 'whole knowledge base' in body
    assert 'not the same as us not offering it' in body
    assert 'in any language' in body
    assert 'ONLY to products in our catalog' in body


def test_a_big_collection_declines_so_the_reason_passages_are_used(db, monkeypatch):
    monkeypatch.setattr(knowledge, 'KB_PRELOAD_MAX_CHARS', 20)
    db(ROWS)
    agent = _Agent()
    assert knowledge.preload_collection_knowledge(agent, 'support_knowledge', {}) is False
    assert agent.sections == []


def test_an_empty_collection_declines(db):
    db([])
    agent = _Agent()
    assert knowledge.preload_collection_knowledge(agent, 'support_knowledge', {}) is False
    assert agent.sections == []


def test_executions_do_not_query(monkeypatch):
    """The callback runs before every SWAIG POST too; only renders need it."""
    monkeypatch.setattr(knowledge, 'read_whole_collection',
                        lambda *a, **k: pytest.fail('must not query on an execution'))
    agent = _Agent()
    assert knowledge.preload_collection_knowledge(
        agent, 'support_knowledge', {'function': 'search_knowledge'}) is False
    assert agent.sections == []


def test_no_collection_or_no_database_means_no_query(monkeypatch):
    monkeypatch.setattr(knowledge, 'read_whole_collection',
                        lambda *a, **k: pytest.fail('must not query'))
    assert knowledge.preload_collection_knowledge(_Agent(), None, {}) is False
    monkeypatch.setattr(knowledge, 'DATABASE_URL', '')
    assert knowledge.preload_collection_knowledge(_Agent(), 'support_knowledge', {}) is False


def test_a_read_failure_is_non_fatal(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('db down')

    monkeypatch.setattr(knowledge, 'read_whole_collection', boom)
    agent = _Agent()
    assert knowledge.preload_collection_knowledge(agent, 'support_knowledge', {}) is False
    assert agent.sections == []


def test_the_collection_is_read_once_per_window(monkeypatch):
    calls = []
    monkeypatch.setattr(knowledge, 'read_whole_collection',
                        lambda *a, **k: calls.append(1) or [('Returns', 'Within 30 days.')])
    for _ in range(3):
        agent = _Agent()
        assert knowledge.preload_collection_knowledge(agent, 'support_knowledge', {}) is True
        assert len(agent.sections) == 1
    assert len(calls) == 1


def test_an_over_budget_answer_is_cached_too(monkeypatch):
    calls = []
    monkeypatch.setattr(knowledge, 'read_whole_collection',
                        lambda *a, **k: calls.append(1) or None)
    for _ in range(2):
        assert knowledge.preload_collection_knowledge(_Agent(), 'big_kb', {}) is False
    assert len(calls) == 1


def test_collections_are_cached_separately(monkeypatch):
    """Each workspace's collection is its own physical table: one tenant's
    documents must never be served from another's cache entry."""
    monkeypatch.setattr(knowledge, 'read_whole_collection',
                        lambda name, *a, **k: [(name, f'{name} text')])
    a, b = _Agent(), _Agent()
    knowledge.preload_collection_knowledge(a, 'ws7_support_knowledge', {})
    knowledge.preload_collection_knowledge(b, 'ws9_support_knowledge', {})
    assert 'ws7_support_knowledge text' in a.sections[0][1]
    assert 'ws9_support_knowledge text' in b.sections[0][1]
    assert 'ws7' not in b.sections[0][1]


@pytest.mark.parametrize('whole, expect_reason_lookup', [(True, False), (False, True)])
def test_the_render_uses_reason_passages_only_without_the_whole_collection(
        monkeypatch, whole, expect_reason_lookup):
    monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: {})
    monkeypatch.setattr(knowledge, 'attach_knowledge_search',
                        lambda agent, collection_override=None: 'support_knowledge')
    monkeypatch.setattr(mcp_tools, 'attach_mcp_gateways', lambda *a, **k: [])
    monkeypatch.setattr(mcp_tools, 'preload_mcp_context', lambda *a, **k: None)
    seen = []
    monkeypatch.setattr(knowledge, 'preload_collection_knowledge',
                        lambda agent, collection, body: seen.append(('whole', collection)) or whole)
    monkeypatch.setattr(knowledge, 'preload_reason_grounding',
                        lambda agent, collection, body: seen.append(('reason', collection)))

    agent = main_agent.SupportAISpecialist()
    main_agent.capture_base_url({}, {'global_data': {'reason': 'warranty'}}, {}, agent)

    assert ('whole', 'support_knowledge') in seen
    assert (('reason', 'support_knowledge') in seen) is expect_reason_lookup

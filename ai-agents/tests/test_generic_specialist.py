"""A queue without a dedicated AI agent gets the generic specialist.

Every queue whose ai_agent_route is blank or not a registered inbound
specialist resolves to /specialist, which configures itself per call from the
slug it is handed. Guessing ``/{slug}-ai`` instead would transfer to a route
that 404s, and the caller who chose the assistant would hear silence.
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


@pytest.mark.parametrize('slug, configured, expected', [
    ('sales', '/sales-ai', '/sales-ai'),
    ('support', '/support-ai', '/support-ai'),
    ('billing', '/support-ai', '/support-ai'),       # the seeded billing row
    ('billing', None, '/specialist'),                 # no route set
    ('shipping', '', '/specialist'),
    ('shipping', '/shipping-ai', '/specialist'),      # a guessed, unregistered route
    ('shipping', '/receptionist', '/specialist'),     # not an inbound specialist
    ('shipping', '/outbound-sales', '/specialist'),
])
def test_only_registered_inbound_specialists_are_honoured(slug, configured, expected):
    assert main_agent.resolve_specialist_route(slug, configured) == expected


def test_triage_map_never_names_a_route_that_does_not_exist():
    class _Agent:
        pass
    agent = _Agent()
    queues = [
        {'slug': 'sales', 'ai_agent_route': '/sales-ai'},
        {'slug': 'shipping', 'ai_agent_route': None},
        {'slug': 'legal', 'ai_agent_route': '/legal-ai'},
    ]
    # configure_triage_queues needs a real agent for contexts; exercise the
    # map expression it uses instead, through the resolver.
    routes = {q['slug']: main_agent.resolve_specialist_route(q['slug'], q.get('ai_agent_route'))
              for q in queues}
    assert routes == {'sales': '/sales-ai', 'shipping': '/specialist', 'legal': '/specialist'}
    for route in routes.values():
        assert route in main_agent.INBOUND_SPECIALIST_ROUTES | {main_agent.GENERIC_SPECIALIST_ROUTE}


class _Agent:
    def __init__(self):
        self.sections = []
        self.global_data = {}
        self.tools = {}

    def define_tool(self, name, handler=None, **kw):
        if name in self.tools:
            raise ValueError(f"Tool '{name}' already exists")
        self.tools[name] = handler

    def prompt_add_section(self, title, body=None, **kw):
        self.sections.append((title, body))

    def set_global_data(self, data):
        self.global_data.update(data)


SHIPPING_CTX = {
    'queues': [
        {'slug': 'shipping', 'display_name': 'Shipping',
         'description': 'Deliveries and parcels that have not arrived'},
        {'slug': 'legal', 'display_name': 'Legal', 'description': ''},
    ],
    'kb_assignments': {'shipping-ai': 'ws7_shipping_knowledge'},
    'mcp_gateways': [{'id': 1, 'bound_agent_ids': ['specialist']}],
}


def test_generic_specialist_configures_itself_from_the_render_query():
    agent = _Agent()
    slug = main_agent.configure_generic_specialist(agent, {'queue': 'shipping'}, {}, SHIPPING_CTX)
    assert slug == 'shipping'
    # KB: the per-queue id has a verified assignment, so use it; no physical
    # fallback name is ever derived from the slug.
    assert agent._kb_agent_id == 'shipping-ai'
    assert agent._kb_fallback_collection is None
    # MCP: no gateway bound to shipping-ai, one bound to the advertised id.
    assert agent._mcp_agent_id == 'specialist'
    title, body = agent.sections[0]
    assert title == 'Your Team'
    assert 'Shipping team' in body and 'parcels that have not arrived' in body


def test_generic_specialist_falls_back_to_the_advertised_id():
    """Settings saves KB/tool bindings under 'specialist' (the id AI_AGENTS
    lists); a queue with no per-queue binding uses those, when they exist."""
    ctx = dict(SHIPPING_CTX, kb_assignments={'specialist': 'ws7_general_knowledge'})
    agent = _Agent()
    slug = main_agent.configure_generic_specialist(agent, {'queue': 'legal'}, {}, ctx)
    assert slug == 'legal'
    assert agent._kb_agent_id == 'specialist'
    assert agent._mcp_agent_id == 'specialist'
    assert 'Legal team' in agent.sections[0][1]


def test_no_verified_kb_assignment_means_no_knowledge_tool():
    """With no assignment for either id, the advertised id would make
    attach_knowledge_search consult the template cache: the default
    workspace's collection, which is another tenant's knowledge."""
    agent = _Agent()
    slug = main_agent.configure_generic_specialist(agent, {'queue': 'legal'}, {}, SHIPPING_CTX)
    assert slug == 'legal'
    assert agent._kb_agent_id is None
    assert agent._kb_fallback_collection is None


def test_the_verified_queue_is_stashed_in_global_data_for_executions():
    """?queue= is on the render URL only; tool executions read global_data."""
    agent = _Agent()
    main_agent.configure_generic_specialist(agent, {'queue': 'shipping'}, {}, SHIPPING_CTX)
    assert agent.global_data == {'department': 'shipping', 'routed_department': 'shipping'}


def test_generic_specialist_reads_the_slug_from_global_data_on_executions():
    agent = _Agent()
    slug = main_agent.configure_generic_specialist(
        agent, {}, {'global_data': {'department': 'Legal'}}, SHIPPING_CTX)
    assert slug == 'legal'


def test_a_slug_outside_the_workspace_configures_nothing():
    """The route is public. `?queue=ws42_sales` must not bind anything."""
    agent = _Agent()
    for ctx in (None, {'queues': []}, SHIPPING_CTX):
        agent = _Agent()
        assert main_agent.configure_generic_specialist(agent, {'queue': 'ws42_sales'}, {}, ctx) == ''
        assert agent.sections == []
        assert not hasattr(agent, '_kb_agent_id')
        assert not hasattr(agent, '_kb_fallback_collection')


def test_generic_specialist_with_no_slug_stays_inert():
    agent = _Agent()
    assert main_agent.configure_generic_specialist(agent, {}, {}, None) == ''
    assert agent.sections == []
    assert not hasattr(agent, '_kb_agent_id')


def test_generic_specialist_sanitises_the_slug():
    agent = _Agent()
    slug = main_agent.configure_generic_specialist(
        agent, {'queue': 'ship ping/../x'}, {},
        {'queues': [{'slug': 'shippingx', 'display_name': 'X'}]})
    assert slug == 'shippingx'


@pytest.mark.parametrize('queues, expected', [
    ([{'slug': 'billing'}, {'slug': 'sales'}, {'slug': 'support'}], 'support'),
    ([{'slug': 'billing'}, {'slug': 'repairs', 'description': 'Broken hardware, general help'}], 'repairs'),
    ([{'slug': 'billing'}, {'slug': 'shipping'}], 'billing'),
    # A queue's name outranks a word in another queue's description.
    ([{'slug': 'front-desk', 'display_name': 'Front Desk', 'description': 'Reception and switchboard'},
      {'slug': 'warranty', 'display_name': 'Warranty', 'description': 'Warranty service and claims'}], 'front-desk'),
    ([{'slug': 'warranty', 'description': 'Warranty service and claims'}, {'slug': 'parts'}], 'warranty'),
    ([], ''),
])
def test_the_nothing_to_go_on_fallback_prefers_general_help(queues, expected):
    """Display-name order put every unsure caller in billing on the seeded floor."""
    assert main_agent._pick_fallback_queue(queues) == expected


def test_routing_guidance_names_only_the_queues_that_exist():
    text = main_agent._routing_guidance([{'slug': 'repairs'}, {'slug': 'returns'}])
    assert 'not when' in text and 'billing' not in text.split('For this floor')[0]
    assert 'For this floor' not in text  # no standard-taxonomy examples
    text = main_agent._routing_guidance([{'slug': 'support'}, {'slug': 'billing'}, {'slug': 'sales'}])
    assert 'is support' in text and 'billing is only money' in text and 'are sales' in text


def test_transfer_to_ai_specialist_carries_the_queue_slug_to_the_generic_route(monkeypatch):
    """The URL is how the generic specialist learns its team."""
    monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: None)

    class _Triage(main_agent.CallCenterAgent):
        def __init__(self):
            self._queue_ai_map = {'sales': '/sales-ai', 'shipping': '/specialist'}

        def _require_caller_language(self, raw_data):
            return None

        def _clean_customer_name(self, value):
            return value

        def _record_transfer_decision(self, *a, **k):
            pass

    raw = {'global_data': {'agent_base_url': 'https://agents.test', 'call_db_id': 5, 'ctk': 'tok'},
           'call_log': []}
    result = main_agent.CallCenterTriageAgent._send_to_ai_specialist(
        _Triage(), {'department': 'shipping', 'customer_name': 'Ana'}, raw)
    swml = [a for a in result.action if 'SWML' in a][0]['SWML']
    dest = swml['sections']['main'][0]['transfer']['dest']
    assert dest.startswith('https://agents.test/specialist?')
    assert 'queue=shipping' in dest and 'call_db_id=5' in dest and 'ctk=tok' in dest

    result = main_agent.CallCenterTriageAgent._send_to_ai_specialist(
        _Triage(), {'department': 'sales', 'customer_name': 'Ana'}, raw)
    swml = [a for a in result.action if 'SWML' in a][0]['SWML']
    dest = swml['sections']['main'][0]['transfer']['dest']
    assert dest.startswith('https://agents.test/sales-ai?') and 'queue=' not in dest


def test_intake_answers_reach_the_ai_specialist_in_words():
    """Intake answers (an order number read out in billing intake) reach the
    specialist in words; handed only the reason for the call, it would ask
    for them again."""
    notes = main_agent._intake_notes('billing', {
        'intake_given': {'billing_issue': 'the refund has not shown up'},
        'intake': {'account_ref': ' sixteen '}})
    number, issue = notes.split(' | ')
    assert number.endswith('? sixteen') and 'order' in number
    assert issue.endswith('? the refund has not shown up')
    # Asked answers win over what routing took, a boolean is said, a blank is
    # not an answer, and nothing collected says so rather than rendering empty.
    notes = main_agent._intake_notes('sales', {
        'intake_given': {'interest': 'earbuds'},
        'intake': {'interest': 'the true wireless earbuds', 'existing_customer': False}})
    assert 'the true wireless earbuds' in notes and notes.endswith('? no')
    assert main_agent._intake_notes('support', {'intake': {'product': '  '}}) == 'nothing'
    assert main_agent._intake_notes('repairs', {'intake': 'x'}) == 'nothing'


def _section_text(section):
    parts = [section.get('title') or '', section.get('body') or '', *(section.get('bullets') or [])]
    parts += [_section_text(sub) for sub in section.get('subsections') or []]
    return '\n'.join(parts)


def test_every_inbound_specialist_is_told_what_intake_collected():
    """The specialist's prompt carries what intake collected, and in the same
    section is told not to ask for it again."""
    for cls in (main_agent.SalesAISpecialist, main_agent.SupportAISpecialist,
                main_agent.GenericAISpecialist):
        sections = [_section_text(s) for s in cls().get_prompt()]
        carrying = [text for text in sections if '${global_data.intake_notes}' in text]
        assert carrying, cls.__name__
        assert any('never ask' in text for text in carrying), cls.__name__


def test_route_to_department_schema_names_no_example_slugs():
    """The model takes example slugs in the parameter description ("(e.g.,
    'sales', 'support')") as the menu: with a Shipping queue listed and
    described, "a delivery that has not turned up" goes to support."""
    params = main_agent.CallCenterTriageAgent.route_to_department._tool_params['parameters']
    desc = params['department']['description'].lower()
    for slug in ("'sales'", "'support'", "'billing'"):
        assert slug not in desc
    assert 'departments list' in desc


class _RoutingAgent(main_agent.CallCenterAgent):
    def __init__(self):  # skip AgentBase construction
        self._queue_ai_map = {'sales': '/sales-ai', 'support': '/support-ai', 'billing': '/support-ai'}


def test_tools_see_a_queue_created_after_boot(monkeypatch):
    """route_to_department('shipping') must not be refused because shipping
    is missing from the boot map: the map comes from the call's tenant
    context."""
    ctx = {'queues': [
        {'slug': 'sales', 'ai_agent_route': '/sales-ai'},
        {'slug': 'shipping', 'ai_agent_route': None},
    ]}
    seen = []
    monkeypatch.setattr(backend_link, 'fetch_call_context',
                        lambda call_db_id, ctk=None: seen.append((call_db_id, ctk)) or ctx)
    agent = _RoutingAgent()
    live = agent._live_queue_map({'global_data': {'call_db_id': 9, 'ctk': 'tok'}})
    assert live == {'sales': '/sales-ai', 'shipping': '/specialist'}
    assert seen == [(9, 'tok')]


def test_tools_fall_back_to_the_boot_map_without_a_call_or_context(monkeypatch):
    monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: None)
    agent = _RoutingAgent()
    assert agent._live_queue_map({'global_data': {}}) == agent._queue_ai_map
    assert agent._live_queue_map({'global_data': {'call_db_id': 9}}) == agent._queue_ai_map
    monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: main_agent._CTX_UNAVAILABLE)
    assert agent._live_queue_map({'global_data': {'call_db_id': 9}}) == agent._queue_ai_map


def test_route_to_department_accepts_the_live_queue(monkeypatch):
    ctx = {'queues': [{'slug': 'shipping', 'ai_agent_route': None}, {'slug': 'support', 'ai_agent_route': '/support-ai'}]}
    monkeypatch.setattr(backend_link, 'fetch_call_context', lambda *a, **k: ctx)

    class _Triage(_RoutingAgent):
        def _require_caller_language(self, raw_data):
            return None

    raw = {'global_data': {'call_db_id': 9, 'ctk': 't', 'caller_language': 'en-US'}, 'call_log': []}
    result = main_agent.CallCenterTriageAgent.route_to_department(
        _Triage(), {'department': 'shipping', 'reason': 'parcel not arrived'}, raw)
    assert 'UNKNOWN_DEPARTMENT' not in str(result.response)
    assert 'ROUTED to shipping' in str(result.response)


def test_register_ai_leg_is_gated_on_renders(monkeypatch):
    """The callback runs before SWAIG executions too; only a render (no
    `function` in the body) may register a session."""
    import requests
    monkeypatch.setenv('PUBLIC_URL', 'https://cc.example.test')
    monkeypatch.setattr(backend_link, 'fetch_call_context',
                        lambda *a, **k: {'workspace_id': 3, 'public_url': 'https://cc.example.test'})
    monkeypatch.setattr(knowledge, 'attach_knowledge_search',
                        lambda agent, collection_override=None: None)
    monkeypatch.setattr(mcp_tools, 'attach_mcp_gateways', lambda *a, **k: [])
    monkeypatch.setattr(mcp_tools, 'preload_mcp_context', lambda *a, **k: None)
    master = main_agent.SupportAISpecialist()

    class _Thread:      # the registration runs at once, so nothing to wait for
        def __init__(self, target, daemon=None):
            self._target = target

        def start(self):
            self._target()

    def no_network(*a, **k):
        raise requests.ConnectionError('no network in this test')

    posts = []
    monkeypatch.setattr(main_agent.threading, 'Thread', _Thread)
    monkeypatch.setattr(requests, 'post', lambda url, **k: posts.append(url))
    monkeypatch.setattr(requests, 'get', no_network)

    def registrations(query, body):
        posts.clear()
        main_agent.capture_base_url(query, body, {}, master._create_ephemeral_copy())
        return [url for url in posts if url.endswith('/register-ai-leg')]

    # A tool execution: the call is named in global_data, the body names the tool.
    assert registrations({}, {'function': 'caller_silent', 'call': {'call_id': 'ai-leg'},
                              'global_data': {'call_db_id': '41', 'ctk': 'tok'}}) == []
    # The render of the same call registers its leg.
    assert len(registrations({'call_db_id': '41', 'ctk': 'tok'},
                             {'call': {'call_id': 'ai-leg'}})) == 1


# -- a team with no documents --------------------------------------------------
# A queue made in Settings starts with no knowledge base. With no lookup tool
# the specialist fills the gap from general knowledge (asked about a lost
# parcel, it promises "seven to ten business days"), so it gets a lookup that
# says there are no documents.

def test_a_team_with_no_documents_gets_a_lookup_that_says_so():
    agent = _Agent()
    main_agent.configure_generic_specialist(agent, {'queue': 'legal'}, {}, SHIPPING_CTX)

    result = agent.tools['search_knowledge']({'query': 'how long does a refund take'}, {})
    assert result.response.startswith('NO_DOCUMENTS')
    assert "don't have that detail" in result.response
    assert 'escalate_to_human' in result.response
    assert 'no company documents yet' in agent.sections[0][1]


def test_a_team_with_documents_keeps_its_real_lookup():
    agent = _Agent()
    main_agent.configure_generic_specialist(agent, {'queue': 'shipping'}, {}, SHIPPING_CTX)

    assert 'search_knowledge' not in agent.tools  # attach_knowledge_search adds the real one
    assert 'no company documents' not in agent.sections[0][1]


def test_the_no_documents_lookup_survives_the_config_running_again():
    # Executions re-run the per-call config on the same copy.
    agent = _Agent()
    main_agent.configure_generic_specialist(agent, {'queue': 'legal'}, {}, SHIPPING_CTX)
    main_agent.configure_generic_specialist(agent, {'queue': 'legal'}, {}, SHIPPING_CTX)
    assert 'search_knowledge' in agent.tools

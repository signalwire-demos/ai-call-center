"""External tools over MCP gateways: which gateways a call gets, attaching
them to an agent, calling a tool directly, and preloading a catalog into the
prompt.
"""
import hashlib
import json
import threading
import time

from backend_link import (
    BACKEND_URL,
    _internal_auth,
)


# ---------------------------------------------------------------------------
# MCP gateway skills, attached per request.
#
# Gateways are not registered at boot: _create_ephemeral_copy re-loads boot
# skills into every per-request copy first, and a duplicate instance key
# makes the stale boot gateway win over the tenant's (the KB tool avoids
# the same trap by being callback-only). Gateways attach in the
# dynamic-config callback: from the call-context payload (the call's
# workspace's rows) when a call_db_id is present, else from this template
# cache (default-workspace rows).
# ---------------------------------------------------------------------------
_MCP_TTL_SECONDS = 30.0
_mcp_cache = {'map': {}, 'fetched_at': 0.0}  # agent_id -> [gateway entries]
_mcp_refresh_lock = threading.Lock()
_mcp_refreshing = False
_mcp_last_logged = {}
# Negative cache of gateway_urls whose skill setup() failed (unreachable
# endpoint), so a dead gateway is re-probed at most once per window rather
# than on every SWML render / SWAIG execution.
_mcp_setup_failures = {}  # gateway_url -> failed_at (epoch seconds)
_mcp_fail_lock = threading.Lock()
_MCP_FAIL_TTL_SECONDS = 60.0


def _fetch_mcp_gateways(agent_id):
    """GET the template (default-workspace) gateway list for one slug."""
    import requests as http_requests
    try:
        resp = http_requests.get(
            f"{BACKEND_URL}/api/internal/mcp-gateways",
            params={'agent_id': agent_id},
            auth=_internal_auth(),
            timeout=5,
        )
        resp.raise_for_status()
        return resp.json().get('gateways') or []
    except Exception as e:
        print(f"Warning: Could not fetch MCP gateways for {agent_id}: {e}", flush=True)
        return None


_MCP_AGENT_SLUGS = (
    'receptionist', 'sales-ai', 'support-ai', 'outbound-sales', 'outbound-support',
)


def prime_mcp_gateways():
    """Synchronously load the template gateway map at boot (mirrors
    prime_kb_assignments) so the first calls don't block on HTTP."""
    import time
    fresh = {}
    for slug in _MCP_AGENT_SLUGS:
        entries = _fetch_mcp_gateways(slug)
        if entries is not None:
            fresh[slug] = entries
    _mcp_cache['map'] = fresh
    _mcp_cache['fetched_at'] = time.time()
    print(
        "MCP template gateways primed: "
        + ", ".join(f"{k}={len(v)}" for k, v in fresh.items()),
        flush=True,
    )


def _refresh_mcp_cache_async():
    """Single-flight background refresh of the template gateway map."""
    global _mcp_refreshing
    with _mcp_refresh_lock:
        if _mcp_refreshing:
            return
        _mcp_refreshing = True

    def worker():
        global _mcp_refreshing
        import time
        try:
            fresh = {}
            ok = True
            for slug in _MCP_AGENT_SLUGS:
                entries = _fetch_mcp_gateways(slug)
                if entries is None:
                    ok = False
                    break
                fresh[slug] = entries
            if ok:
                _mcp_cache['map'] = fresh
            _mcp_cache['fetched_at'] = time.time()
        finally:
            with _mcp_refresh_lock:
                _mcp_refreshing = False

    threading.Thread(target=worker, daemon=True).start()


def get_template_mcp_gateways(agent_id):
    """Template gateway entries for a slug (stale-while-revalidate)."""
    import time
    if time.time() - _mcp_cache['fetched_at'] > _MCP_TTL_SECONDS:
        _refresh_mcp_cache_async()
    return _mcp_cache['map'].get(agent_id, [])


def _resolve_mcp_entries(agent_id, call_ctx):
    """Which gateway rows apply to this agent on this call, and where from."""
    if call_ctx is not None and call_ctx.get('mcp_gateways') is not None:
        return [
            g for g in call_ctx['mcp_gateways']
            if agent_id in (g.get('bound_agent_ids') or [])
        ], f"workspace {call_ctx.get('workspace_id')}"
    return get_template_mcp_gateways(agent_id), 'template'


from signalwire.skills.mcp_gateway.skill import MCPGatewaySkill  # noqa: E402
from signalwire.skills.registry import skill_registry  # noqa: E402


class _PrivateMCPGatewaySkill(MCPGatewaySkill):
    """The SDK's mcp_gateway skill without the gateway's address in the
    render. The stock skill puts it in a prompt bullet ("Connected to gateway
    at http://demo-mcp-gateway:8100") and in global_data, and both are in
    every render, which anyone can fetch. The model never needs it: the skill's
    tools reach the gateway from this process."""

    SKILL_NAME = 'callcenter_mcp_gateway'

    def get_global_data(self):
        data = dict(super().get_global_data())
        data.pop('mcp_gateway_url', None)
        return data

    def get_prompt_sections(self):
        sections = super().get_prompt_sections()
        for section in sections:
            section['bullets'] = [b for b in section.get('bullets') or []
                                  if self.gateway_url not in b]
        return sections


skill_registry.register_skill(_PrivateMCPGatewaySkill)


def attach_mcp_gateways(agent, call_ctx=None):
    """Register the agent's MCP gateway skills on the ephemeral copy.

    Customer-supplied external tool integrations: each gateway entry
    carries a URL, credentials, and which agent slugs should load it. One
    ``mcp_gateway`` skill instance per gateway; the skill handles tool
    discovery, session lifecycle, and bridging MCP calls to SWAIG
    functions. Failures are non-fatal per gateway.

    ``call_ctx`` is the call-context payload: its ``mcp_gateways`` list
    is the call's workspace's rows (a tenant can unbind the shared
    DemoShop or add their own gateway). Without it the template
    cache serves the default workspace's rows.
    """
    agent_id = getattr(agent, '_mcp_agent_id', None)
    if not agent_id:
        return []

    entries, source = _resolve_mcp_entries(agent_id, call_ctx)

    import time
    # Only the gateways that actually came up. Callers (preload_mcp_context)
    # must not re-probe a gateway whose health check just failed or that the
    # negative cache is skipping, which would turn one timeout per window
    # into two per render.
    attached = []
    for entry in entries:
        name = entry.get('name', '<unnamed>')
        config = entry.get('config') or {}
        gateway_url = config.get('gateway_url')
        # Negative cache: the skill's setup() does a synchronous health GET
        # against the gateway, and this runs on every render and execution,
        # so an unreachable gateway would stall each one for the 5s
        # request_timeout. Skip a gateway whose setup failed within the
        # last window: a dead gateway costs one timeout per window and
        # otherwise just means no MCP tools.
        with _mcp_fail_lock:
            failed_at = _mcp_setup_failures.get(gateway_url)
        if failed_at and time.time() - failed_at < _MCP_FAIL_TTL_SECONDS:
            continue
        try:
            # The SDK only understands object-shaped services; a bare string
            # in services_filter makes register_tools raise and takes the
            # whole gateway down with it. Normalize on a copy so the stored
            # config (and the cache key derived from it) stays as configured.
            skill_config = dict(config)
            normalized_services = _normalized_services(config)
            if normalized_services:
                skill_config['services'] = normalized_services
            agent.add_skill(_PrivateMCPGatewaySkill.SKILL_NAME, skill_config)
            attached.append(entry)
            with _mcp_fail_lock:
                _mcp_setup_failures.pop(gateway_url, None)
            log_key = (agent_id, name, source)
            if _mcp_last_logged.get(log_key) != gateway_url:
                _mcp_last_logged[log_key] = gateway_url
                print(
                    f"Attached MCP gateway '{name}' to {agent_id} [{source}] "
                    f"(url={gateway_url!r})",
                    flush=True,
                )
        except Exception as e:
            # One bad gateway should not poison the agent. Negative-cache it
            # so the next calls don't repeat the (timeout-bounded) probe.
            with _mcp_fail_lock:
                _mcp_setup_failures[gateway_url] = time.time()
            print(
                f"Warning: failed to add MCP gateway '{name}' to {agent_id} "
                f"(negative-cached {_MCP_FAIL_TTL_SECONDS}s): {e}",
                flush=True,
            )
    return attached


# ---------------------------------------------------------------------------
# Preloaded reference data: ground truth in the prompt, because having a
# tool available is not the same as the model choosing to call it.
#
# Asked "what products do you offer and what do they cost", the sales
# specialist will list plausible-sounding products and prices without calling
# any catalog tool, and then keep an invented price even after find_product
# returns a different one: once a number is in the conversation the model
# defends it.
#
# Typed tool returns only help if the model calls the tool before committing
# to an answer. The catalog is small, it is the most common sales question,
# and it is authoritative, so it belongs in the context, where there is no
# gap to invent into.
#
# Opt-in per agent (``_preload_mcp_tool``) rather than assumed, because
# DemoShop is the bundled demo: a cloner points these agents at their own MCP
# server and names their own catalog tool, or sets nothing and loses nothing.
# ---------------------------------------------------------------------------

_PRELOAD_TTL_SECONDS = 60
_preload_cache: dict = {}
_preload_inflight: dict = {}
_preload_lock = threading.Lock()


def _preload_cache_key(entry, config, tool_name):
    """Cache identity for one preload result.

    This process serves every workspace, so the key has to name the tenant
    configuration, not just the URL. Two workspaces can point at the same
    hosted gateway with different credentials and get different catalogs;
    keying on (url, tool) alone would serve whichever rendered first to both,
    putting one tenant's product list inside another tenant's prompt.

    Credentials are hashed rather than stored: this dict is process-global and
    long-lived, and a cache key is not a place to keep a password.
    """
    secret = f"{config.get('auth_user') or ''}:" \
             f"{config.get('auth_password') or ''}:" \
             f"{config.get('auth_token') or ''}"
    return (
        entry.get('id'),
        entry.get('name'),
        config.get('gateway_url'),
        json.dumps(_normalized_services(config), sort_keys=True),
        hashlib.sha256(secret.encode()).hexdigest()[:16],
        tool_name,
    )


def _gateway_auth(config):
    """(auth tuple, headers) for a gateway config."""
    headers = {'Content-Type': 'application/json'}
    if config.get('auth_token'):
        headers['Authorization'] = f"Bearer {config['auth_token']}"
        return None, headers
    if config.get('auth_user') is not None:
        return (config.get('auth_user') or '',
                config.get('auth_password') or ''), headers
    return None, headers


def _normalized_services(config):
    """``services`` as a list of ``{"name", "tools"}`` dicts.

    McpGatewayConfig.services_filter stores bare strings or objects, but the
    SDK skill only handles the object form: register_tools calls
    ``service_config.get("name")`` on each entry, so a bare string raises
    AttributeError, the whole gateway is caught as "failed to attach", and the
    agent silently loses both its MCP tools and this preload. Normalizing
    once, here, keeps a documented config shape from disabling the feature
    it configures.
    """
    normalized = []
    for service in config.get('services') or []:
        if isinstance(service, str) and service:
            normalized.append({'name': service, 'tools': '*'})
        elif isinstance(service, dict) and service.get('name'):
            entry = dict(service)
            entry.setdefault('tools', '*')
            normalized.append(entry)
    return normalized


def _service_exposes_tool(service, tool_name):
    """Whether the admin's filter lets this service offer ``tool_name``.

    The gateway exposing a tool is not permission to call it: ``{"name":
    "catalog", "tools": ["lookup_order"]}`` is an operator deciding this agent
    may not use anything else. Preloading list_products anyway would walk
    straight past that decision.
    """
    tools = service.get('tools', '*')
    if tools == '*' or tools is None:
        return True
    if isinstance(tools, str):
        return tools == tool_name
    return tool_name in tools


def _configured_service_names(config):
    return [s['name'] for s in _normalized_services(config)]


def _resolve_service_for_tool(config, tool_name):
    """Which service on this gateway exposes ``tool_name``.

    One configured service is taken at its word. Otherwise ask the gateway,
    because assuming 'demoshop' silently disables preloading for every cloner
    who runs their own MCP server under any other name.
    """
    import requests

    services = _normalized_services(config)
    if services:
        # Only services the operator's filter actually permits this tool on.
        permitted = [s for s in services if _service_exposes_tool(s, tool_name)]
        if not permitted:
            return None
        if len(permitted) == 1:
            return permitted[0]['name']
        names = [s['name'] for s in permitted]
    else:
        names = []

    gateway_url = (config.get('gateway_url') or '').rstrip('/')
    auth, headers = _gateway_auth(config)
    timeout = config.get('request_timeout', 5)
    if not names:
        # Nothing configured: ask the gateway which services exist. Discovery
        # answers "which service owns this tool", never "may I use it"; the
        # filter check above answered that.
        resp = requests.get(f"{gateway_url}/services", auth=auth,
                            headers=headers, timeout=timeout)
        resp.raise_for_status()
        listing = resp.json()
        names = list(listing.keys()) if isinstance(listing, dict) else [
            s.get('name') for s in listing if isinstance(s, dict)
        ]

    for name in names:
        if not name:
            continue
        resp = requests.get(f"{gateway_url}/services/{name}/tools", auth=auth,
                            headers=headers, timeout=timeout)
        if not resp.ok:
            continue
        payload = resp.json()
        tools = payload.get('tools', payload) if isinstance(payload, dict) else payload
        exposed = {
            t.get('name') for t in tools if isinstance(t, dict)
        } if isinstance(tools, list) else set()
        if tool_name in exposed:
            return name
    return None


def _call_mcp_tool(config, tool_name, arguments=None, service=None):
    """Invoke one tool on an MCP gateway over its HTTP API.

    Reads the same config the SDK skill gets (McpGatewayConfig.to_skill_config):
    gateway_url, auth_user/auth_password or auth_token, services, and the
    deliberately short request_timeout that keeps a dead gateway from stalling
    a SWML render.
    """
    import requests

    gateway_url = (config.get('gateway_url') or '').rstrip('/')
    if not gateway_url:
        return None
    if service is None:
        service = _resolve_service_for_tool(config, tool_name)
    if not service:
        return None

    auth, headers = _gateway_auth(config)
    resp = requests.post(
        f"{gateway_url}/services/{service}/call",
        json={
            'tool': tool_name,
            'arguments': arguments or {},
            # Read-only and shared; the gateway keys sessions by this.
            'session_id': 'agent-context-preload',
        },
        auth=auth,
        headers=headers,
        timeout=config.get('request_timeout', 5),
    )
    resp.raise_for_status()
    payload = resp.json()
    result = payload.get('result', payload)
    if isinstance(result, str):
        result = json.loads(result)
    return result


def _format_catalog_section(catalog) -> str:
    """The catalog as the model should read it: closed, priced, quotable."""
    products = catalog.get('products') or []
    if not products:
        return ''
    most_popular = (catalog.get('most_popular') or {}).get('name')
    lines = []
    for product in products:
        line = f"- {product.get('name')}: {product.get('price')}"
        availability = product.get('availability')
        if availability:
            line += f" ({availability})"
        if most_popular and product.get('name') == most_popular:
            line += "  ← most popular / best seller"
        lines.append(line)
    return (
        "This is the COMPLETE live catalog: every product this company "
        "sells, with its current price:\n\n"
        + "\n".join(lines)
        + "\n\nQuote these prices exactly as written. Never name, describe, "
        "or price a product that is not on this list, not when listing "
        "options, not when suggesting alternatives, not when offering the "
        "caller a choice. If someone asks about anything else, tell them we "
        "don't carry it and name the nearest thing we do sell. Use "
        "find_product for stock or details on a specific item."
    )


def preload_mcp_context(agent, entries):
    """Inject an agent's declared reference tool output into its prompt.

    Best-effort throughout: this is an optional head start, never a
    prerequisite. A gateway that is slow, down, or answering in a shape we
    don't understand costs the call the section and nothing else; the model
    still has every tool it always had.
    """
    tool_name = getattr(agent, '_preload_mcp_tool', None)
    if not tool_name or not entries:
        return False

    for entry in entries:
        config = entry.get('config') or {}
        cache_key = _preload_cache_key(entry, config, tool_name)
        section = _preloaded_section(cache_key, config, tool_name)
        if section:
            agent.prompt_add_section(
                getattr(agent, '_preload_section_title', 'Product Catalog'),
                section,
            )
            return True
    return False


def _preloaded_section(cache_key, config, tool_name):
    """The cached section for this key, fetching it once across threads.

    Single-flight: a lock around lookup and storage alone would leave the
    gateway request between them unguarded, and every concurrent miss would
    make its own call.
    """
    now = time.time()
    with _preload_lock:
        cached = _preload_cache.get(cache_key)
        if cached and now - cached[0] < _PRELOAD_TTL_SECONDS:
            return cached[1]
        leader = _preload_inflight.get(cache_key)
        owner = leader is None
        if owner:
            leader = threading.Event()
            _preload_inflight[cache_key] = leader

    if not owner:
        # Bounded, because a wedged leader must not hold up a SWML render.
        leader.wait(timeout=config.get('request_timeout', 5) + 1)
        with _preload_lock:
            cached = _preload_cache.get(cache_key)
        # On timeout: take whatever is there, stale or not, and otherwise go
        # without. Starting our own fetch here would make every follower a
        # second owner and bring back the pile-up single-flight exists to
        # prevent. Discovery can also legitimately outlast one request_timeout,
        # since it may issue several sequential requests before the call.
        return cached[1] if cached else ''

    # Owner. The finally is what matters: whatever goes wrong, including a
    # custom preload tool answering in a shape the formatter can't read, the
    # event must be set and the key removed from _preload_inflight, or every
    # later render waits the full timeout and repeats the failure.
    section = ''
    try:
        section = _format_catalog_section(_call_mcp_tool(config, tool_name) or {})
    except Exception as e:
        print(
            f"Catalog preload skipped for {_PRELOAD_TTL_SECONDS}s "
            f"({tool_name} via {config.get('gateway_url')!r}): {e}",
            flush=True,
        )
        section = ''
    finally:
        with _preload_lock:
            # Cache the failure as well as the success, so a dead gateway
            # costs one attempt per window rather than one per render.
            _preload_cache[cache_key] = (now, section)
            _preload_inflight.pop(cache_key, None)
        leader.set()
    return section

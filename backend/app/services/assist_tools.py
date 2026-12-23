"""Agent Assist tools: what the sidecar can look up or prepare during a call.

Assist can call the tools on the MCP gateways an admin has bound to it
(Settings > External Tools, "Agent Assist"). Each tool is offered to the
sidecar as a SWAIG function that points at one webhook, and this module is
what that webhook runs.

A tool that only reads (an order, a shipment, stock) is called at once and
its result becomes a panel in the agent's widget. A tool that changes
something (opening a return) is never called by the model: the request is
kept as a panel that waits for the agent's click, and the tool runs when
they confirm. Which is which is decided here, by name, and anything not
plainly a read waits for the agent.

Panels live in Redis for the length of the call, so a reload shows them
again. Turning Assist off clears them: the sidecar that prepared them is
gone.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

# The id an admin binds a gateway to, alongside the AI agents' slugs.
ASSIST_BINDING = 'assist'

# Names the sidecar already has: its own bookkeeping and the knowledge base.
_RESERVED = ('lookup_kb',)

_GATEWAY_TIMEOUT_S = 5
_TOOL_CACHE_TTL_S = 300
_PANEL_TTL_S = 6 * 3600
_CONFIRM_LOCK_TTL_S = 30
# What the model reads back from a lookup. The agent sees the whole result;
# the model only needs enough to make its next suggestion.
_MODEL_RESULT_CHARS = 1500
_MAX_TOOLS = 24

# A tool whose name starts with one of these only reads. Everything else is
# treated as changing something and waits for the agent's confirm: a wrong
# guess that way costs a click, the other way it costs an unasked-for action.
_READ_VERBS = (
    'get', 'list', 'find', 'check', 'track', 'search', 'lookup', 'look',
    'show', 'fetch', 'read', 'describe', 'count', 'view',
)


def needs_confirm(tool_name: str) -> bool:
    """Whether the agent has to confirm before this tool runs."""
    return (tool_name or '').lower().split('_')[0] not in _READ_VERBS


def _words(name: str) -> List[str]:
    return [w for w in (name or '').replace('-', '_').split('_') if w]


def panel_title(tool_name: str, args: Dict[str, Any]) -> str:
    """A short name for the panel's tab: "Order 17", "Shipment", "Start return".

    A lookup drops its verb ("get_order" is about an order). When the tool
    took one value that names the same thing (order_id for "order"), the
    value joins the title, so two orders get two tabs that read apart.
    """
    words = _words(tool_name)
    if not words:
        return 'Result'
    if not needs_confirm(tool_name) and len(words) > 1:
        words = words[1:]
        if words and words[0] == 'up' and len(words) > 1:   # look_up_order
            words = words[1:]
    # "find_customer_by_phone" is about a customer.
    if 'by' in words[1:]:
        words = words[:words.index('by', 1)]
    label = ' '.join(words).capitalize()
    if len(args) == 1:
        (key, value), = args.items()
        root = _words(key)[0] if _words(key) else ''
        text = str(value)
        if root and len(text) <= 24 and any(w.rstrip('s') == root.rstrip('s') for w in words):
            return f'{label} {text}'
    return label


def panel_id(tool_name: str, args: Dict[str, Any]) -> str:
    """The same tool with the same arguments is the same panel: asked for
    again, it comes back to the front instead of opening a second tab."""
    raw = json.dumps([tool_name, args], sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def clean_arguments(schema: Optional[Dict[str, Any]], args: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Keep only what the tool's schema names, in the type it names.

    The sidecar does not check a call against the schema, so the model can
    send a number as text, an argument the tool never had, or leave out a
    required one. Returns ``(arguments, missing required names)``.
    """
    if not isinstance(args, dict):
        args = {}
    properties = (schema or {}).get('properties')
    if not isinstance(properties, dict):
        return {k: v for k, v in args.items() if isinstance(k, str)}, []
    cleaned: Dict[str, Any] = {}
    for name, spec in properties.items():
        if name not in args or args[name] is None or args[name] == '':
            continue
        value = args[name]
        kind = spec.get('type') if isinstance(spec, dict) else None
        try:
            if kind == 'integer':
                if isinstance(value, bool):
                    continue
                value = int(str(value).strip())
            elif kind == 'number':
                if isinstance(value, bool):
                    continue
                value = float(str(value).strip())
            elif kind == 'boolean':
                if not isinstance(value, bool):
                    value = str(value).strip().lower() in ('true', '1', 'yes')
            elif kind == 'string':
                value = str(value).strip()
                if not value:
                    continue
        except (TypeError, ValueError):
            continue
        cleaned[name] = value
    required = (schema or {}).get('required')
    missing = [r for r in required if r not in cleaned] if isinstance(required, list) else []
    return cleaned, missing


# ---------------------------------------------------------------------------
# The gateways bound to Assist, and the tools on them
# ---------------------------------------------------------------------------

def _workspace(workspace_id) -> int:
    from app.tenancy import DEFAULT_WORKSPACE_ID
    return workspace_id or DEFAULT_WORKSPACE_ID


def _redis():
    try:
        from app.services.redis_service import get_redis_client
        return get_redis_client()
    except Exception:
        return None


def _gateway_rows(workspace_id) -> list:
    from app.models.mcp_gateway_config import McpGatewayConfig
    rows = McpGatewayConfig.query.filter_by(
        enabled=True, workspace_id=_workspace(workspace_id),
    ).order_by(McpGatewayConfig.id).all()
    return [row for row in rows if ASSIST_BINDING in (row.bound_agent_ids or [])]


def _gateway_request(row, method: str, path: str, **kwargs):
    """One request to a gateway, refused when its URL is not safe to fetch
    (the same check the Test button makes: the URL is admin-supplied)."""
    from app.api.mcp_gateways import _url_host_is_safe
    url = f"{row.gateway_url.rstrip('/')}{path}"
    ok, reason = _url_host_is_safe(url)
    if not ok:
        raise RuntimeError(f'gateway url refused: {reason}')
    config = row.to_skill_config()
    headers = {'Content-Type': 'application/json'}
    auth = None
    if config.get('auth_token'):
        headers['Authorization'] = f"Bearer {config['auth_token']}"
    elif 'auth_user' in config:
        auth = (config.get('auth_user') or '', config.get('auth_password') or '')
    return requests.request(
        method, url, headers=headers, auth=auth, timeout=_GATEWAY_TIMEOUT_S,
        allow_redirects=False, **kwargs,
    )


def _service_allows(row, service: str, tool: str) -> bool:
    """The admin's filter on the gateway: which services, and which of their
    tools, anything bound to it may use. No filter means all of them."""
    services = row.services_filter or []
    if not services:
        return True
    for entry in services:
        if isinstance(entry, str):
            if entry == service:
                return True
        elif isinstance(entry, dict) and entry.get('name') == service:
            tools = entry.get('tools', '*')
            if tools in ('*', None):
                return True
            return tool == tools if isinstance(tools, str) else tool in tools
    return False


def _fetch_tools(workspace_id) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    seen = set(_RESERVED)
    for row in _gateway_rows(workspace_id):
        try:
            listing = _gateway_request(row, 'GET', '/services').json()
            if not isinstance(listing, dict):
                continue
            for service, meta in listing.items():
                if isinstance(meta, dict) and meta.get('enabled') is False:
                    continue
                body = _gateway_request(row, 'GET', f'/services/{service}/tools').json()
                for tool in (body.get('tools') or []) if isinstance(body, dict) else []:
                    name = tool.get('name') if isinstance(tool, dict) else None
                    if (not name or name in seen or name.startswith('sidecar_')
                            or not _service_allows(row, service, name)):
                        continue
                    seen.add(name)
                    schema = tool.get('inputSchema')
                    found.append({
                        'name': name,
                        'description': ' '.join((tool.get('description') or '').split())[:600],
                        'schema': schema if isinstance(schema, dict) else {'type': 'object', 'properties': {}},
                        'gateway_id': row.id,
                        'service': service,
                        'confirm': needs_confirm(name),
                    })
        except Exception as exc:
            # A gateway that is down takes its tools with it and nothing else.
            logger.warning('[Assist tools] gateway %s unavailable: %s', row.id, exc)
    return found[:_MAX_TOOLS]


# ---------------------------------------------------------------------------
# Call controls
# ---------------------------------------------------------------------------
# Things the agent's own desktop can do to the call, offered to Assist as
# tools: a hold when the agent says "I'm going to put you on hold", a
# translation when the caller turns out to speak another language. They are
# not run here. The agent's browser runs them, through the same control the
# agent would have clicked, so the button, the permission check and the
# audio on their side all behave as if they had. What happens here is the
# offer (a card in the widget) and the record of what became of it.
#
# Each is Off, Needs confirm (a one-click card) or Runs at once per sidecar,
# like any other tool; with no sidecar saying otherwise it waits for the
# agent.

CALL_SERVICE = 'call'
TRANSLATE_LANGUAGES = {
    'en-US': 'English', 'es-ES': 'Spanish', 'fr-FR': 'French', 'de-DE': 'German',
    'it-IT': 'Italian', 'pt-BR': 'Portuguese', 'ja-JP': 'Japanese',
    'zh-CN': 'Chinese', 'ko-KR': 'Korean', 'ar-SA': 'Arabic',
}
_CALL_CONTROLS = (
    {'name': 'hold_call', 'control': 'hold', 'title': 'Hold',
     'description': ('Put the caller on hold: they hear music until the agent resumes. '
                     'For when the agent has just told the caller they are putting them on hold.'),
     'schema': {'type': 'object', 'properties': {}}},
    {'name': 'start_recording', 'control': 'record', 'title': 'Record',
     'description': ('Start recording this call. For when the agent has just said they will '
                     'record it, or the customer asks for the call to be recorded.'),
     'schema': {'type': 'object', 'properties': {}}},
    {'name': 'start_translation', 'control': 'translate', 'title': 'Translate',
     'description': ('Offer live translation between the caller and the agent. For when the '
                     'caller is speaking a language the agent is not, or cannot follow the agent.'),
     'schema': {'type': 'object', 'required': ['caller_language'], 'properties': {
         'caller_language': {'type': 'string', 'enum': list(TRANSLATE_LANGUAGES),
                             'description': 'The language the caller is speaking.'}}}},
    # Not a control of the call, but the same kind of thing: the agent's
    # desktop creates it, through the Callbacks API it already uses, so the
    # hosted caps and the wording check there apply.
    {'name': 'create_callback', 'control': 'callback', 'title': 'Callback',
     'description': ('Put the caller on the callback list, so the team rings them back. For when '
                     'a call back has been promised or asked for: the agent says they will call '
                     'the caller back, or the caller asks to be called back.'),
     'schema': {'type': 'object', 'required': ['reason'], 'properties': {
         'reason': {'type': 'string',
                    'description': 'What the call back is for, in one short sentence the next agent can act on.'}}}},
)


def call_controls() -> List[Dict[str, Any]]:
    return [dict(c, gateway_id=0, service=CALL_SERVICE, builtin=True) for c in _CALL_CONTROLS]


# One open offer per control on a call, whatever its values: a second
# callback with the reason reworded is the same offer, not a new card.
def _control_panel_id(tool_name: str) -> str:
    return panel_id(tool_name, {})


def list_tools(workspace_id, *, fresh: bool = False) -> List[Dict[str, Any]]:
    """Everything Assist may use in this workspace: the tools from its
    gateways, then the call controls."""
    own = {c['name'] for c in _CALL_CONTROLS}
    # A gateway tool with one of these names is left out, as lookup_kb is:
    # the model would be given two tools under one name, and a request
    # meant for the gateway's would act on the live call.
    return [t for t in _gateway_tools(workspace_id, fresh=fresh) if t['name'] not in own] + call_controls()


def _gateway_tools(workspace_id, *, fresh: bool = False) -> List[Dict[str, Any]]:
    """The tools from the gateways bound to Assist. Cached briefly: it is read
    when the sidecar attaches and again on each tool call."""
    key = f'assist:tools:{_workspace(workspace_id)}'
    r = _redis()
    if r is not None and not fresh:
        try:
            raw = r.get(key)
            if raw:
                return json.loads(raw)
        except Exception:
            pass
    tools = _fetch_tools(workspace_id)
    if r is not None:
        try:
            r.set(key, json.dumps(tools), ex=_TOOL_CACHE_TTL_S)
        except Exception:
            pass
    return tools


def default_mode(tool_name: str) -> str:
    """How a tool behaves when no sidecar says otherwise."""
    if any(c['name'] == tool_name for c in _CALL_CONTROLS):
        return 'confirm'
    return 'confirm' if needs_confirm(tool_name) else 'auto'


def tools_for(workspace_id, sidecar: Optional[Dict[str, Any]] = None, *,
              fresh: bool = False) -> List[Dict[str, Any]]:
    """The tools one call's Assist may use: those bound to Assist, minus
    the ones its sidecar turned off, each running at once or waiting for the
    agent as the sidecar says (assist_sidecars.py). A tool the sidecar does
    not name follows the default."""
    choices = (sidecar or {}).get('tools') or {}
    tools = []
    for tool in list_tools(workspace_id, fresh=fresh):
        mode = choices.get(tool['name']) or default_mode(tool['name'])
        if mode == 'off':
            continue
        tools.append(dict(tool, confirm=(mode == 'confirm')))
    return tools


def swaig_functions(tools: List[Dict[str, Any]], base_url: str, *,
                    agent_language: Optional[str] = None) -> List[Dict[str, Any]]:
    """``tools`` (from :func:`tools_for`) as SWAIG functions for the
    sidecar's attach. ``agent_language``: the language this agent works
    in, which is then not one of the choices for the caller's (a model
    told the call is in en-US otherwise answers en-US)."""
    from app.utils.url_utils import signed_webhook_url
    url = signed_webhook_url(f'{base_url}/api/webhooks/coach/tool')
    functions = []
    for tool in tools:
        schema = json.loads(json.dumps(tool['schema']))
        if tool.get('control') == 'translate' and agent_language:
            choice = schema['properties']['caller_language']
            choice['enum'] = [code for code in choice['enum'] if code != agent_language]
        schema.setdefault('type', 'object')
        schema.setdefault('properties', {})
        schema.pop('title', None)
        functions.append({
            'function': tool['name'],
            'description': tool['description'] or tool['name'].replace('_', ' '),
            'parameters': schema,
            'web_hook_url': url,
        })
    return functions


def prompt_section(tools: List[Dict[str, Any]], call) -> str:
    """What the sidecar is told about these tools. Empty with no tools."""
    if not tools:
        return ''
    controls = [t['name'] for t in tools if t.get('builtin')]
    tools = [t for t in tools if not t.get('builtin')]
    control_lines = [
        f"CALL CONTROLS: you can act on the call itself with {', '.join(controls)}. "
        "Each one is put in front of the agent as a single click, or done for "
        "them, as their workspace has set. Use one when its description fits "
        "what was just said. What to say afterwards is in the tool's answer.",
    ] if controls else []
    if not tools:
        return '\n'.join(control_lines)
    names = [t['name'] for t in tools]
    acting = [t['name'] for t in tools if t['confirm']]
    lines = control_lines + [''] * bool(control_lines) + [
        "BUSINESS TOOLS: besides lookup_kb you can call these tools on the "
        f"company's own systems: {', '.join(names)}.",
        "- Call one when the conversation makes it relevant (an order, a "
        "delivery, stock, a return) and you have the value it needs. Never "
        "guess an id or a number: use what the customer said or what an "
        "earlier tool returned.",
        "- Look first, then speak once. When a turn needs lookups, make all "
        "of them before you say anything (one can lead to the next: the "
        "customer, then their orders, then the shipment), and then give ONE "
        "suggestion that uses what you found. Never give a suggestion and "
        "then look something else up for the same moment in the call.",
        "- The result opens on the agent's screen by itself. Do not repeat "
        "its details back: say what to do with it, or call sidecar_skip.",
        "- Do not call the same tool with the same values twice.",
    ]
    if acting:
        lines.append(
            f"- These change something: {', '.join(acting)}. Calling one only "
            "PREPARES it for the agent, who confirms with a click. Never say "
            "it was done. Tell the agent it is ready to confirm, in one line."
        )
        lines.append(
            "- A message that starts with [AGENT ACTION] is from the system, "
            "not the customer: the agent confirmed or set aside something you "
            "prepared. Never prepare that same thing again. If the result has "
            "something the agent should tell the customer (a reference "
            "number, what happens next), say so in one short line; otherwise "
            "call sidecar_skip."
        )
    number = getattr(call, 'customer_number', None) or getattr(call, 'from_number', None)
    if number:
        lines.append(f"- The customer's phone number is {number}.")
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# The Assist session a call is in
# ---------------------------------------------------------------------------
# Everything below belongs to one attach of the sidecar (its "generation",
# coach.py). The tools are pinned when it attaches: which gateway and service
# each name means, and whether it waits for the agent. A change in settings
# during the call can take a tool away or make it wait, at once; it cannot
# hand a running call a different tool under the same name or let one that
# waited start running by itself. Panels carry the generation they were made
# in, and nothing from an earlier one is shown, run or confirmed.

def _pinned_key(call_sid: str, generation: str) -> str:
    return f'assist:pinned:{call_sid}:{generation}'


def pin_tools(call_sid: str, generation: str, tools: List[Dict[str, Any]]) -> None:
    """Record the tools one attach was given (coach.build_sidecar_start_params)."""
    r = _redis()
    if r is None or not call_sid or not generation:
        return
    try:
        r.set(_pinned_key(call_sid, generation), json.dumps(tools), ex=_PANEL_TTL_S)
    except Exception as exc:
        logger.warning('[Assist tools] could not pin the tools for %s: %s', call_sid, exc)


def _session(call) -> Tuple[Optional[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """``(attach record, its pinned tools by name)`` for the sidecar on the
    call now, or ``(None, {})`` when none is attached."""
    from app.services.coach import get_attached_state
    call_sid = call.signalwire_call_sid
    state = get_attached_state(call_sid) if call_sid else None
    if not state or not state.get('generation'):
        return None, {}
    r = _redis()
    pinned: Dict[str, Dict[str, Any]] = {}
    if r is not None:
        try:
            raw = r.get(_pinned_key(call_sid, state['generation']))
            pinned = {t['name']: t for t in json.loads(raw)} if raw else {}
        except Exception:
            pinned = {}
    return state, pinned


def _allowed_now(call, pinned_tool: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The pinned tool as the call may use it right now, or None when the
    settings have since taken it away. Its gateway and service stay the
    pinned ones. It waits for the agent if it was pinned to, or if the
    settings now say so: a change can tighten a running call, never loosen it.
    Its schema is the tool's as it is now, so what is sent is checked
    against what the tool takes today.
    """
    from app.services import assist_sidecars
    sidecar = assist_sidecars.resolve_for_call(call)
    for fresh in (False, True):
        for tool in tools_for(call.workspace_id, sidecar, fresh=fresh):
            if (tool['name'] == pinned_tool['name'] and tool['gateway_id'] == pinned_tool['gateway_id']
                    and tool['service'] == pinned_tool['service']):
                return dict(pinned_tool, schema=tool['schema'],
                            confirm=bool(pinned_tool.get('confirm')) or tool['confirm'])
    return None


def session_started(call_sid: str, generation: str, *, previous: Optional[Dict[str, Any]], agent_id) -> None:
    """A sidecar has just attached. When it replaces the same agent's own
    (a change of mode), what that one had open carries over to it. Anything
    else on the call (an earlier agent's, a session that ended) is dropped.
    """
    r = _redis()
    if r is None or not call_sid:
        return
    try:
        key = _panels_key(call_sid)
        carried = (
            previous and previous.get('generation')
            and str(previous.get('agent_id')) == str(agent_id)
        )
        for pid, raw in (r.hgetall(key) or {}).items():
            try:
                panel = json.loads(raw)
            except (TypeError, ValueError):
                panel = {}
            if carried and panel.get('generation') == previous['generation']:
                panel['generation'] = generation
                r.hset(key, pid, json.dumps(panel, default=str))
            else:
                r.hdel(key, pid)
    except Exception as exc:
        logger.warning('[Assist tools] could not carry panels over on %s: %s', call_sid, exc)


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------

def _panels_key(call_sid: str) -> str:
    return f'assist:panels:{call_sid}'


def _stored_panels(call_sid: str) -> List[Dict[str, Any]]:
    r = _redis()
    if r is None or not call_sid:
        return []
    try:
        raw = r.hgetall(_panels_key(call_sid)) or {}
    except Exception:
        return []
    panels = []
    for value in raw.values():
        try:
            panels.append(json.loads(value))
        except (TypeError, ValueError):
            continue
    return sorted(panels, key=lambda p: p.get('created_at') or 0)


def list_panels(call) -> List[Dict[str, Any]]:
    """What the sidecar on the call now has open. Nothing when none is
    attached: an earlier session's panels are not this one's."""
    state, _pinned = _session(call)
    if not state:
        return []
    return [_settle_stale(call.signalwire_call_sid, p) for p in _stored_panels(call.signalwire_call_sid)
            if p.get('generation') == state['generation']]


def get_panel(call_sid: str, pid: str) -> Optional[Dict[str, Any]]:
    r = _redis()
    if r is None:
        return None
    try:
        raw = r.hget(_panels_key(call_sid), pid)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _save_panel(call_sid: str, panel: Dict[str, Any]) -> None:
    r = _redis()
    if r is None:
        return
    try:
        r.hset(_panels_key(call_sid), panel['id'], json.dumps(panel, default=str))
        r.expire(_panels_key(call_sid), _PANEL_TTL_S)
    except Exception as exc:
        logger.warning('[Assist tools] could not keep panel %s: %s', panel.get('id'), exc)


def _emit(call, event: str, payload: Dict[str, Any], *, agent_id=None) -> None:
    """Push to the agent whose Assist this is, in their own room only.

    Not to the call's room: that room also holds people who can hear or
    read the call (its initiator, a supervisor listening), and a look at the
    transcript is not a look at the order system. They would not pass the
    panel endpoints' check either (calls.py ``_coach_call_lookup``).
    """
    from app import socketio
    if socketio is None:        # no socket server in this process
        return
    recipient = agent_id or call.assigned_agent_id
    if not recipient:
        return
    try:
        socketio.emit(event, dict(payload, call_sid=call.signalwire_call_sid), room=str(recipient))
    except Exception as exc:
        # The panel is kept either way; the widget reads it on its next load.
        logger.warning('[Assist tools] could not push %s: %s', event, exc)


def clear_panels(call, *, generation: Optional[str] = None, agent_id=None) -> None:
    """An Assist session on this call is over (turned off, or the call
    ended): what it had open or prepared goes with it. ``generation`` names
    the session, and only its panels go: a stop that is reported late must
    not take a newer session's work with it. Without one, all of them go.

    The agent's widget is told only when no other session is up by now.
    """
    call_sid = call.signalwire_call_sid
    r = _redis()
    if r is not None and call_sid:
        try:
            key = _panels_key(call_sid)
            if generation:
                for pid, raw in (r.hgetall(key) or {}).items():
                    try:
                        stale = json.loads(raw).get('generation') == generation
                    except (TypeError, ValueError):
                        stale = True
                    if stale:
                        r.hdel(key, pid)
            else:
                r.delete(key)
        except Exception:
            pass
    state, _pinned = _session(call)
    if state and generation and state.get('generation') != generation:
        return      # a newer session is running: its widget stays as it is
    _emit(call, 'assist_panels_cleared', {}, agent_id=agent_id)


def _call_gateway(workspace_id, tool: Dict[str, Any], args: Dict[str, Any], session: str) -> Any:
    row = next((g for g in _gateway_rows(workspace_id) if g.id == tool['gateway_id']), None)
    # The gateway's filter as it is now, not as the tool list last read it:
    # an admin who takes a tool off a gateway means from this moment.
    if row is None or not _service_allows(row, tool['service'], tool['name']):
        raise RuntimeError('that tool is no longer available to Assist')
    resp = _gateway_request(
        row, 'POST', f"/services/{tool['service']}/call",
        json={'tool': tool['name'], 'arguments': args, 'session_id': session},
    )
    resp.raise_for_status()
    payload = resp.json()
    result = payload.get('result', payload) if isinstance(payload, dict) else payload
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            pass
    return result


def _for_model(result: Any) -> str:
    text = result if isinstance(result, str) else json.dumps(result, default=str, separators=(',', ':'))
    return text if len(text) <= _MODEL_RESULT_CHARS else text[:_MODEL_RESULT_CHARS] + ' …(more on the agent\'s screen)'


def run_for_sidecar(call, function: str, raw_args: Any, generation: Optional[str] = None) -> str:
    """The sidecar called a tool. Returns the text it reads back.

    ``generation`` is the attach the request says it comes from (it rides in
    the sidecar's global_data). A request from one that has since been
    stopped or replaced does nothing: turning Assist off must not be undone
    by a tool call that was already on its way.

    Every path returns text: an error here must read as "that did not work",
    never crash the sidecar's turn.
    """
    state, pinned = _session(call)
    if not state or (generation and generation != state['generation']):
        return 'Assist is no longer on for this call. Do not call tools.'
    tool = _allowed_now(call, pinned[function]) if function in pinned else None
    if tool is None:
        return 'That tool is not available. Do not call it again.'
    args, missing = clean_arguments(tool['schema'], raw_args)
    if missing:
        return (f"Not run: {', '.join(missing)} is needed and was not given. Call it "
                'again only once the customer or an earlier result has supplied it.')

    call_sid = call.signalwire_call_sid
    agent_id = state.get('agent_id')
    pid = _control_panel_id(function) if tool.get('builtin') else panel_id(function, args)
    now = time.time()
    existing = get_panel(call_sid, pid)
    if existing and existing.get('generation') != state['generation']:
        existing = None
    panel = {
        'id': pid,
        'tool': function,
        'title': panel_title(function, args),
        'args': args,
        'generation': state['generation'],
        # Which tool this is, fixed: a confirm runs this one, not whatever
        # the name means by then.
        'gateway_id': tool['gateway_id'],
        'service': tool['service'],
        # This preparation, as opposed to an earlier one with the same tool
        # and values: a confirm names the one the agent was looking at.
        'prep': uuid.uuid4().hex,
        'heard': _heard(call_sid),
        'created_at': (existing or {}).get('created_at') or now,
        'updated_at': now,
    }

    if tool.get('builtin'):
        return _offer_control(call, tool, panel, existing, agent_id)

    if tool['confirm']:
        if existing and existing.get('status') in ('confirmed', 'running'):
            return 'The agent already confirmed this one. Do not prepare it again.'
        panel.update(kind='action', status='waiting', result=None, error=None)
        _save_panel(call_sid, panel)
        _emit(call, 'assist_panel', {'panel': panel}, agent_id=agent_id)
        return ('Prepared and on the agent\'s screen, waiting for their confirm. It has NOT '
                'been done. Tell the agent it is ready to confirm, in one short line.')

    try:
        result = _call_gateway(call.workspace_id, tool, args, session=f'assist-{call_sid}')
    except Exception as exc:
        logger.warning('[Assist tools] %s failed on call %s: %s', function, call_sid, exc)
        return 'That lookup failed. Do not retry it now; carry on without it.'
    # Assist may have been turned off while the lookup ran.
    after, _ = _session(call)
    if not after or after.get('generation') != state['generation']:
        return 'Assist is no longer on for this call. Do not call tools.'
    panel.update(kind='result', status='done', result=result, error=None)
    _save_panel(call_sid, panel)
    _emit(call, 'assist_panel', {'panel': panel}, agent_id=agent_id)
    return f"{_for_model(result)}\nThis is on the agent's screen now."


_CLAIM_STALE_S = 30


def _agent_language(agent_id) -> str:
    """The language the agent works in: the first on their profile."""
    try:
        from app.models import User
        from app import db
        user = db.session.get(User, int(agent_id)) if agent_id else None
        first = ((user.languages or [None])[0] if user else None)
        return first if first in TRANSLATE_LANGUAGES else 'en-US'
    except Exception:
        return 'en-US'


def _settle_stale(call_sid: str, panel: Dict[str, Any]) -> Dict[str, Any]:
    """A control a desktop took on and never reported back (the tab closed,
    the reply was lost) is put back in the agent's hands. Doing it twice is
    harmless: the desktop skips what is already so."""
    if (panel.get('kind') == 'control' and panel.get('status') == 'running'
            and time.time() - (panel.get('updated_at') or 0) > _CLAIM_STALE_S):
        panel.update(status='failed', updated_at=time.time(),
                     error='This may not have gone through. Check the call, then try again if needed.')
        _save_panel(call_sid, panel)
    return panel


def note_heard(call_sid: str, utterance: Any) -> None:
    """Remember the line just spoken on the call, so that what Assist opens
    next can say what it was responding to."""
    r = _redis()
    if r is None or not call_sid or not isinstance(utterance, dict):
        return
    text = str(utterance.get('content') or '').strip()
    if len(text.split()) < 3:
        return                                  # "okay", "one moment"
    role = 'agent' if utterance.get('role') == 'local-caller' else 'customer'
    try:
        r.set(f'assist:heard:{call_sid}', json.dumps({'role': role, 'text': text[:240]}), ex=_PANEL_TTL_S)
    except Exception:
        pass


def _heard(call_sid: str) -> Optional[Dict[str, Any]]:
    r = _redis()
    try:
        raw = r.get(f'assist:heard:{call_sid}') if r is not None else None
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _translation_on(call) -> bool:
    r = _redis()
    try:
        return bool(r is not None and r.get(f'translate:{call.id}'))
    except Exception:
        return False


def _offer_control(call, tool, panel, existing, agent_id) -> str:
    """Put a call control in front of the agent: as one click, or, when the
    workspace lets Assist do it, as something their desktop does now."""
    control = tool['control']
    if control == 'translate' and _translation_on(call):
        # An agent in one language and a caller in another is then what the
        # call is meant to look like.
        return 'Translation is already on for this call. Call sidecar_skip.'
    # A hold can be wanted again later in the call; a recording or a
    # callback that was made is made.
    # (A translation that was started and then stopped can be offered
    # again too; while it is on, the check above has already answered.)
    settled = (('waiting', 'auto', 'running') if control in ('hold', 'translate')
               else ('waiting', 'auto', 'running', 'confirmed'))
    if existing and existing.get('status') in settled:
        return 'That is already with the agent. Call sidecar_skip.'
    title = tool['title']
    if control == 'translate':
        theirs = panel['args'].get('caller_language')
        mine = _agent_language(agent_id)
        if theirs == mine:
            return (f"Not offered: {TRANSLATE_LANGUAGES.get(mine, mine)} is the agent's own language. "
                    'caller_language is the OTHER language, the one the caller speaks. Call it '
                    'again with that language if you know it; otherwise call sidecar_skip.')
        # Into the language of the agent whose Assist this is, which the
        # desktop uses when it starts it.
        panel['args'] = dict(panel['args'], agent_language=mine)
        title = f"Translate ({TRANSLATE_LANGUAGES.get(theirs, 'another language')})"
    if control == 'callback':
        # Who to ring: the customer's number whichever way the call went.
        number = getattr(call, 'customer_number', None) or getattr(call, 'from_number', None)
        if not number:
            return 'There is no number on this call to ring back. Call sidecar_skip.'
        panel['args'] = dict(panel['args'], phone_number=number)
    panel.update(kind='control', control=control, title=title, result=None, error=None,
                 status='waiting' if tool['confirm'] else 'auto')
    _save_panel(call.signalwire_call_sid, panel)
    _emit(call, 'assist_panel', {'panel': panel}, agent_id=agent_id)
    if tool['confirm']:
        return "It is on the agent's screen as one click. It has NOT been done. Call sidecar_skip."
    return "The agent's desktop is doing it now. Call sidecar_skip."


def finish_control(call, pid: str, prep: Optional[str], ok: bool,
                   error: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The agent's desktop reports what became of a call control it took on
    (confirm_panel marked it running)."""
    call_sid = call.signalwire_call_sid
    state, _pinned = _session(call)
    panel = get_panel(call_sid, pid)
    if panel is None or not state or panel.get('generation') != state['generation']:
        return None
    if panel.get('kind') != 'control' or panel.get('status') != 'running' or panel.get('prep') != prep:
        return panel
    panel.update(status='confirmed' if ok else 'failed',
                 error=None if ok else (str(error)[:200] if error else 'It did not go through.'),
                 updated_at=time.time())
    _save_panel(call_sid, panel)
    _emit(call, 'assist_panel', {'panel': panel}, agent_id=state.get('agent_id'))
    _tell_sidecar(call, f"{panel['tool']} is done." if ok
                  else f"{panel['tool']} did not go through: {panel['error']}")
    return panel


def _tell_sidecar(call, text: str) -> None:
    """Let the sidecar know what the agent did with something it prepared,
    so it does not prepare it again and can say what comes next. Only when
    one is attached, and never in the way of the agent's click."""
    call_sid = call.signalwire_call_sid
    try:
        from app.services.coach import get_attached_state
        if not call_sid or not get_attached_state(call_sid):
            return
        from app.services.signalwire_api import get_signalwire_api
        get_signalwire_api().poke_ai_sidecar(call_sid, f'[AGENT ACTION] {text}')
    except Exception as exc:
        logger.warning('[Assist tools] could not tell the sidecar about %s: %s', call_sid, exc)


def confirm_panel(call, pid: str, prep: Optional[str] = None, *,
                  automatic: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The agent confirmed a prepared action: run it, once. Returns
    ``(panel, error)``; with no error the panel carries the outcome
    (``confirmed`` or ``failed``).

    ``prep`` is the preparation the agent's screen showed. Assist stopped
    and started again can prepare the same tool with the same values under
    the same panel id; a click that was meant for the earlier one (another
    tab, a slow request) must not run the later one.

    The whole step is taken under a lock: read that it is waiting, mark it
    running, run it, save the outcome. Two clicks, two tabs or a retried
    request cannot both find it waiting. Without the lock nothing runs.
    """
    call_sid = call.signalwire_call_sid
    r = _redis()
    if r is None or not call_sid:
        return None, 'That is no longer open.'
    lock = f'assist:confirm:{call_sid}:{pid}'
    try:
        held = r.set(lock, '1', nx=True, ex=_CONFIRM_LOCK_TTL_S)
    except Exception as exc:
        logger.warning('[Assist tools] confirm lock unavailable on %s: %s', call_sid, exc)
        held = False
    if not held:
        return get_panel(call_sid, pid), 'That is already running. Check it in a moment.'

    try:
        state, pinned = _session(call)
        panel = get_panel(call_sid, pid)
        if panel is None:
            return None, 'That is no longer open.'
        if not state or panel.get('generation') != state['generation']:
            return panel, 'Assist is no longer on for this call, so this was not done.'
        if panel.get('prep') != prep:
            return panel, 'This was prepared again since you opened it. Check it and confirm again.'
        if panel.get('kind') == 'control':
            # The agent's desktop does this one: here it is only taken on,
            # once, so two tabs cannot both do it. finish_control hears
            # what became of it.
            panel = _settle_stale(call_sid, panel)
            if panel.get('status') not in ('waiting', 'auto', 'failed'):
                return panel, 'That has already been handled.'
            pinned_tool = pinned.get(panel['tool'])
            tool = _allowed_now(call, pinned_tool) if pinned_tool is not None else None
            if tool is None:
                return panel, 'That is no longer available to Assist.'
            # ``automatic``: the desktop taking on what the workspace lets
            # Assist do without asking, as opposed to the agent's click. It
            # may only take on an offer that is still one of those: the
            # setting may have been changed to "needs a click" since.
            if automatic and panel.get('status') != 'auto':
                return panel, 'That needs your click.'
            if panel.get('status') == 'auto' and tool['confirm']:
                panel.update(status='waiting', updated_at=time.time())
                _save_panel(call_sid, panel)
                _emit(call, 'assist_panel', {'panel': panel}, agent_id=state.get('agent_id'))
                if automatic:
                    return panel, 'That needs your click.'
            if panel.get('control') == 'translate' and _translation_on(call):
                panel.update(status='confirmed', updated_at=time.time())
                _save_panel(call_sid, panel)
                _emit(call, 'assist_panel', {'panel': panel}, agent_id=state.get('agent_id'))
                return panel, 'Translation is already on.'
            panel.update(status='running', error=None, updated_at=time.time())
            _save_panel(call_sid, panel)
            _emit(call, 'assist_panel', {'panel': panel}, agent_id=state.get('agent_id'))
            return panel, None
        if panel.get('kind') != 'action' or panel.get('status') not in ('waiting', 'failed'):
            return panel, 'That has already been handled.'

        agent_id = state.get('agent_id')
        panel.update(status='running', updated_at=time.time())
        _save_panel(call_sid, panel)
        try:
            pinned_tool = pinned.get(panel['tool'])
            if (pinned_tool is None or pinned_tool['gateway_id'] != panel.get('gateway_id')
                    or pinned_tool['service'] != panel.get('service')):
                raise RuntimeError('that tool is no longer available to Assist')
            tool = _allowed_now(call, pinned_tool)
            if tool is None:
                raise RuntimeError('that tool is no longer available to Assist')
            # Checked again against the schema, not trusted from when the
            # model asked.
            args, missing = clean_arguments(tool['schema'], panel.get('args'))
            if missing:
                raise RuntimeError(f"missing {', '.join(missing)}")
            result = _call_gateway(call.workspace_id, tool, args, session=f'assist-{call_sid}')
            refused = isinstance(result, dict) and (
                result.get('ok') is False or result.get('success') is False or result.get('error'))
            panel.update(
                status='failed' if refused else 'confirmed', result=result,
                error=str(result.get('error') or result.get('message') or 'It was refused.') if refused else None)
        except Exception as exc:
            logger.warning('[Assist tools] confirm %s failed on call %s: %s', panel.get('tool'), call_sid, exc)
            panel.update(status='failed', error='It did not go through. You can try again.')
        panel['updated_at'] = time.time()
        # The agent may have changed Assist's mode while this ran, which
        # hands the panel to the new session: the outcome belongs there.
        stored = get_panel(call_sid, pid)
        if stored and stored.get('generation'):
            panel['generation'] = stored['generation']
        _save_panel(call_sid, panel)          # the outcome is kept before the lock goes
    finally:
        try:
            r.delete(lock)
        except Exception:
            pass

    _emit(call, 'assist_panel', {'panel': panel}, agent_id=agent_id)
    if panel['status'] == 'confirmed':
        _tell_sidecar(call, f"The agent confirmed {panel['tool']} and it is done. Result: {_for_model(panel['result'])}")
    else:
        _tell_sidecar(call, f"The agent confirmed {panel['tool']} but it did not go through: {panel['error']}")
    return panel, None


def dismiss_panel(call, pid: str) -> Optional[Dict[str, Any]]:
    """The agent said "not now" to a prepared action. It stays in the widget,
    marked, so the log still points at something."""
    call_sid = call.signalwire_call_sid
    state, _pinned = _session(call)
    panel = get_panel(call_sid, pid)
    if panel is None or not state or panel.get('generation') != state['generation']:
        return None
    if panel.get('kind') not in ('action', 'control') or panel.get('status') != 'waiting':
        return panel
    panel.update(status='dismissed', updated_at=time.time())
    _save_panel(call_sid, panel)
    _emit(call, 'assist_panel', {'panel': panel}, agent_id=state.get('agent_id'))
    _tell_sidecar(call, f"The agent set {panel['tool']} aside for now. It was not done. "
                        'Do not prepare it again unless the customer asks for it again.')
    return panel

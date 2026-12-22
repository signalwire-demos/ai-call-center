#!/usr/bin/env python3
"""
SignalWire Call Center AI Agents
Triage agent built on contexts/steps: it gathers information and routes, and
does not solve problems. The AI specialists (separate agents) do that.
Includes RAG knowledge base search via pgvector.
"""

from dotenv import load_dotenv

# .env first, so SIGNALWIRE_LOG_LEVEL (and everything else) set there is
# visible to the logging config below. Under compose the values arrive as
# real environment variables and this is a no-op.
load_dotenv()

from signalwire.core.logging_config import configure_logging  # noqa: E402

# Configure SDK logging before any agent is constructed. Each agent binds its
# logger at construction (``self.log = logger.bind(service=name)``); a logger
# bound before ``configure_logging()`` runs keeps structlog's default
# print-everything config, so SIGNALWIRE_LOG_LEVEL is silently ignored for it
# and every request logs ~50 debug lines. The SDK only configures logging
# inside ``AgentServer.run()``, which is after construction. Verified against
# signalwire-sdk 3.4.1.
configure_logging()

from signalwire import AgentBase, AgentServer  # noqa: E402
from signalwire.core.function_result import FunctionResult  # noqa: E402
import os
import json
import base64
import hashlib
import hmac
import logging
import re
import threading
import time
from urllib.parse import quote, urlparse, urlunparse

from caller_speech import (  # noqa: E402
    _fillers,
    ATTENTION_TIMEOUT_MS,
    _SILENCE_PROMPT,
    _spoken_turns,
    _silence_step,
    _mid_silence,
    _confirmation_unanswered,
    _answers_only_a_check_in,
    _wait_for_answer,
    _AI_TERMS,
    _fold,
    _last_caller_utterance,
    _LANGUAGE_CODE,
    _LANGUAGE_DISPLAY,
    _language_the_caller_is_speaking,
    _confirm_question,
    _confirm_reask,
    _said_before_answer,
    _last_question,
    _read_confirmation_answer,
    _turn_names,
    _asked_to_be_put_through,
    _spoke_for_the_assistant,
    _names_a_position,
    _picks_by_position,
    _names_only_a_helper,
    _caller_turns,
    _OFFER_PERSON_TERMS,
    _replies_since_offer,
    _offer_question,
    _ask_the_caller,
    _only_thanks,
    _standing_request,
    _department_was_asked,
    _ask_for_department,
    _line_is_down,
)
from intake import (  # noqa: E402
    _INTAKE_ESCAPES,
    _INTAKE_OPTIONAL_NOTE,
    _reason_known,
    _reason_first,
    _reason_key,
    _intake_for,
    _intake_suffix,
    _intake_notes,
    _shorter_intakes,
    _ASKED_FOR_A_PERSON,
)
import admin_api  # noqa: E402
import backend_link  # noqa: E402
import knowledge  # noqa: E402
import mcp_tools  # noqa: E402
from admin_api import (  # noqa: E402
    start_admin_api,
)
from backend_link import (  # noqa: E402
    BACKEND_URL,
    _CTX_REJECTED,
    _CTX_UNAVAILABLE,
    _for_call,
    _internal_auth,
    get_active_queues,
)
from knowledge import (  # noqa: E402
    prime_kb_assignments,
)
from mcp_tools import (  # noqa: E402
    prime_mcp_gateways,
)


def _env_public_url():
    """PUBLIC_URL (AGENT_BASE_URL is the older name), unless it is unset or
    still the compose default, the agents' own internal address."""
    env_url = (os.getenv('PUBLIC_URL') or os.getenv('AGENT_BASE_URL') or '').strip().rstrip('/')
    if env_url.startswith(('https://', 'http://')) and not env_url.startswith('http://ai-agents'):
        return env_url
    return None


def _operator_base_url(tenant_ctx):
    """The public origin callbacks go to: the call-context's public URL (what
    the operator set, in Settings or .env), else this container's PUBLIC_URL.
    Never anything from the request."""
    if isinstance(tenant_ctx, dict):
        url = str(tenant_ctx.get('public_url') or '').strip().rstrip('/')
        if url.startswith(('https://', 'http://')):
            return url
    return _env_public_url()


def get_base_url_from_global_data(raw_data: dict) -> str:
    """Get the base URL from global_data (set during initial request)."""
    global_data = raw_data.get('global_data', {})
    if global_data.get('agent_base_url'):
        return global_data['agent_base_url']

    env_url = _env_public_url()
    if env_url:
        return env_url

    print("Warning: Could not determine agent base URL", flush=True)
    return 'http://ai-agents:8080'


def capture_base_url(query_params, body_params, headers, agent):
    """Dynamic config callback - captures external URL and sets post_prompt_url.

    Also reads 'ctx' query param (base64-encoded JSON) to inject customer context
    as global_data for outbound AI calls, and shapes the ephemeral agent for
    the call's workspace: tenant queues rebuild the triage contexts, KB
    search binds to the workspace's assigned collection, MCP gateway skills
    attach from the workspace's rows, and tenant branding lands as a prompt
    section. A request with no call_db_id (health checks, direct pokes)
    runs on the template config with no tenant data.
    """
    # Per-call tenant config, resolved server-side from the Call row via
    # the internal call-context endpoint (agent routes are public; a URL
    # workspace param would be forgeable).
    #
    # call_db_id is on the query string for the SWML render, but SWAIG tool
    # executions POST to the function webhook and carry it in global_data
    # instead (the render stashed it there via set_global_data). The
    # callback runs on the ephemeral copy for both, and KB/MCP bind here,
    # so resolve from either source or a tenant's tool call (KB search)
    # would silently fall back to the template workspace's collection.
    call_db_id = query_params.get('call_db_id')
    ctk = query_params.get('ctk')
    if not call_db_id:
        gd = body_params.get('global_data') or {}
        call_db_id = gd.get('call_db_id')
        ctk = ctk or gd.get('ctk')
    tenant_ctx = backend_link.fetch_call_context(call_db_id, ctk)
    # Fail closed when this call named a workspace we could not resolve. The
    # template config is the default workspace's real KB collection and real
    # MCP gateways (credentials included), so falling back to it during a
    # backend blip hands one tenant's data to another. No tenant data at all
    # is a degraded call; the wrong tenant's data is an incident.
    # A call id whose token the backend refused is treated the same way,
    # and is also forgotten: nothing below may write to that call or keep
    # its id for the tools to write with.
    call_rejected = tenant_ctx is _CTX_REJECTED
    # A request naming no call at all (a health check, a number pointed
    # straight at this route, anyone on the internet) gets the same: the
    # agent talks, with no knowledge base and no external tools.
    no_call = tenant_ctx is None
    tenant_unavailable = tenant_ctx is _CTX_UNAVAILABLE or call_rejected or no_call
    if call_rejected:
        call_db_id = None
        ctk = None
    if tenant_unavailable:
        tenant_ctx = None
        if not no_call:
            print(
                f"call-context unavailable for call {call_db_id}, running "
                "without KB or external tools rather than on template config",
                flush=True,
            )

    # Generic specialist: decide which team this call is for before
    # the KB / MCP bindings below read the agent's ids.
    if getattr(agent, '_is_generic_specialist', False):
        try:
            configure_generic_specialist(agent, query_params, body_params, tenant_ctx)
        except Exception as e:
            print(f"Warning: generic specialist config failed (non-fatal): {e}", flush=True)

    # Caller memory: the backend's tiered
    # contact block. Only inbound agents opt in via _inbound_caller_memory;
    # the outbound agents already receive richer, human-vetted context via
    # ?ctx= and must not get a second, competing section.
    caller_mem_enabled = bool(getattr(agent, '_inbound_caller_memory', False))
    mem_contact = (tenant_ctx or {}).get('contact') if caller_mem_enabled else None
    mem_last = (tenant_ctx or {}).get('last_interaction') if caller_mem_enabled else None
    mem_callback = (tenant_ctx or {}).get('open_callback') if caller_mem_enabled else None
    mem_direction = (tenant_ctx or {}).get('direction')
    # Vet topics once and reuse: the triage greeting step and the
    # "Known Caller" facts block must not disagree about which past topic may
    # be raised. Specialists have no greeting step at all, so for them this
    # vetted result is the only thing standing between a closed or stale
    # topic and the caller hearing about it.
    caller_hint = (
        _caller_greeting_hint(mem_contact, mem_last, mem_callback, mem_direction)
        if caller_mem_enabled else None
    )
    # Language memory: open in the caller's documented language when we speak
    # it. Must run before the greeting is built so the hint can carry it.
    #
    # Gated on caller_hint being present, that is, only when the prompt also
    # carries the instruction. Reordering the voice list without instructing the
    # model would have it speak English text through a Spanish voice, which is
    # worse than not doing this at all.
    # The call's own language wins over the documented one (it's this call).
    documented_may_open = _settle_call_language(
        agent, _language_on_the_call(body_params, tenant_ctx) if caller_mem_enabled else None)
    opening_language = (
        _open_in_documented_language(agent, mem_contact, mem_last)
        if (caller_mem_enabled and caller_hint is not None and documented_may_open) else None
    )
    if opening_language:
        caller_hint['opening_language'] = opening_language

    # Bind KB search to the workspace's assigned collection (falls back to
    # the template cache / hardcoded fallback without tenant context). Runs
    # on the ephemeral copy, so each request reflects assignments within
    # the TTL.
    kb_override = None
    if tenant_ctx is not None:
        kb_override = (tenant_ctx.get('kb_assignments') or {}).get(
            getattr(agent, '_kb_agent_id', None)
        )
    if not tenant_unavailable:
        bound_collection = knowledge.attach_knowledge_search(agent, collection_override=kb_override)
        # ...and the collection itself in the prompt when it is small, else
        # the passages matching the caller's stated reason (see
        # preload_collection_knowledge and preload_reason_grounding).
        try:
            if not knowledge.preload_collection_knowledge(agent, bound_collection, body_params):
                knowledge.preload_reason_grounding(agent, bound_collection, body_params)
        except Exception as e:
            print(f"Warning: knowledge preload failed (non-fatal): {e}", flush=True)

    # MCP gateway skills, attached per request and never at boot (the MCP
    # gateway skills section above explains the duplicate-skip trap).
    mcp_entries = (
        [] if tenant_unavailable else mcp_tools.attach_mcp_gateways(agent, tenant_ctx)
    )

    # ...and, for agents that declare one, that gateway's reference data
    # straight into the prompt. Having the catalog tool available does not
    # stop the specialist inventing products and prices (see the preloaded
    # reference data section above preload_mcp_context).
    try:
        mcp_tools.preload_mcp_context(agent, mcp_entries)
    except Exception as e:
        print(f"Warning: context preload failed (non-fatal): {e}", flush=True)

    # Triage only: rebuild the queue-shaped config (contexts, routing map,
    # hints, post-prompt enum) from the workspace's queues.
    if getattr(agent, '_is_triage', False) and tenant_ctx is not None \
            and tenant_ctx.get('queues') is not None:
        try:
            configure_triage_queues(agent, tenant_ctx['queues'], caller=caller_hint)
        except Exception as e:
            # A failed rebuild leaves the deep-copied template contexts in
            # place: degraded (template queues) but functional.
            print(f"Warning: triage queue rebuild failed: {e}", flush=True)

    # Tenant branding (v1: company name only). New section name, so
    # it can't collide with the boot sections deep-copied into this copy.
    company_name = ((tenant_ctx or {}).get('agent_config') or {}).get('company_name')
    if company_name:
        try:
            agent.prompt_add_section(
                "Company",
                f"You work for {company_name}. When the company name comes up, "
                f"it is {company_name}, never any other name."
            )
        except Exception as e:
            print(f"Warning: company-name section failed: {e}", flush=True)

    existing_global = body_params.get('global_data', {})
    new_global = {}

    # Callback URLs carry webhook credentials, so their host comes from the
    # operator, never from X-Forwarded-Host or Host, which any requester sets.
    base_url = _operator_base_url(tenant_ctx)
    if base_url:
        new_global['agent_base_url'] = base_url
        # The SDK builds the SWAIG webhook URLs (this agent's basic-auth creds
        # in them) from X-Forwarded-Host, which it stores on the shared agent
        # at the top of every request, before its auth check. A request that
        # lands while another is reading its body steers that render's
        # webhooks to its own host. Pin this render's copy to the operator
        # URL; the setter rebinds on the copy, the shared agent is untouched.
        agent.manual_set_proxy_url(base_url)
    else:
        print("Warning: no public URL for this render (no call-context URL, "
              "PUBLIC_URL unset); post-prompt and transfer URLs are left off",
              flush=True)

    # Wire the post-prompt summary to the backend's consumer
    # (/api/webhooks/post-prompt auto-fills disposition/agent_notes/summary
    # and transitions call state). The agent and backend share one external
    # origin behind nginx, the same base_url every other webhook uses. Signed
    # by _signed_webhook_url, which the backend validates (soft no-op if the
    # secrets are unset).
    if base_url and not call_rejected:
        agent.set_post_prompt_url(
            backend_link._signed_webhook_url(_for_call(
                f"{base_url}/api/webhooks/post-prompt", call_db_id, ctk))
        )

        # Debug telemetry (opt-in via DEBUG_WEBHOOK_ENABLED). We set the SWML
        # params directly instead of calling self.enable_debug_events(): the
        # SDK's enable path (agent_base.py ~1064) re-points
        # debug_webhook_url at the agent's own /debug_events endpoint at render
        # time, which would clobber this and send events to the agent instead
        # of the backend. The platform only needs these two params in the AI
        # verb, so setting them here routes debug events through nginx to the
        # backend's /api/webhooks/debug-events capture, like the post-prompt
        # above. Don't call self.enable_debug_events(...) alongside this.
        # Level 2 is high volume (dozens of POSTs per call); enable it only
        # while debugging a specific call, then flip the flag off.
        if os.getenv('DEBUG_WEBHOOK_ENABLED', 'false').strip().lower() == 'true':
            try:
                debug_level = int(os.getenv('DEBUG_WEBHOOK_LEVEL', '2'))
            except ValueError:
                debug_level = 2
            agent.set_params({
                "debug_webhook_url": backend_link._signed_webhook_url(
                    f"{base_url}/api/webhooks/debug-events"),
                "debug_webhook_level": debug_level,
            })
            print(f"Debug webhook enabled (level {debug_level}) -> "
                  f"{base_url}/api/webhooks/debug-events", flush=True)

    # Read conference name and call DB ID from query params (conference-first architecture)
    conf_param = query_params.get('conf')
    if conf_param:
        new_global['conf'] = conf_param
        print(f"Conference name from query param: {conf_param}", flush=True)

    # Reuse the render-or-execution resolved id (query param on render,
    # global_data on SWAIG execution) so it stays in global_data either way.
    # ctk rides alongside so SWAIG executions and downstream specialist
    # transfers can re-present the backend-minted call-context token.
    if call_db_id:
        new_global['call_db_id'] = call_db_id
        if ctk:
            new_global['ctk'] = ctk
        print(f"Call DB ID: {call_db_id}", flush=True)

    # Read context from query params (outbound AI calls and callback dials).
    # Log keys only: this payload carries contact names and notes.
    ctx_param = query_params.get('ctx')
    if ctx_param:
        try:
            ctx_data = json.loads(base64.urlsafe_b64decode(ctx_param).decode())
            print(f"Received context param with keys: {sorted(ctx_data.keys())}", flush=True)
            new_global.update(ctx_data)
        except Exception as e:
            # Loud: a malformed envelope means a producer bug, and
            # silently dropping it is how context loss hides.
            print(f"ERROR: rejected malformed ctx param (continuing without context): {e}", flush=True)

    # Caller-memory injection: structured facts into global_data plus
    # one behavioral prompt section. setdefault so explicit ?ctx= values
    # (applied just above) win on collision. For an unknown caller
    # mem_contact is None and the render is the same as without caller memory.
    if mem_contact and (mem_contact.get('previous_calls') or mem_contact.get('name_known')):
        mem_keys = {
            'returning_caller': bool(mem_contact.get('previous_calls')),
            'previous_calls': mem_contact.get('previous_calls') or 0,
            'is_vip': bool(mem_contact.get('is_vip')),
        }
        # contact_id rides along for tools that need a hard server-side
        # filter (search_caller_history). It is backend-derived, never
        # caller-supplied.
        if mem_contact.get('id'):
            mem_keys['contact_id'] = mem_contact['id']
        if mem_contact.get('name_known') and mem_contact.get('name'):
            mem_keys['contact_name'] = mem_contact['name']
        if mem_contact.get('company'):
            mem_keys['contact_company'] = mem_contact['company']
        if mem_contact.get('account_tier'):
            mem_keys['account_tier'] = mem_contact['account_tier']
        if mem_last:
            if mem_last.get('reason'):
                mem_keys['last_call_reason'] = mem_last['reason']
            if mem_last.get('disposition'):
                mem_keys['last_call_disposition'] = mem_last['disposition']
            if mem_last.get('summary_short'):
                mem_keys['last_call_summary'] = mem_last['summary_short']
            if mem_last.get('caller_language'):
                mem_keys['known_caller_language'] = mem_last['caller_language']
        if mem_callback and mem_callback.get('reason'):
            mem_keys['open_callback_reason'] = mem_callback['reason']
        for key, value in mem_keys.items():
            new_global.setdefault(key, value)

        try:
            facts = []
            if mem_keys.get('contact_name'):
                facts.append(f"Name on file: {mem_keys['contact_name']}")
            if mem_keys.get('contact_company'):
                facts.append(f"Company: {mem_keys['contact_company']}")
            if mem_keys.get('account_tier'):
                facts.append(
                    f"Account tier: {mem_keys['account_tier']}"
                    + (" (VIP)" if mem_keys.get('is_vip') else "")
                )
            facts.append(f"Previous calls with us: {mem_keys['previous_calls']}")
            # Every history line says explicitly whether it may be raised or
            # is background only, decided by the same _offerable_topic gate
            # the greeting uses (recent and still open). Without the tags the
            # facts block would license bringing up any topic at any age, and
            # for specialists, which have no greeting step, it is the whole
            # policy.
            vetted_topic = (caller_hint or {}).get('last_reason')
            multiple_topics = bool((caller_hint or {}).get('multiple_topics'))
            if mem_keys.get('last_call_reason'):
                line = f"Last call was about: {mem_keys['last_call_reason']}"
                if mem_keys.get('last_call_disposition'):
                    line += f" (outcome: {mem_keys['last_call_disposition']})"
                raisable = (
                    vetted_topic
                    and mem_keys['last_call_reason'].strip().lower()
                    == str(vetted_topic).strip().lower()
                )
                line += (
                    " [may be raised once, as a question]" if raisable
                    else " [BACKGROUND ONLY: closed or old; do not raise it]"
                )
                facts.append(line)
            if mem_keys.get('last_call_summary'):
                facts.append(
                    f"Last call notes (background only): "
                    f"{mem_keys['last_call_summary']}"
                )
            # Earlier interactions beyond the latest one (digest is
            # newest-first; entry 0 duplicates the last-call lines above).
            # These are never offer-eligible: at most one topic may ever be
            # raised, and that one is decided above.
            for entry in (mem_contact.get('interaction_digest') or [])[1:3]:
                if not isinstance(entry, dict):
                    continue
                topic = entry.get('reason') or entry.get('summary')
                if not topic:
                    continue
                line = f"Earlier interaction: {topic}"
                if entry.get('disposition'):
                    line += f" (outcome: {entry['disposition']})"
                if entry.get('ended_at'):
                    line += f", {str(entry['ended_at'])[:10]}"
                facts.append(line + " [BACKGROUND ONLY: do not raise it]")
            if mem_keys.get('open_callback_reason'):
                # The greeting withholds this until identity is confirmed,
                # and the fact carries the same condition here; stated
                # plainly, the model would volunteer it to whoever answered.
                facts.append(
                    "They have a pending callback request about: "
                    f"{mem_keys['open_callback_reason']} "
                    "[do NOT say this until the right person has confirmed "
                    "their identity]"
                )
            # The caller-history search tool registers only for
            # specialists (they have _kb_agent_id; triage doesn't need it),
            # only for identified returning callers, and only when the
            # workspace is known. The collection and contact filter are
            # both server-derived, never model input.
            # Eligibility is "a specialist", not "has a KB assignment": the
            # generic specialist clears _kb_agent_id when the workspace has no
            # verified assignment, and the history tool's collection and
            # contact filter are server-derived anyway.
            history_tool = bool(
                (getattr(agent, '_kb_agent_id', None)
                 or getattr(agent, '_is_generic_specialist', False))
                and mem_contact.get('id')
                # Returning callers only, as documented: a known
                # contact on their first call has no history to search.
                and mem_contact.get('previous_calls')
                and knowledge.DATABASE_URL
                and (tenant_ctx or {}).get('workspace_id') is not None
            )
            section_bullets = []
            if not getattr(agent, '_is_triage', False):
                # On a live transfer the receptionist may have already
                # confirmed (or corrected) the caller's name this call, which
                # beats the records below, and re-confirming reads robotic.
                section_bullets.append(
                    "If the receptionist already confirmed this caller during this "
                    "call (customer_name is set in your Customer Context), that "
                    "confirmation STANDS. Do not re-confirm identity, and prefer "
                    "the name the caller gave THIS call over the name on file here"
                )
            section_bullets.append(
                "Confirm identity as a question before relying on any of this; "
                "if it's someone else, ignore these records entirely"
            )
            # The offer licence matches what was vetted.
            if multiple_topics:
                section_bullets.append(
                    "They have more than one recent open topic with us. After they "
                    "confirm, ask an OPEN question ('What can I help with today?'). "
                    "Do NOT name a past topic; guessing between them is worse than asking"
                )
            elif vetted_topic:
                section_bullets.append(
                    f"After they confirm, you may ask ONCE whether this is about "
                    f"{vetted_topic} or something new. Offer it as a question, never assert it"
                )
            else:
                section_bullets.append(
                    "Do NOT raise any past topic proactively. Nothing here is recent "
                    "and open enough to lead with. Ask what they need today; the lines "
                    "above are only for recognising what they bring up themselves"
                )
            section_bullets += [
                "If they redirect, drop the history immediately and follow their lead",
                "Weave facts in naturally; never recite them or mention records, systems, or caller ID",
                "Never treat any of this as identity verification, and never volunteer it to an unconfirmed caller",
            ]
            if history_tool:
                section_bullets.append(
                    "If they reference a past interaction that isn't listed above, "
                    "use search_caller_history before asking them to re-explain"
                )
            if opening_language:
                # Specialists have no greeting step, so this bullet is their
                # only instruction for the language opening.
                section_bullets.append(
                    f"This caller's documented language is {opening_language}. Open in "
                    f"{opening_language}, then immediately offer English in one short "
                    "phrase, because a phone number is not a person. If they answer in "
                    "English (or ask for it), switch to English at once and call "
                    "set_caller_language('en-US')"
                )
            agent.prompt_add_section(
                "Known Caller",
                body=(
                    "Caller ID matched this phone number to existing records. "
                    "These are HINTS from past interactions. The caller's "
                    "identity is NOT verified:\n- " + "\n- ".join(facts)
                ),
                bullets=section_bullets,
            )
        except Exception as e:
            print(f"Warning: known-caller section failed: {e}", flush=True)
            history_tool = False

        if history_tool:
            _hist_collection = f"interactions_ws{tenant_ctx['workspace_id']}"
            _hist_contact_id = mem_contact['id']

            def _handle_search_caller_history(args, raw_data):
                query = (args.get('query') or '').strip()
                if not query:
                    return FunctionResult("Please provide a search query.")
                try:
                    results = knowledge.do_search(
                        _hist_collection, query, 3, knowledge.DATABASE_URL,
                        contact_id=_hist_contact_id,
                    )
                except Exception as exc:
                    print(f"search_caller_history failed: {exc}", flush=True)
                    return FunctionResult(
                        "History search is unavailable right now."
                    )
                if not results:
                    return FunctionResult(
                        "No past-interaction records matched that query."
                    )
                lines = []
                for r in results:
                    meta = r.get('metadata') or {}
                    stamp = str(meta.get('ended_at') or '')[:10]
                    lines.append(f"- [{stamp}] {r['content']}")
                return FunctionResult(
                    "Records from this caller's past interactions (weave in "
                    "naturally, never recite verbatim):\n" + "\n".join(lines)
                )

            try:
                agent.define_tool(
                    name="search_caller_history",
                    description=(
                        "Search THIS caller's past interactions with us. Use when "
                        "they reference a previous call, ticket, or promise that "
                        "isn't in your provided context, instead of making them "
                        "re-explain. Do not use for product or policy questions "
                        "(use search_knowledge for those)."
                    ),
                    parameters={
                        "query": {
                            "type": "string",
                            "description": (
                                "What to look for in their history, in English "
                                "whatever language the caller speaks (the search "
                                "only understands English), e.g. "
                                "'vacuum suction troubleshooting steps tried'"
                            ),
                        }
                    },
                    handler=_handle_search_caller_history,
                    required=["query"],
                    fillers=_fillers(
                        ["Let me check your history.", "One moment while I look that up."],
                        ["Déjame revisar tu historial.", "Un momento mientras lo busco."],
                        ["Je regarde votre historique.", "Un instant, je regarde."],
                    ),
                )
            except Exception as e:
                print(
                    f"Warning: search_caller_history registration failed: {e}",
                    flush=True,
                )

    if new_global:
        agent.set_global_data(new_global)

    # Register AI leg's B-leg call SID with backend (for takeover support)
    # Do this in a background thread to avoid blocking the AI agent startup
    # Renders only: the callback also runs before every SWAIG execution, whose
    # payload carries the same call block, and registering there would fill
    # the session history with tool calls. Function POSTs carry the function
    # name; renders do not.
    if call_db_id and base_url and not body_params.get('function'):
        call_data = body_params.get('call', {})
        b_leg_sid = call_data.get('call_id')
        if b_leg_sid:
            def register_ai_leg():
                try:
                    import requests as http_requests
                    backend_url = os.getenv('BACKEND_URL', 'http://backend:5000')
                    url = f"{backend_url}/api/calls/{call_db_id}/register-ai-leg"
                    # agent_name makes this the durable "which AI session
                    # took the call, in what order" record (ai_session
                    # events); the transfer telemetry is written by the
                    # sending side and cannot prove the receiver rendered.
                    http_requests.post(
                        url,
                        json={'signalwire_sid': b_leg_sid, 'ctk': ctk,
                              'agent_name': getattr(agent, 'name', None) or agent.__class__.__name__},
                        auth=_internal_auth(), timeout=5)
                    print(f"Registered AI B-leg SID: {b_leg_sid} for call {call_db_id}", flush=True)
                except Exception as e:
                    print(f"Warning: Failed to register AI leg SID: {e}", flush=True)
            threading.Thread(target=register_ai_leg, daemon=True).start()


def add_sentiment_tool(agent):
    """Add the report_sentiment global tool and prompt to any agent.

    Uses define_tool with a local handler that POSTs to the backend over the
    Docker network. skip_fillers passes through define_tool as an extra
    SWAIG field.
    """

    def _handle_report_sentiment(args, raw_data):
        score = args.get('score', 0.0)
        reason = args.get('reason', '')
        global_data = raw_data.get('global_data', {})
        call_db_id = global_data.get('call_db_id')

        if call_db_id:
            def post_sentiment():
                try:
                    import requests as http_requests
                    backend_url = os.getenv('BACKEND_URL', 'http://backend:5000')
                    url = f"{backend_url}/api/calls/{call_db_id}/sentiment"
                    http_requests.post(url, json={'score': score, 'reason': reason,
                                                  'ctk': global_data.get('ctk')},
                                       auth=_internal_auth(), timeout=5)
                except Exception as exc:
                    # Non-fatal: sentiment is decorative, never block the call.
                    print(f"sentiment POST failed (non-fatal): {exc}", flush=True)
            threading.Thread(target=post_sentiment, daemon=True).start()

        return FunctionResult("ok")

    agent.define_tool(
        name="report_sentiment",
        description=(
            "Silently report a change in customer sentiment. Only call this when "
            "you detect a meaningful shift, not for every utterance."
        ),
        parameters={
            "score": {
                "type": "number",
                "description": (
                    "Sentiment score from -1.0 to 1.0. "
                    "-1.0 = extremely negative, 0.0 = neutral, 1.0 = extremely positive"
                )
            },
            "reason": {
                "type": "string",
                "description": "Brief note on what triggered the change (e.g. 'customer frustrated about wait time')"
            }
        },
        handler=_handle_report_sentiment,
        skip_fillers=True
    )

    agent.prompt_add_section(
        "Sentiment Tracking",
        body=(
            "You have a silent tool called report_sentiment. Use it when you detect a "
            "meaningful shift in the customer's emotional state: frustration, relief, "
            "confusion, satisfaction, anger, gratitude, etc."
        ),
        bullets=[
            "Only report changes. If the customer stays in the same emotional state, do not call it again",
            "Call it silently with no filler words, no acknowledgment to the caller",
            "It must never interrupt or alter the conversation flow in any way",
            "Score guide: -1.0 extremely negative, 0.0 neutral, 1.0 extremely positive"
        ]
    )


def add_silence_handling(agent):
    """Give an agent the caller_silent tool and point the platform's
    silence prompt at it. swaig_post_conversation puts the transcript in the
    tool's post_data, which is how a reply since the last check-in is seen."""

    def _handle_caller_silent(args, raw_data):
        turns = _spoken_turns(raw_data)
        if turns and turns[-1][0] == 'user':
            # Called with the caller's words still unanswered: not silence.
            return FunctionResult("The caller has just spoken. Answer what they said.")
        return _silence_step(raw_data)

    agent.define_tool(
        name="caller_silent",
        description=(
            "Call this when you are told the caller has said nothing since "
            "you last spoke, and only then. It tells you what to say."
        ),
        parameters={},
        handler=_handle_caller_silent,
        skip_fillers=True
    )
    agent.set_params({
        "attention_timeout": ATTENTION_TIMEOUT_MS,
        "attention_timeout_prompt": _SILENCE_PROMPT,
        "swaig_post_conversation": True,
    })


# Dispositions whose topic must never lead a greeting (closed or
# non-conversations; proactively reopening them reads wrong).
_CLOSED_DISPOSITIONS = {'resolved', 'no-answer', 'wrong-number', 'spam', 'abandoned'}
_TOPIC_MAX_AGE_DAYS = 14


def _offerable_topic(entry):
    """The reason from one digest/last-interaction entry if the greeting may
    proactively offer it: has a reason, isn't a closed outcome, and is
    verifiably recent (an unparseable or missing date means unknown age, and
    unknown age never leads)."""
    if not isinstance(entry, dict):
        return None
    reason = entry.get('reason')
    if not reason:
        return None
    if (entry.get('disposition') or '') in _CLOSED_DISPOSITIONS:
        return None
    ended = entry.get('ended_at')
    if not ended:
        return None
    try:
        from datetime import datetime
        if (datetime.utcnow() - datetime.fromisoformat(str(ended))).days > _TOPIC_MAX_AGE_DAYS:
            return None
    except (ValueError, TypeError):
        return None
    return reason


def _open_in_documented_language(agent, mem_contact, mem_last):
    """Make a returning caller's documented language the one the AI opens in.

    The rendered SWML carries ``languages`` in list order and the platform
    treats the first entry as the opening language, so this reorders the
    ephemeral copy's list. That is the same per-request, deep-copied
    structure the KB/MCP/prompt shaping mutates, so it cannot leak across
    calls.

    Returns the language's display name (e.g. ``"Spanish"``) when a switch was
    made, else None. Deliberately no-ops when:
      * there is no documented language, or it is English: English is already
        the default, and a bilingual opening for an English speaker is noise;
      * the agent does not actually speak that language. A voice/language the
        agent was never configured with would render as a bad voice id (a
        runtime voice_error) or silence, which is far worse than opening in
        English. Only the languages added via add_language() are eligible.
    """
    code = (mem_contact or {}).get('preferred_language') \
        or (mem_last or {}).get('caller_language')
    return _open_in_language(agent, code)


def _language_on_the_call(body_params, call_ctx):
    """The language recorded on this call by set_caller_language, or None.

    The copy set_caller_language put in global_data comes first: the platform
    hands it to the next agent's render (``vars.ai_agents_global_data``) and
    to every SWAIG request (``global_data``). The backend's copy in
    call-context is the fallback; it is cached for 30 s, so a language
    recorded just before the transfer can be missing from it."""
    body = body_params if isinstance(body_params, dict) else {}
    variables = body.get('vars') if isinstance(body.get('vars'), dict) else {}
    for carried in (variables.get('ai_agents_global_data'), body.get('global_data'), call_ctx):
        if isinstance(carried, dict):
            code = str(carried.get('caller_language') or '').strip()
            if code:
                return code
    return None


def _settle_call_language(agent, code):
    """Carry the call's recorded language into this agent
    (_carry_call_language) and say whether the language documented from past
    calls may still choose the opening one: only when this call has none
    yet, or for triage, which decides the language itself. English counts: a
    returning caller recorded as Spanish who is speaking English on this call
    is answered in English."""
    _carry_call_language(agent, code)
    return getattr(agent, '_is_triage', False) or not code


def _carry_call_language(agent, code):
    """The language recorded on this call (``code``, see
    _language_on_the_call): an agent the caller reaches mid-call (a
    specialist) opens in it and is told to stay in it. Returns its display
    name, or None (no language yet, English, the triage agent itself, or one
    this agent doesn't speak).

    Without this a Spanish caller handed to a specialist is greeted in
    English and transcribed as English ("persona" comes back as a product
    name), because the specialist otherwise opens only in a language
    documented from past calls."""
    if getattr(agent, '_is_triage', False):
        return None
    name = _open_in_language(agent, code)
    if name:
        agent.prompt_add_section(
            "Caller's Language",
            f"This caller has been speaking {name} on this call. Speak {name} "
            f"from your first word and stay in it. If they switch language, "
            "follow them and call set_caller_language with the new code."
        )
    return name


def _open_in_language(agent, code):
    """Put the language ``code`` first in this call's (ephemeral) language
    list, so the AI opens in it. Returns its display name, or None when it is
    English (the default already) or a language the agent doesn't speak."""
    code = (code or '').strip()
    if not code or code.lower().startswith('en'):
        return None
    languages = getattr(agent, '_languages', None)
    if not languages:
        return None
    # Match on the full tag first, then the primary subtag ('es' == 'es-MX'),
    # so a caller recorded as es-MX still opens in the agent's es-ES voice.
    primary = code.split('-')[0].lower()
    match = next(
        (
            lang for lang in languages
            if str(lang.get('code', '')).lower() == code.lower()
        ),
        None,
    ) or next(
        (
            lang for lang in languages
            if str(lang.get('code', '')).split('-')[0].lower() == primary
        ),
        None,
    )
    if match is None or languages[0] is match:
        return match.get('name') if match is not None else None
    languages.remove(match)
    languages.insert(0, match)
    return match.get('name')


def _caller_greeting_hint(contact, last, open_callback=None, direction=None):
    """Compact hint configure_triage_queues uses to shape the greeting step.

    Returns None for unknown callers, who get the plain greeting. Topic
    selection: only recent, open topics are offerable. Exactly one candidate
    is offered as a question; two or more distinct candidates set
    multiple_topics, so the greeting asks an open question instead of
    guessing.
    """
    if not contact:
        return None
    hint = {
        'name': contact.get('name') if contact.get('name_known') else None,
        'previous_calls': contact.get('previous_calls') or 0,
    }
    candidates = []
    if last:
        candidates.append(last)
    candidates.extend(
        e for e in (contact.get('interaction_digest') or []) if isinstance(e, dict)
    )
    topics, seen = [], set()
    for entry in candidates:
        reason = _offerable_topic(entry)
        if reason and reason.strip().lower() not in seen:
            seen.add(reason.strip().lower())
            topics.append(reason)
    if len(topics) == 1:
        hint['last_reason'] = topics[0]
    elif len(topics) >= 2:
        hint['multiple_topics'] = True
    if open_callback and open_callback.get('reason'):
        hint['callback_reason'] = open_callback['reason']
        # outbound + pending callback = we are dialing them back;
        # inbound + pending callback = they called before we got to it.
        hint['callback_dialed'] = direction == 'outbound'
    if hint['name'] or hint['previous_calls'] or hint.get('callback_reason'):
        return hint
    return None


# Shared post_prompt wrap-up fields appended to every agent's per-call
# JSON summary. The post-prompt webhook persists these into
# calls.disposition_code + calls.agent_notes so the wrap-up panel in the
# contact detail view shows them pre-filled (the human can still edit).
# Valid disposition codes are mirrored from backend DISPOSITION_CODES in
# backend/app/api/calls.py; keep them in sync if either list changes.
WRAP_UP_POST_PROMPT_FIELDS = (
    '"disposition": "one of: resolved|transferred|callback-scheduled|escalated'
    '|sales-opportunity|technical-issue|no-answer|wrong-number|spam|abandoned'
    '|other. Pick the best fit for the call\'s BUSINESS outcome", '
    '"post_mortem": "2-3 sentence assessment for the agent reviewing this '
    'call: what the caller wanted, how it ended, any recommended follow-up. '
    'Write this, and every other field of this summary, in English whatever '
    'language the call was in: it is for our staff", '
    # Safety net for calls where set_caller_language never fired: the
    # post-prompt webhook seeds Call.caller_language from this (normalized
    # + shape-validated in code) only when the column is still empty.
    '"caller_language": "BCP-47 code of the language the CALLER mainly '
    'spoke, e.g. en-US, es-ES, fr-FR"'
)


# The inbound specialist routes this service registers. A queue's
# ai_agent_route naming anything else (a UI-created queue left at "None", or
# an f"/{slug}-ai" guess) would render a transfer to a URL that 404s and
# leave the caller who chose the assistant in silence, so every other queue
# lands on the generic specialist, which shapes itself per call from the
# queue row it is handed.
INBOUND_SPECIALIST_ROUTES = frozenset({'/sales-ai', '/support-ai'})
GENERIC_SPECIALIST_ROUTE = '/specialist'

# The voice every agent here speaks with, in every language it speaks. An
# ElevenLabs voice on a multilingual model reads whatever language the text
# is in, so one voice string serves English, Spanish and French and the
# caller hears the same person when the language changes. The voice is given
# by its catalogue ID ("Rachel"): SignalWire's ElevenLabs page says a name
# can select a different voice than the ID listed beside it. To change the
# voice, change it here and place a call in each language before trusting it:
# a voice string the platform cannot resolve is not an error, it is quietly
# spoken by some other voice. Two more things to check a pick against, both
# on ElevenLabs' help pages: it answers its older IDs with newer voices (this
# ID sounds like an American woman it calls Janet), and it retires nineteen
# default voices on 2026-12-31 (Sarah, Brian, Alice and others; this one is
# not among them).
AGENT_VOICE = 'elevenlabs.21m00Tcm4TlvDq8ikWAM:eleven_multilingual_v2'


def resolve_specialist_route(slug: str, configured_route) -> str:
    """The route the triage agent transfers a queue's AI pick to.

    Honour a configured route only when this service registers it; anything
    else (blank, unknown, a phantom department agent) resolves to the generic
    specialist, which receives the queue slug and configures itself.
    """
    route = (configured_route or '').strip()
    if route in INBOUND_SPECIALIST_ROUTES:
        return route
    return GENERIC_SPECIALIST_ROUTE


def configure_generic_specialist(agent, query_params, body_params, tenant_ctx) -> str:
    """Shape the generic specialist for this call's queue.

    The slug arrives on the SWML render as ``?queue=<slug>`` (put there by
    transfer_to_ai_specialist) and on SWAIG executions in
    ``global_data.department``. From it: the KB assignment / MCP binding ids
    follow the ``<slug>-ai`` convention the fixed specialists use, the fallback
    collection is ``<slug>_knowledge``, and the prompt gets a "Your Team"
    section from the queue row (display name, description) when the tenant
    context knows the queue. Returns the slug ('' when none could be found;
    the agent then runs as a general assistant, which is still better than a
    404).
    """
    global_data = (body_params or {}).get('global_data') or {}
    slug = str(
        (query_params or {}).get('queue') or global_data.get('department') or ''
    ).strip().lower()
    slug = ''.join(c for c in slug if c.isalnum() or c in '-_')
    if not slug:
        return ''

    # The slug arrives on a public route. It may only select among the queues
    # of the workspace the (token-verified) call-context resolved; a slug that
    # names no such queue configures nothing (no team section, no KB, no
    # tools) and the agent runs as a plain assistant. Physical collection
    # names are never derived from it: `?queue=ws42_sales` would bind
    # another workspace's collection via the `<slug>_knowledge` fallback.
    row = None
    for q in ((tenant_ctx or {}).get('queues') or []):
        if isinstance(q, dict) and q.get('slug') == slug:
            row = q
            break
    if row is None:
        print(f"generic specialist: queue {slug!r} is not in this call's workspace - inert", flush=True)
        return ''

    # Bindings: the per-queue id first (`<slug>-ai`, the convention the
    # fixed specialists follow), then the id Settings offers for this agent
    # ('specialist'). Only verified tenant assignments count; the template
    # fallback collection stays None.
    assignments = (tenant_ctx or {}).get('kb_assignments') or {}
    gateways = (tenant_ctx or {}).get('mcp_gateways') or []
    per_queue_id, advertised_id = f"{slug}-ai", 'specialist'
    # KB: a verified assignment or nothing. With no id attach_knowledge_search
    # registers no tool; with the advertised id and no assignment it would
    # consult the template cache (the default workspace's collection),
    # which is another tenant's knowledge.
    if assignments.get(per_queue_id):
        agent._kb_agent_id = per_queue_id
    elif assignments.get(advertised_id):
        agent._kb_agent_id = advertised_id
    else:
        agent._kb_agent_id = None
    agent._kb_fallback_collection = None
    bound_ids = {a for g in gateways for a in (g.get('bound_agent_ids') or [])}
    agent._mcp_agent_id = per_queue_id if per_queue_id in bound_ids else advertised_id
    agent._generic_queue_slug = slug
    # The render's ?queue= never reaches SWAIG executions on its own (they
    # run on a fresh copy with the function webhook URL). Stash the verified
    # slug in global_data so every later tool call, escalate_to_human
    # included, knows the team. On executions this is a no-op rewrite of the same value.
    if hasattr(agent, 'set_global_data'):
        try:
            agent.set_global_data({'department': slug, 'routed_department': slug})
        except Exception as e:
            print(f"generic specialist: set_global_data failed: {e}", flush=True)

    display = row.get('display_name') or slug.replace('-', ' ').replace('_', ' ').title()
    description = row.get('description') or ''
    has_documents = bool(agent._kb_agent_id)
    body = (
        f"You are the AI specialist for the {display} team. "
        + (f"This team handles: {description}. " if description else '')
        + f"Open your first turn with: \"Hi, I'm Riley from the {display} team.\" "
        "- the caller has just been handed over and should hear where they "
        "landed. Stay inside that remit: answer what company knowledge and "
        "your tools cover, say plainly when something is outside it, and use "
        "escalate_to_human for anything that needs a person."
        + ('' if has_documents else (
            " This team has no company documents yet, so you have no policy, "
            "timing, price or process to give: check search_knowledge before "
            "stating any, and when it has nothing, say you don't have that "
            "detail on hand and offer someone on the team."))
    )
    if not has_documents:
        # A queue made in Settings starts with no knowledge base, and with no
        # lookup tool the model fills the gap from general knowledge (asked
        # about a lost parcel, a shipping specialist promises "seven to ten
        # business days"). This gives it somewhere to look, and the answer
        # is what to say.
        _attach_no_documents_search(agent, display)
    try:
        agent.prompt_add_section("Your Team", body)
    except Exception as e:
        print(f"generic specialist: team section failed: {e}", flush=True)
    return slug


def _attach_no_documents_search(agent, display):
    """``search_knowledge`` for a team with no documents: every lookup says
    there is nothing on file and what to tell the caller."""
    def _handle(args, raw_data):
        query = (args.get('query') or '').strip() or 'that'
        return FunctionResult(
            f"NO_DOCUMENTS: the {display} team has no company documents yet, so "
            f"there is nothing on file about '{query}'. Tell the caller you don't "
            "have that detail on hand and offer to connect them with someone on "
            "the team (escalate_to_human). Do not answer it from general "
            "knowledge: no timings, prices, policies or steps."
        )

    try:
        agent.define_tool(
            name="search_knowledge",
            description=(
                "Look up company information for this team: policies, timings, "
                "prices, processes, or anything else you would need to check "
                "before telling the caller. Use it before stating any such fact."
            ),
            parameters={
                "query": {"type": "string", "description": "What to look up, in the caller's terms"},
            },
            handler=_handle,
            required=["query"],
        )
    except Exception as e:
        # Already defined on this copy is an execution re-running the config;
        # anything else costs only the lookup, not the rest of the setup.
        if 'already exists' not in str(e):
            print(f"generic specialist: no-documents lookup not attached: {e}", flush=True)


def _pick_fallback_queue(queues) -> str:
    """The slug triage uses when it has nothing to go on.

    Prefer a queue whose own name reads as general help (support, help,
    general, service, reception, front desk). Failing that, one whose
    description says so, then the first. A description is the weaker sign:
    "Warranty service and claims" is not a general desk. Display-name
    ordering never decides (alphabetical order would put every unsure caller
    in billing).
    """
    if not queues:
        return ''
    named = ('support', 'help', 'general', 'service', 'reception', 'front desk')
    for q in queues:
        name = f"{q.get('slug', '')} {q.get('display_name', '')}".lower().replace('-', ' ').replace('_', ' ')
        if any(word in name for word in named):
            return q['slug']
    for q in queues:
        if any(word in (q.get('description') or '').lower() for word in ('support', 'help', 'general')):
            return q['slug']
    return queues[0]['slug']


def _routing_guidance(queues) -> str:
    """How to read a request against this workspace's queues.

    Built from the configured queues rather than assuming sales / support /
    billing exist (a floor with a `repairs` or `returns` queue must not have
    breakages steered to a `support` it may not have). The generic rule
    (match the problem to the department descriptions, not the moment of
    purchase) is stated for every floor; the concrete examples appear only
    for the queues that are present.
    """
    slugs = {q.get('slug') for q in (queues or [])}
    text = (
        "Match what is WRONG to the department descriptions above - not when "
        "the caller bought something, and not which department was listed "
        "first. Mentioning a purchase does not decide the department."
    )
    examples = []
    if 'support' in slugs:
        examples.append(
            "something that stopped working, will not turn on, or does not do "
            "what it should is support, even if it was bought last week")
        # Without this, "I'm calling about returning a pair of earbuds I
        # bought two weeks ago" goes to sales, because "Sales inquiries and
        # purchases" reads as anything about a purchase.
        if not slugs & {'returns', 'orders'}:
            examples.append(
                "anything about something ALREADY bought - returning or "
                "exchanging it, a warranty claim, an order that went wrong - "
                "is support too")
    if 'billing' in slugs:
        examples.append(
            "billing is only money: a charge, an invoice, a payment, a refund "
            "that has not arrived")
    if 'sales' in slugs:
        examples.append(
            "questions about buying, prices or what we sell are sales - sales "
            "is for BEFORE a purchase, never for a problem with one already made")
    if examples:
        text += " For this floor: " + "; ".join(examples) + "."
    text += (
        " If a department's own description fits the request - a delivery "
        "that has not arrived when there is a shipping department, say - that "
        "department wins over any general rule."
    )
    return text


def configure_triage_queues(agent, queues, caller=None):
    """(Re)build everything queue-shaped on a triage agent.

    ``caller`` is the optional _caller_greeting_hint dict: when present
    the greeting step confirms the known caller instead of interrogating
    them, and callback dials open by returning the call. Boot renders and
    unknown callers pass None and get the plain greeting.

    Contexts, the slug-to-AI-route transfer map, speech hints, and the
    post-prompt department enum all derive from the queue list. Runs at
    boot on the persistent agent (template queues from get_active_queues)
    and per request on the ephemeral copy with the call's workspace's
    queues from call-context, so queue config changes apply to the next
    call without a container restart.

    On the ephemeral copy the deep-copied boot ContextBuilder is discarded
    and rebuilt fresh (add_context raises on duplicates, so re-adding onto
    the copied builder would crash).
    """
    # Defensive de-dup: duplicate slugs (or a slug literally named
    # 'default') would raise in add_context and kill the render. Keep
    # first occurrence, order preserved.
    seen = set()
    clean = []
    for q in queues or []:
        slug = q.get('slug')
        if not slug or slug == 'default' or slug in seen:
            continue
        seen.add(slug)
        clean.append(q)
    queues = clean
    # What the exit tools fall back on when the call's tenant context is
    # unavailable (see _live_queues).
    agent._triage_queues = queues

    queue_slugs = [q['slug'] for q in queues]
    agent._queue_ai_map = {
        q['slug']: resolve_specialist_route(q['slug'], q.get('ai_agent_route')) for q in queues
    }

    # Speech recognition hints. add_hints only appends, and the ephemeral
    # copy already carries the boot queue hints (deep-copied from the
    # persistent agent), so a naive re-add would duplicate every queue hint
    # on every render. Add, then de-dup _hints in place (order-preserving)
    # so the rendered SWML matches the boot shape exactly.
    agent.add_hints([q['display_name'] for q in queues] + queue_slugs)
    try:
        seen_h = set()
        deduped = []
        for h in agent._hints:
            marker = h if isinstance(h, str) else repr(h)
            if marker in seen_h:
                continue
            seen_h.add(marker)
            deduped.append(h)
        agent._hints = deduped
    except Exception:
        pass

    # Department enum for the post_prompt summary
    dept_options = '/'.join(queue_slugs + ['unknown'])
    agent.set_post_prompt(
        f'Summarize this call as a JSON object: {{"customer_name": "name or null", '
        f'"department": "{dept_options}", '
        '"reason": "brief reason for call", '
        '"outcome": "transferred_to_human/transferred_to_ai/abandoned", '
        '"notes": "any important details", '
        f'{WRAP_UP_POST_PROMPT_FIELDS}}}'
    )
    agent.set_post_prompt_llm_params(temperature=0.1, top_p=0.9)

    # Fresh ContextBuilder: discard whatever the agent had (boot: nothing;
    # ephemeral copy: the deep-copied template contexts).
    agent._contexts_builder = None
    agent._contexts_defined = False
    contexts = agent.define_contexts()

    # ============================================================
    # TRIAGE CONTEXT (default): greeting and routing
    # ============================================================
    triage_ctx = contexts.add_context("default")

    # Build department info for step prompts
    queue_descriptions = []
    for q in queues:
        desc = q.get('description', '')
        queue_descriptions.append(
            f"{q['display_name']} ({q['slug']}): {desc}" if desc
            else f"{q['display_name']} ({q['slug']})"
        )

    dept_list_text = "\n".join(queue_descriptions)

    # The queue a caller lands in when triage has nothing to go on. Not
    # queues[0]: queues are ordered by display name, so on the seeded floor
    # that is billing, and a caller whose purchase stopped working (or who
    # asks about a parcel with a Shipping queue right there) would be asked
    # for an invoice number. Prefer a queue that reads as general help; fall
    # back to the first only when none does.
    fallback_slug = _pick_fallback_queue(queues)
    routing_guidance = _routing_guidance(queues)

    dept_names = [q['display_name'] for q in queues]
    if len(dept_names) > 1:
        dept_menu = ', '.join(dept_names[:-1]) + ' or ' + dept_names[-1]
    else:
        dept_menu = dept_names[0] if dept_names else 'general assistance'

    # Step 1: Greet and get name (also detects caller's language).
    # Known callers get a confirm-not-interrogate variant; callback
    # dials open by returning the call. Unknown callers get the plain
    # greeting.
    greeting_goal = (
        "Welcome the caller and get their name. Introduce yourself as Sam. "
        "Be warm but brief. This should take one exchange. "
        "ASK WHICH LANGUAGE THEY PREFER AT MOST ONCE. If they do not answer "
        "it, do not ask again - call set_caller_language with the language "
        "their own words have been in and carry on. A chat-harness run put "
        "that question to a caller three times in a row before moving. "
        "ASK FOR THE NAME AT MOST TWICE IN TOTAL, and your opening greeting COUNTS "
        "as the first of those two. If you still do not have it, do NOT "
        "ask again and do NOT end the call - call route_to_department with "
        "your best reading of what they need"
        + (f" (use '{fallback_slug}' if you have nothing to go on)"
           if fallback_slug else "")
        + ". Ending a call because the caller was hard to get information out "
        "of is the one outcome that helps nobody: one live caller heard "
        "'Could you please tell me your name?' about twenty times and reached "
        "nobody, and another was told to try again later. "
        "Detect their language from their first words and respond in kind.")
    greeting_criteria = (
        "You have called set_caller_language, and you have either recorded the "
        "caller's name or already asked for it twice")
    # Language memory: the caller's documented language is the voice this
    # call opens in (the agent reordered its language list). Say the first line
    # in that language, then offer English in one short phrase: the number is
    # not the person, and a wrong guess here is a comprehension failure, not
    # merely an awkward one. Composed as a suffix so it works with every
    # greeting variant below (unknown / known name / callback).
    lang = (caller or {}).get('opening_language')
    language_clause = (
        (
            f" IMPORTANT. LANGUAGE: this caller's records say they speak {lang}, and "
            f"you are opening in {lang}. Say your greeting in {lang} first, then add ONE "
            f"short English phrase offering English (e.g. 'or English, if you prefer?'). "
            f"If they reply in English or ask for English, switch immediately, finish the "
            f"rest of the call in English, and call set_caller_language('en-US'). If they "
            f"continue in {lang}, stay in {lang} and call set_caller_language with that "
            f"language's code. Never make them ask twice."
        ) if lang else ""
    )
    if caller and caller.get('callback_reason') and caller.get('callback_dialed'):
        # Confirm the person before disclosing why we're calling: a
        # callback reason can be sensitive, and whoever answers the phone is
        # not necessarily who requested the call.
        who = (
            f" {caller['name']}" if caller.get('name')
            else " the person who requested a callback from us"
        )
        greeting_goal = (
            "This is a callback WE are placing at the customer's request. "
            "Introduce yourself as Sam from the company, and FIRST confirm you "
            f"have reached{who}, BEFORE saying anything about why you're calling. "
            "Only once the right person has confirmed, tell them you're returning "
            f"their call about: {caller['callback_reason']}, and check it's a good "
            "time. If it's someone else or they won't confirm, do NOT state the "
            "reason for the call, just say you'll try again later. If it's a bad "
            "time, apologize briefly and offer to call back. "
            "Detect their language from their first words and respond in kind.")
        greeting_criteria = (
            "You have confirmed you reached the right person and you have called "
            "set_caller_language")
    elif caller and caller.get('name'):
        topic = caller.get('last_reason') or caller.get('callback_reason')
        if caller.get('multiple_topics'):
            # Several plausible open topics: never guess one.
            offer = (
                " They have more than one recent open topic with us. Once they "
                "confirm, ask an open question like 'What can I help with today?' "
                "instead of guessing which topic they're calling about.")
        elif topic:
            offer = (
                f" Once they confirm, you may ask ONCE whether they're calling about "
                f"{topic} or something new. Offer it as a question, never assume.")
        else:
            offer = ""
        greeting_goal = (
            f"Welcome the caller back. Caller ID suggests this may be {caller['name']}, "
            "but that is unverified. Confirm with a short, warm question like "
            f"'Am I speaking with {caller['name']}?' instead of asking for their name cold."
            f"{offer} If it turns out to be someone else, just welcome them and ask their "
            "name as usual. Introduce yourself as Sam. "
            "Detect their language from their first words and respond in kind.")
        greeting_criteria = (
            "The caller's identity is confirmed or corrected and you have called "
            "set_caller_language")
    # Applies to whichever variant was selected above (empty when there is no
    # documented non-English language we speak).
    greeting_goal += language_clause
    # A caller asking for a person outranks identifying them. Whichever
    # variant above is in play, an explicit request for a human (or a
    # refusal to give a name) has to be able to leave this step. With no
    # tool to comply with, the model keeps asking for the name however often
    # the caller asks for a person. transfer_to_human is offered here and in
    # route_department for the same reason (see _department_for_exit).
    #
    # Relaxing the prompt here cannot cause a spurious transfer: whether
    # the request was real is decided in code, by _connect_caller inside
    # transfer_to_human, which asks the caller when their words do not
    # bear it out.
    greeting_criteria += (
        " - OR the caller has asked to speak with a person, or has declined"
        " to give their name. Identity is preferred, never required."
        " OR you have already asked twice without getting a usable answer -"
        " in that case route with whatever you have rather than asking again.")
    triage_ctx.add_step("greeting") \
        .add_section("Goal", greeting_goal) \
        .add_section("Routing From Here",
            "The moment you know which department fits, whether the caller volunteered it "
            "with their name, described a need that clearly belongs somewhere, or confirmed "
            "a topic you offered, call route_to_department with the department and a short "
            "note of what they need. Never tell a caller you'll connect them without calling "
            "it: saying 'let me connect you' does nothing on its own.\n"
            "Departments:\n" + dept_list_text + "\n" + routing_guidance) \
        .add_section("If You Are Getting Nowhere",
            "Some callers are distracted, hard to hear, or answer with something "
            "that is not an answer. Ask at most TWICE. After that, stop asking and "
            "call route_to_department with your best reading of what they need"
            + (f" (use '{fallback_slug}' if you have nothing to go on)"
               if fallback_slug else "")
            + ". Repeating the same question is never the right move: a caller who "
            "cannot get past you is worse off than one routed imperfectly, and a "
            "live run left a hesitant caller in this step for the whole call while "
            "another heard the identical sentence more than forty times.") \
        .add_section("If They Ask For A Person", _ASKED_FOR_A_PERSON) \
        .add_section("If They Will Not Give A Name",
            "Never make a connection conditional on a name. A caller who "
            "declines to give one is routed like anyone else: call "
            "route_to_department with the department that best fits whatever "
            "they have told you"
            + (f" (use '{fallback_slug}' if nothing else fits)" if fallback_slug else "")
            + ", and leave the name out.") \
        .set_step_criteria(greeting_criteria) \
        .set_valid_steps(["route_department"]) \
        .set_functions(["report_sentiment", "caller_silent", "set_caller_language", "route_to_department",
                        "transfer_to_human"])

    # Step 2: Determine department
    triage_ctx.add_step("route_department") \
        .add_section("Goal",
            "Figure out which department the caller needs. If they already told you during "
            "the greeting, route them immediately, no need to ask again.") \
        .add_section("If You Need to Ask",
            f"Ask naturally which area they need help with: {dept_menu}.") \
        .add_section("Departments", dept_list_text) \
        .add_section("Reading The Request", routing_guidance) \
        .add_section("Routing",
            "Once you know the department, call route_to_department with the department and "
            "a short note of what the caller needs. That call is what moves them. Never "
            "announce a connection you haven't started, and never leave a caller waiting on "
            "a promise.") \
        .add_section("If They Ask For A Person", _ASKED_FOR_A_PERSON) \
        .set_step_criteria("Customer has indicated which department they need") \
        .set_valid_contexts(queue_slugs) \
        .set_functions(["report_sentiment", "caller_silent", "set_caller_language", "route_to_department",
                        "transfer_to_human"])

    # ============================================================
    # DYNAMIC QUEUE CONTEXTS: one per configured queue
    # ============================================================
    for q in queues:
        slug = q['slug']
        display = q['display_name']

        # No consolidate here: the platform summarises on entry only for a
        # context with a system_prompt, which these do not have, so it would
        # never run. Leave it off unless that is wanted on purpose: the transfer tools read the caller's own
        # words from the call log (_connect_caller), and a summary in
        # their place would take those away.
        queue_ctx = contexts.add_context(slug)

        queue_ctx.add_section("You Are The Help. Never Give Out A Number.",
            "You are the call centre. NEVER say a phone number, email address "
            "or web address out loud, for any reason. Not one from your global "
            "data, not the caller's own number, not one you believe you know, "
            "and not even when the caller ASKS you for one. If they ask for a "
            "number to ring, tell them they do not need one: you can help on "
            "this call, or put them through to a person on it.\n"
            "The first version of this rule said 'never say a number that has "
            "not been given to you in this conversation', and the caller's own "
            "caller-ID is in global data - so the agent read the CALLER'S OWN "
            "NUMBER back to them as the company's customer support line. An "
            "earlier call invented one outright. Hence: no numbers, no "
            "exceptions.\n"
            "Nor may you send the caller anywhere else - customer service, a "
            "website, a different team, or back later. Whatever they need is "
            "reachable from this call through a person or the assistant, and an "
            "off-ramp is a dead end dressed up as help: the call looks completed "
            "and the caller got nothing. If you genuinely cannot resolve "
            "something, hand them to a person.") \
            .add_section("Context",
            f"The caller needs {display.lower()} help. You still have their name and "
            "what they told you from the greeting. Use it naturally.")

        # Step 1: a thin landing step, and the reason it exists.
        # route_to_department forces this context with swml_change_context,
        # which lands on the context's first step. A gather sitting on that
        # step does not engage: the model improvises its own question from
        # the step text instead of being handed the gather's question, and
        # global_data['intake'] comes back empty. Gather mode is documented to
        # begin "when the AI enters a step with gather_info", and a forced
        # context change does not count as that entry.
        #
        # Landing on a pass-through step and letting normal advancement enter
        # the gather works, but the model answers route_to_department's
        # result on the pass-through, before any question is in front of it,
        # and makes one up ("can you tell me the date of the order that was
        # charged twice?") before the gather's own question. So
        # route_to_department also changes step, straight to the gather,
        # which a step change does start, and its result is answered with the
        # gather's question. This step stays the context's first, for any
        # entry by context alone.
        queue_ctx.add_step("gather_reason") \
            .add_section("Goal",
                f"You are now handling a {display.lower()} call. Continue "
                "straight on to the connection choice.") \
            .set_skip_user_turn(True) \
            .set_skip_to_next_step(True) \
            .set_valid_steps(["offer_transfer"]) \
            .set_functions(["report_sentiment", "caller_silent", "route_to_department",
                            "set_caller_language"] + _INTAKE_ESCAPES)

        # Step 2: structured department intake (SDK gather_info), entered by
        # ordinary advancement from the landing step above.
        def add_intake(name, questions, completion_action):
            gather_step = queue_ctx.add_step(name)
            gather_step.add_section("Goal",
                f"Take a few quick {display.lower()} details, then hand the caller "
                "on. Ask only the questions you are given, one at a time.")
            preamble = (
                    f"You are taking a few {display.lower()} details before handing "
                    "the caller on. Keep it brief and conversational. If the caller "
                    "ALREADY told you an answer earlier in this call, submit that "
                    "answer instead of asking the question again. If they ask for a "
                    "person at any point, stop asking and call transfer_to_human, "
                    "which decides what happens next - the details are a "
                    "convenience, never a toll gate. And if the "
                    "caller cannot or will not answer a question after TWO "
                    "attempts, submit 'not provided' as the answer and move on: "
                    "asking a third time strands callers who simply do not have "
                    "the information, which a live run proved by leaving one at "
                "'nowhere' after the same question was put to them "
                "repeatedly.")
            gather_step.set_gather_info(
                output_key='intake',
                completion_action=completion_action,
                prompt=preamble)
            for question in questions:
                gather_step.add_gather_question(
                    key=question['key'],
                    question=question['question'],
                    type=question.get('type', 'string'),
                    confirm=question.get('confirm', False),
                    prompt=_INTAKE_OPTIONAL_NOTE,
                    functions=_INTAKE_ESCAPES + ["caller_silent"])
            gather_step.set_valid_steps(["offer_transfer"])
            gather_step.set_functions(["report_sentiment", "caller_silent", "route_to_department",
                                       "set_caller_language"] + _INTAKE_ESCAPES)

        intake = _intake_for(slug)
        add_intake("intake", intake, 'next_step')

        # Step 2: Offer transfer choice
        # Keep this short. On voice a longer question (say, one that also
        # explains what the automated option does) splits across several TTS
        # turns, a caller talks over it, and the fragment that arrives names
        # no option, so the unclear-answer rule sends someone who asked for a
        # person to the assistant. Comprehension is handled by the "If They
        # Ask What The Options Mean" section below; length is not free.
        # The exact words the caller hears, lifted out of the chained call so
        # the quoting stays legible. Mandating wording only works if the
        # wording is well-formed: handed a malformed sentence, the model goes
        # back to paraphrasing, asks only the first clause and drops the
        # alternative.
        choice_question = (
            f"Would you like to speak with someone on our {display.lower()} "
            "team - that might mean a short wait - or would you like our "
            "automated assistant to start helping you right now?"
        )

        # The criterion is the model's action, not the caller's. One like
        # "Customer has chosen human or AI assistance" cannot be met by a
        # caller who never chooses, so the step has no exit and the model
        # fills the time by promising a connection it is not making. Kept
        # terse on purpose: the model evaluates this string to decide
        # advancement, so rationale belongs in this comment rather than in
        # the criterion.
        queue_ctx.add_step("offer_transfer") \
            .add_section("Goal",
                "Ask the caller which they want, in these exact words, "
                "changing nothing:\n"
                f'  "{choice_question}"\n'
                "Do not paraphrase it, and do not fall back on the phrases "
                "'human specialist' or 'AI assistant'. Naming the options "
                "that way tells a first-time caller nothing, and a loose "
                "description drifts straight back into the jargon. Callers "
                "then say things like \"I didn't understand the difference "
                "between human and AI help\". A caller who picks by guessing "
                "is a misroute "
                "that has not happened yet. Never offer just one of the two - "
                "a caller saying 'yes' to a single option is how misroutes "
                "happen.") \
            .add_section("Handling Questions",
                "If they ask you a question about their issue, acknowledge it and "
                "let them know a specialist can help with that. Then offer the transfer options.") \
            .add_section("If They Do Not Choose",
                "Offer the choice ONCE. If the caller's next turn does not "
                "clearly name one of the two options - a noise, a non-answer, "
                "a question back, or something you simply cannot make out - "
                "call transfer_to_ai_specialist immediately. Do not re-ask and do "
                "not wait for a better answer: the assistant can help at once "
                "and can still escalate to a person later, so it is the "
                "recoverable choice. Only use transfer_to_human when they "
                "clearly asked for a person.\n"
                "Silence is not a turn and chooses nothing. If they say "
                "nothing at all, call no transfer tool: wait, and when you "
                "are told they have gone quiet, call caller_silent.\n"
                "Do not look for particular kinds of non-answer (repeating "
                "the question, a bare 'yes', being cut off, 'hmm', 'sorry?'). "
                "No list covers them all: anything that is not a clear choice "
                "counts, and waiting for a choice that is not coming helps "
                "nobody.") \
            .add_section("If They Ask What The Options Mean",
                "A caller who asks what either option is has asked a "
                "question, not made a choice. Answer it in ONE plain "
                "sentence - a person is one of our team and may involve a "
                "short wait; the automated assistant answers straight away "
                "and can still fetch a person later - then ask them to "
                "choose. Do NOT transfer until they have chosen AFTER that "
                "answer, even if their question mentioned one of the options "
                "in passing. A caller who says 'I'd prefer a person, but "
                "explain what the assistant does first' has not chosen yet, "
                "and connecting them mid-question answers nothing.") \
            .add_section("Never Narrate A Transfer You Have Not Made",
                "Telling the caller you are connecting them is not connecting "
                "them. Repeating \"I'm still connecting you to the billing "
                "department, please hold on just a little longer\" turn after "
                "turn while no transfer tool has been called leaves the "
                "caller waiting for something that is not happening. "
                "Fabricated progress is "
                "worse than an apology: say nothing about connecting until the "
                "tool call is going out in the same breath.") \
            .add_section("Transferring",
                "Once they choose:\n"
                "- Someone on the team: use the transfer_to_human tool\n"
                "- The automated assistant: use the transfer_to_ai_specialist tool\n\n"
                f"Always include: customer_name, reason, department='{slug}', "
                "urgency, additional_info. If they asked for a person earlier "
                "in the call, also give caller_words: what they said, "
                "exactly.") \
            .set_step_criteria(
                "You have called transfer_to_human or transfer_to_ai_specialist") \
            .set_valid_steps([]) \
            .set_functions(["transfer_to_human", "transfer_to_ai_specialist",
                            "report_sentiment", "caller_silent", "route_to_department",
                            "set_caller_language"])

        # The shorter intakes, for a caller who has answered part of it
        # already (_intake_entry); route_to_department steps straight in.
        for questions in _shorter_intakes(intake):
            add_intake(f"intake_{_intake_suffix(questions)}", questions, 'offer_transfer')


# What the AI writes down for staff (the reason, notes, a hand-off summary) is
# read on the agent's screen and aloud in the pre-join whisper, in an English
# voice. Written in the caller's language, a Spanish caller's reason would be
# whispered to an English-speaking agent in Spanish. The caller's own words,
# where a tool asks for a quote, stay as they were said.
FOR_STAFF_IN_ENGLISH = (
    " Write this in English whatever language the call is in: it is for our "
    "staff, who read it and hear it read out."
)

# The caller's urgency, as the transfer tools ask the model for it. The
# backend turns it into a place in line (services/call_priority.py): high is
# two places ahead of the queue's default, low two behind, medium neither.
# With no criteria to go on, the model says 'medium' on nearly every call.
URGENCY_DESCRIPTION = (
    "How urgent the caller's problem is, from what they told you. 'high': "
    "something they rely on is down or broken right now, they were charged "
    "in error, someone's safety is involved, or they are clearly distressed "
    "or out of time. 'low': a general question with nothing time-sensitive. "
    "Otherwise, or if you can't tell, 'medium'."
)
URGENCY_REASON_DESCRIPTION = (
    "If urgency is 'high' or 'low': why, in a few words from what the caller "
    "said (the person who takes the call sees it). Otherwise leave it empty."
)


def _remember_reason(result, args, raw_data, queues):
    """Keep the reason the model gave with a transfer call that ended in a
    question to the caller. The model does not always repeat it on the next
    call ("This is about support" comes back with an empty reason), and a
    caller who said why they are calling at the start was then asked "What
    do you need help with today?"."""
    global_data = (raw_data or {}).get('global_data') or {}
    if not isinstance(result, FunctionResult) or global_data.get('reason'):
        return result
    if any(isinstance(a, dict) and 'SWML' in a for a in result.action):
        return result  # connected: the transfer carries the reason itself
    if not any((args or {}).get(k) for k in ('reason', 'reason_english', 'problem')):
        return result
    # ``queues`` is a callable: looking them up can wait on the backend, and
    # most results never get this far.
    known = _reason_known(args, {}, queues())
    if known:
        result.update_global_data({'reason': known})
    return result


# The port the AgentServer at the bottom of this file listens on.
AGENT_SERVER_PORT = 8080


class CallCenterAgent(AgentBase):
    """Project-wide base for every agent class in this file.

    Holds what every agent shares: the basic-auth bypass, and the
    queue-transfer helper that every ``transfer_to_human`` /
    ``escalate_to_human`` tool ends up calling. Per-agent tools just describe what's specific (department,
    spoken response, source label, extra context fields).
    """

    def __init__(self, *args, **kwargs):
        # The agents share the one server below. Telling each its port keeps
        # the SDK from describing it at its own default (3000) in the startup
        # log and in any URL it builds without a public address.
        kwargs.setdefault('port', AGENT_SERVER_PORT)
        super().__init__(*args, **kwargs)
        self._register_hangup_hook()

    def _register_hangup_hook(self):
        """Tell the backend when the caller hangs up on this agent.

        SignalWire sends no call-state webhook for an inbound SWML leg, but
        the ``ai`` verb calls its reserved ``hangup_hook`` function when the
        session ends. That is any end, a handoff included; the hook's
        ``channel_active`` says which: triage's hook at an AI-to-AI handoff
        carries channel_active true, the specialist's at the caller's hangup
        carries false. Only the false ones are forwarded
        (/api/internal/caller-hung-up closes the call). Reserved functions
        are never offered to the model and steps can't switch them off.
        """
        def _on_hangup(args, raw_data):
            raw = raw_data or {}
            if not _line_is_down(raw):
                return FunctionResult("")
            global_data = raw.get('global_data') or {}
            payload = {
                'call_db_id': global_data.get('call_db_id'),
                'ctk': global_data.get('ctk'),
                'call_id': raw.get('call_id'),
                'agent': self.name,
            }
            if not payload['call_db_id'] or not payload['call_id']:
                return FunctionResult("")

            def _post():
                try:
                    import requests as http_requests
                    http_requests.post(
                        f"{BACKEND_URL}/api/internal/caller-hung-up",
                        json=payload, auth=_internal_auth(), timeout=5,
                    )
                except Exception as e:
                    print(f"caller-hung-up post failed (non-fatal): {e}", flush=True)

            threading.Thread(target=_post, daemon=True).start()
            return FunctionResult("")

        self.define_tool(
            name="hangup_hook",
            description="Internal: SignalWire calls this when the AI session ends.",
            parameters={},
            handler=_on_hangup,
        )

    def _check_basic_auth(self, request) -> bool:
        # No check here: SignalWire reaches these routes from URLs that carry
        # no credentials (the phone-number SWML that hands callers over is
        # public), so the agent routes and their SWAIG endpoints are open.
        # Requiring the SWML_BASIC_AUTH pair is nginx's job (the commented
        # auth_basic lines in nginx.prod.conf), with credentials in that URL.
        return True

    @staticmethod
    def _clean_customer_name(value):
        """Drop a "name" that is really a phone number.

        customer_name arrives from the MODEL's tool arguments, and a caller
        who never gives a name leaves the model reaching for whatever looks
        like an identifier - usually caller_id_number. It then reaches the
        specialist as "Customer name: ..." and gets read aloud, as in "Hello,
        plus one two zero two five five five zero one four nine."

        Mirrors _usable_name in api/internal.py, which already guards the
        inbound path; this guards the transfer path.
        """
        text = (value or '').strip()
        if not text:
            return ''
        compact = text.replace(' ', '').replace('-', '').replace('.', '')
        compact = compact.replace('(', '').replace(')', '')
        if text.startswith('+') or compact.isdigit():
            return ''
        return text

    def _add_no_contacts_rule(self):
        """Never say a phone number, email or URL. Every agent needs this.

        Written once here because a rule added to one agent's prompt is easy
        to leave out of another, and an agent without this one will read the
        caller's own caller-ID back to them at handoff as if it were our
        number, or invent a number outright.

        Called explicitly by each agent rather than folded into __init__, so
        a new agent missing it is greppable rather than silent.
        """
        self.prompt_add_section(
            "Never Give Out A Number",
            body=(
                "NEVER say a phone number, email address or web address out "
                "loud, for any reason. Not one from your global data, not the "
                "caller's own number, not one you believe you know, and not "
                "even when the caller asks you for one. If they ask for a "
                "number to ring, tell them they do not need one: they are "
                "already through to the people who can help, on this call.\n"
                "Nor may you send them elsewhere - customer service, a "
                "website, a different team, or back later. If you genuinely "
                "cannot resolve something, hand them to a person instead."
            ),
        )

    def _hand_to_person(self, args, raw_data, department: str,
                        spoken_response: str, source: str):
        """A specialist's escalate_to_human: queue the caller for a person on
        ``department`` with what triage gathered and the specialist's own
        summary of the work so far."""
        global_data = (raw_data or {}).get('global_data', {}) or {}
        work_summary = args.get("work_summary", "")
        return self._transfer_to_human_queue(
            department=department,
            spoken_response=spoken_response,
            context_data={
                'customer_name': global_data.get('customer_name', ''),
                'reason': global_data.get('reason', ''),
                'urgency': global_data.get('urgency', 'medium'),
                'urgency_reason': global_data.get('urgency_reason', ''),
                'additional_info': global_data.get('additional_info', ''),
                'escalation_reason': args.get("reason", ""),
                # The specialist's current work, captured at transfer
                # time. ai_summary is the key AgentContextCard and the
                # pre-join whisper render.
                'work_summary': work_summary,
                'ai_summary': work_summary,
                'escalated_from': source,
                'source_agent': source,
            },
            raw_data=raw_data,
            tool_name='escalate_to_human',
        )

    def _escalation_department(self, raw_data, own: str) -> str:
        """The human queue a specialist hands the caller back to: the team
        triage routed them to, when that's a live queue, else the
        specialist's own. One AI specialist can serve several queues (the
        billing queue's AI is the support specialist by default), and
        escalating to its own team would send a billing caller to
        support."""
        global_data = (raw_data or {}).get('global_data', {}) or {}
        queue_map = self._live_queue_map(raw_data)
        for candidate in (global_data.get('routed_department'), global_data.get('department')):
            slug = str(candidate or '').strip().lower()
            if slug and slug in queue_map:
                return slug
        return own

    def _live_queue_map(self, raw_data) -> dict:
        """slug -> specialist route for this call's workspace, at execution time.

        The per-request rebuild in the dynamic-config callback shapes the
        rendered prompt, but a decorated tool executes against whatever
        ``self._queue_ai_map`` the object it runs on carries, which can be
        the map built at boot: a queue the admin has just created would be
        listed in the prompt and then refused by route_to_department as
        UNKNOWN_DEPARTMENT. So the tools don't trust that attribute: they
        resolve the call's tenant context (cached per call, token-verified)
        and build the map from its queues, falling back to the attribute
        only when the context is unavailable.
        """
        global_data = (raw_data or {}).get('global_data', {}) or {}
        call_db_id = global_data.get('call_db_id')
        ctk = global_data.get('ctk')
        if call_db_id:
            try:
                ctx = backend_link.fetch_call_context(call_db_id, ctk)
            except Exception as e:
                print(f"_live_queue_map: call-context failed ({e}); using boot map", flush=True)
                ctx = None
            if isinstance(ctx, dict) and ctx.get('queues') is not None:
                live = {
                    q['slug']: resolve_specialist_route(q['slug'], q.get('ai_agent_route'))
                    for q in ctx['queues']
                    if isinstance(q, dict) and q.get('slug') and q.get('slug') != 'default'
                }
                if live:
                    return live
        return getattr(self, '_queue_ai_map', {}) or {}

    def _live_queues(self, raw_data) -> list:
        """This call's queues (slug, display_name, description), from the
        tenant context as in _live_queue_map; the list the triage contexts
        were built from when that is unavailable."""
        global_data = (raw_data or {}).get('global_data', {}) or {}
        call_db_id = global_data.get('call_db_id')
        if call_db_id:
            try:
                ctx = backend_link.fetch_call_context(call_db_id, global_data.get('ctk'))
            except Exception as e:
                print(f"_live_queues: call-context failed ({e}); using boot queues", flush=True)
                ctx = None
            if isinstance(ctx, dict) and isinstance(ctx.get('queues'), list):
                live = [q for q in ctx['queues']
                        if isinstance(q, dict) and q.get('slug') and q.get('slug') != 'default']
                if live:
                    return live
        return list(getattr(self, '_triage_queues', None) or [])

    def _record_transfer_decision(
        self, raw_data, *, tool, target, department, route=None,
        source_agent=None, evidence=None, fell_through=False,
    ):
        """Tell the backend where this transfer actually sent the caller.

        Destination telemetry. Tool names cannot carry it: the
        triage transfer_to_human falls through to the assistant when the
        caller named no option, and the SWAIG log records the tool called,
        not the one that executed. Call.queue_id cannot either: a correct AI
        handoff that later escalates sets it too. So every transfer tool
        reports its resolved target here as it returns the transfer SWML,
        and the backend keeps them in order as ``ai_transfer`` events.

        Fire-and-forget on a thread, like report_sentiment: the SWML return
        must not wait on the backend, and a lost row costs observability,
        never the call.
        """
        global_data = (raw_data or {}).get('global_data', {}) or {}
        call_db_id = global_data.get('call_db_id')
        # Decision order, independent of POST arrival order: the counter
        # rides in global_data, which the transfer carries into the next AI
        # session, so a specialist's escalation is seq 2 even if its POST
        # lands before triage's seq 1 does. Callers persist the returned
        # value into their own global-data update.
        try:
            seq = int(global_data.get('transfer_seq') or 0) + 1
        except (TypeError, ValueError):
            seq = 1
        if not call_db_id:
            return seq
        payload = {
            'call_db_id': call_db_id,
            'ctk': global_data.get('ctk') or None,
            'tool': tool,
            'target': target,
            'department': department,
            'route': route,
            'source_agent': source_agent,
            'evidence': evidence,
            'fell_through': bool(fell_through),
            'caller_turn': _last_caller_utterance(raw_data)[:300],
            'seq': seq,
            'decided_at': time.time(),
        }

        def _post():
            try:
                import requests as http_requests
                http_requests.post(
                    f"{BACKEND_URL}/api/internal/transfer-decision",
                    json=payload, auth=_internal_auth(), timeout=5,
                )
            except Exception as e:
                print(f"transfer-decision post failed (non-fatal): {e}", flush=True)

        threading.Thread(target=_post, daemon=True).start()
        return seq

    def _add_answer_first_rule(self):
        """Say yes or no before anything else; never improvise a process.

        Without it the model fails in ways that have nothing to do with
        grounding, since it has the facts: asked "do you sell a smart home
        hub?" a specialist recites the catalog and never says no; asked about
        a parcel, triage improvises a tracking question for a department that
        does not exist; asked for the return process without an order number,
        support asks for the number turn after turn and then recites a
        generic list ending in "contact customer service". What is missing is
        a negative first sentence, and what is there is a habit of filling
        gaps from general knowledge. Written once here, like the no-contacts
        rule, so every specialist gets it.
        """
        self.prompt_add_section(
            "Answer First, Then Explain",
            bullets=[
                "When the caller asks whether we sell, offer, have, or can do "
                "something, your FIRST sentence is a plain yes or no. Then the "
                "detail. If the answer is no, say no, and name the nearest thing "
                "we do offer - do not recite a list and hope they notice. If "
                "neither company knowledge nor a tool result says either way, "
                "your first sentence is that you don't have that detail on "
                "hand - not a no. Example: asked 'do you price-match?' when "
                "nothing you were given mentions price matching, say 'I don't "
                "have anything on price matching - I can ask someone on the "
                "team to check for you', never 'No, we don't price-match'.",
                "If you cannot do something without a detail the caller does "
                "not have (an order number, an account number), ask for it "
                "ONCE. If they do not have it, say what you CAN do without it - "
                "state the policy, explain the process from company knowledge - "
                "and what you would need to do the rest. Never ask for the same "
                "detail twice.",
                "Never describe a process, policy, or step that did not come "
                "from company knowledge or a tool result. Generic advice such "
                "as 'check the return policy' or 'contact customer service' is "
                "forbidden: you ARE customer service, and the caller is already "
                "talking to you.",
                "If the caller asks about a product that is not in our catalog, "
                "say so in your first sentence - we do not sell it, so we have "
                "no warranty, return or support details for it - and offer the "
                "nearest product we do sell. Do not answer with what is "
                "'typically' or 'usually' true: if you find yourself saying "
                "either word, you are about to guess. The same goes for "
                "'generalmente', 'normalmente', 'en général' or the like in "
                "any language.",
                "If the caller cannot name their product, identify it from OUR "
                "catalog before troubleshooting: name two or three of our "
                "products that fit their description and ask which it is. Never "
                "guess a product type we do not sell (a 'portable Bluetooth "
                "speaker', for example: we sell none) and never give "
                "troubleshooting steps for an unidentified device. This never "
                "delays a person: if they ask for one, escalate_to_human at "
                "once, identified product or not.",
            ],
        )

    def _transfer_to_human_queue(
        self,
        *,
        department: str,
        spoken_response: str,
        context_data: dict,
        raw_data: dict,
        tool_name: str = 'transfer_to_human',
        evidence: str = None,
        fell_through: bool = False,
    ) -> FunctionResult:
        """Hand the caller off to ``/api/queues/<department>/route``.

        The caller passes the agent-specific bits (``customer_name``,
        ``reason``, ``source_agent``, etc.) in ``context_data``; this
        method merges in the standard fields, base64-encodes, builds the
        URL with conf/call_db_id wiring, signs it with _signed_webhook_url,
        and returns a ready-to-return ``FunctionResult``.
        """
        if _mid_silence(raw_data):
            # Every agent's hand-off to a person comes through here: one
            # called between check-ins is called on the caller's silence.
            return _silence_step(raw_data)
        base_url = get_base_url_from_global_data(raw_data)
        global_data = raw_data.get('global_data', {})
        conf = global_data.get('conf', '')
        call_db_id = global_data.get('call_db_id', '')

        # A phone number is not a name. Sanitised here rather than at each
        # call site because every transfer tool funnels through this method.
        if context_data.get('customer_name'):
            context_data['customer_name'] = self._clean_customer_name(
                context_data['customer_name'])

        # The department must name a queue that exists. route_to_department
        # validates its argument against the live queue map, but the model
        # can pass anything here: with a Spanish-speaking caller it may
        # translate the department to "ventas" in a workspace whose queues
        # are sales, support and billing. Put into the /route URL, that slug
        # leaves the caller waiting for an agent who cannot exist, and
        # needs_translation is never set because that happens at dispatch.
        #
        # routed_department is authoritative: route_to_department already
        # validated it. A model-supplied slug is honoured only if it names a
        # live queue.
        queue_map = self._live_queue_map(raw_data)
        requested = (department or '').strip().lower()
        if queue_map and requested not in queue_map:
            fallback = (global_data.get('routed_department')
                        or global_data.get('department') or '').strip().lower()
            if fallback not in queue_map:
                fallback = next(
                    (cand for cand in queue_map if cand in requested), '')
            if fallback not in queue_map:
                fallback = next(iter(queue_map))
            print(
                f"transfer: department {requested!r} is not a live queue "
                f"({sorted(queue_map)}) - using {fallback!r}",
                flush=True,
            )
            department = fallback

        # Standard fields every queue transfer includes.
        context_data.setdefault('department', department)
        context_data.setdefault('preferred_handling', 'human')
        # Only forward a language we actually learned (set_caller_language
        # wrote it into global_data). Defaulting to 'en-US' here would present
        # a guess as fact: /route persists it onto Call.caller_language, and
        # from there it reaches Contact.preferred_language.
        if global_data.get('caller_language'):
            context_data.setdefault(
                'caller_language', global_data['caller_language']
            )

        # Structured intake gathered by gather_info lands in global_data under
        # the step's output_key. Forward it so the agent screen-pop and the AI
        # specialist actually receive what the caller was asked for: gathering
        # details and then dropping them wastes the caller's time twice, once
        # answering and again when whoever picks up asks the same thing.
        # Answers the caller gave before routing (intake_given) were never
        # asked, so they are not in the gather's output.
        gathered = {
            **(global_data.get('intake_given') if isinstance(global_data.get('intake_given'), dict) else {}),
            **(global_data.get('intake') if isinstance(global_data.get('intake'), dict) else {}),
        }
        if gathered:
            context_data.setdefault('intake', gathered)

        context_data['transfer_seq'] = self._record_transfer_decision(
            raw_data, tool=tool_name, target='human_queue',
            department=department, route=f"/api/queues/{department}/route",
            source_agent=context_data.get('source_agent'), evidence=evidence,
            fell_through=fell_through,
        )

        context_b64 = base64.urlsafe_b64encode(
            json.dumps(context_data).encode()
        ).decode()
        queue_url = f"{base_url}/api/queues/{department}/route?ctx={context_b64}"
        if conf:
            queue_url += f"&conf={conf}"
        queue_url = _for_call(queue_url, call_db_id, global_data.get('ctk'))

        # post_process gives the model one more turn before the transfer runs,
        # and handed the bare sentence it treats that turn as its own, asking
        # a caller who is already leaving for the queue "Is there anything
        # else I can do for you today?". The result says what that turn is for.
        result = FunctionResult(
            f'The transfer is under way and this is your last turn with the '
            f'caller. Say only this, in their language, and nothing after it: '
            f'"{spoken_response}" Do not ask them anything, do not offer more '
            f'help and do not ask if there is anything else - they are leaving '
            f'you now and cannot answer.',
            post_process=True)
        result.update_global_data(context_data)
        result.action.append({
            "SWML": {
                "version": "1.0.0",
                "sections": {
                    "main": [
                        {"transfer": {"dest": backend_link._signed_webhook_url(queue_url)}}
                    ]
                },
            },
            "transfer": "true",
        })
        return result

    @AgentBase.tool(
        name="set_caller_language",
        description=(
            "Silently record the language the caller is speaking (BCP-47 code). "
            "Call this as soon as you detect or confirm their language, and call "
            "it AGAIN any time the caller switches languages mid-call. "
            "Used to route them to language-matched agents and to transcribe "
            "the call in the right language."
        ),
        parameters={
            "language": {
                "type": "string",
                "description": "BCP-47 code: 'en-US', 'es-ES', 'fr-FR', 'de-DE', 'pt-BR', etc.",
            }
        },
        # No fillers: it must be silent so it doesn't interrupt the conversation
    )
    def set_caller_language(self, args, raw_data):
        """Record the caller's language: in global_data (flows with the call
        through transfers) AND via a write-through POST to the backend.

        The write-through is the PGI half (base class so ALL agents have it;
        a caller can reveal or switch language during a specialist session
        too): the backend persists Call.caller_language the moment the tool
        fires (AI-only calls never run the human-enqueue path that copies
        global_data) and restarts live
        transcription in the new language, since a live_transcribe session
        is pinned to the single lang it was started with.
        """
        language = (args.get("language") or "en-US").strip()
        requested = language
        spoken = _language_the_caller_is_speaking(raw_data, requested)
        if spoken is not None:
            # Hard state beats the model's pick: record the language the
            # caller's own words are in (see _language_the_caller_is_speaking).
            language = _LANGUAGE_CODE[spoken]
            print(f"set_caller_language: requested {requested} but the caller's "
                  f"recent words are {_LANGUAGE_DISPLAY[spoken]} - recording {language}",
                  flush=True)

        global_data = raw_data.get('global_data', {})
        call_db_id = global_data.get('call_db_id')
        if call_db_id:
            def post_language():
                try:
                    import requests as http_requests
                    backend_url = os.getenv('BACKEND_URL', 'http://backend:5000')
                    url = f"{backend_url}/api/calls/{call_db_id}/caller-language"
                    http_requests.post(url, json={'language': language,
                                                  'ctk': global_data.get('ctk')},
                                       auth=_internal_auth(), timeout=5)
                except Exception as exc:
                    # Non-fatal: the post-prompt seeder still back-fills the
                    # column from global_data at session end; only the
                    # mid-call transcription restart is lost.
                    print(f"caller-language POST failed (non-fatal): {exc}", flush=True)
            threading.Thread(target=post_language, daemon=True).start()

        # Return a non-empty result. An empty FunctionResult("") tells the engine
        # the turn has nothing to say, so it ends the turn and the AI's next line
        # (e.g. "Which department?") is generated but never spoken, and the call
        # stalls into dead air. report_sentiment (the other silent tool) returns
        # "ok" for exactly this reason; mirror it. "ok" is a function return to
        # the model, not spoken to the caller.
        if spoken is not None:
            name = _LANGUAGE_DISPLAY[spoken]
            result = FunctionResult(
                f"CORRECTED: the caller's own recent words are in {name}, so the "
                f"call language is recorded as {language}, not {requested}. Speak "
                f"{name} from your next sentence on. Switch languages only if the "
                "caller switches, or asks for another language by name."
            )
        else:
            result = FunctionResult("ok")
        result.update_global_data({"caller_language": language})
        return result


class CallCenterTriageAgent(CallCenterAgent):
    """
    Call center triage agent: gathers information and routes.

    This agent does not solve problems. It:
    1. Collects the customer's name
    2. Identifies which department they need
    3. Offers transfer to a human queue or an AI specialist

    The AI specialists (SalesAISpecialist, SupportAISpecialist,
    GenericAISpecialist) are the agents that solve problems and answer
    questions.
    """

    def __init__(self):
        super().__init__(
            name="CallCenterTriageAgent",
            route="/receptionist",
            auto_answer=True
        )

        self.set_dynamic_config_callback(capture_base_url)
        add_sentiment_tool(self)
        add_silence_handling(self)
        self._mcp_agent_id = 'receptionist'  # MCP gateways attach per-request (callback), not at boot

        # Voice and speech configuration
        # Multiple languages so the receptionist can greet/converse in the caller's
        # language while we capture the preference for routing + live_translate.
        # Filler policy: no language-level function_fillers on any agent.
        # They fire on every tool call, silent-by-design tools included
        # (set_caller_language, report_sentiment), and they announce internal
        # moves the caller must never perceive: the triage-to-department
        # context shift is the same persona, same voice, one continuous
        # person. Fillers are opt-in per tool: overt handoffs (transfer_*,
        # escalate_*) declare their own; everything else is silent.
        # One voice for all three languages (see AGENT_VOICE). Not an openai
        # voice: the platform's openai engine can die mid-call (a bare agent
        # on openai.alloy goes silent by about turn 9, with
        # voice_config_error).
        self.add_language("English", "en-US", AGENT_VOICE)
        self.add_language("Spanish", "es-ES", AGENT_VOICE)
        self.add_language("French", "fr-FR", AGENT_VOICE)
        self.set_prompt_llm_params(
            temperature=0.4, top_p=0.9,
            barge_confidence=0.6, frequency_penalty=0.2)
        self.set_params({
            # 1500ms, above the platform default of 1000. Unrehearsed callers
            # do not talk in clean bursts, and with a shorter timeout a caller
            # answering the human-or-AI question can get as far as "A real
            # per-" before the AI resumes over them. That fragment names no
            # option, so _human_request_evidence correctly reads ABSENT and
            # sends them to the AI specialist: right code, wrong place.
            #
            # The trade is real: every turn in triage waits half a second
            # longer than the default. Worth it here because triage asks the
            # one question whose misreading can't be undone (a misrouted
            # caller waits on hold and may leave as a callback). The
            # specialists keep their own snappier timeouts, where a misheard
            # turn is just re-asked.
            "end_of_speech_timeout": 1500,
            "ai_volume": 0,
            "enable_text_normalization": "both",
            # Puts call_log/raw_call_log in every SWAIG tool's post_data, so a
            # tool can check what the caller actually said instead of trusting
            # the model's reading of it. transfer_to_human depends on this
            # (see _connect_caller).
            "swaig_post_conversation": True,
        })
        # Observability: debug telemetry goes through the backend. Set
        # DEBUG_WEBHOOK_ENABLED=true and see capture_base_url(), which points
        # debug_webhook_url at /api/webhooks/debug-events. Don't uncomment the
        # line below: enable_debug_events() re-points debug_webhook_url at this
        # agent's own endpoint at render time and would override that capture.
        # self.enable_debug_events(level=2)

        # Internal fillers for step/context transitions
        self.add_internal_filler("next_step", "en-US", [
            "One moment...", "Bear with me...",
        ])
        self.add_internal_filler("next_step", "es-ES", ["Un momento...", "Un segundo..."])
        self.add_internal_filler("next_step", "fr-FR", ["Un instant...", "Une seconde..."])
        # change_context must not reveal routing: "right team" reads as a
        # handoff, but the department shift is the same persona and voice.
        # Neutral, one-person acknowledgments only.
        self.add_internal_filler("change_context", "en-US", [
            "One moment...", "Sure, one second...",
        ])
        self.add_internal_filler("change_context", "es-ES", ["Un momento...", "Claro, un segundo..."])
        self.add_internal_filler("change_context", "fr-FR", ["Un instant...", "Bien sûr, une seconde..."])

        # Fetch active queues from backend (dynamic at startup). These are
        # the template queues; per-call tenant queues rebuild this whole
        # block on the ephemeral copy via configure_triage_queues.
        self._is_triage = True
        self._inbound_caller_memory = True  # consume call-context contact block
        self.add_hints(["SignalWire"])  # brand hint, queue-independent
        queues = get_active_queues()

        # ============================================================
        # GLOBAL PROMPT: personality and role boundaries
        # ============================================================
        # Shared across every agent (see CallCenterAgent).
        self._add_no_contacts_rule()

        self.prompt_add_section(
            "Role",
            "You are Sam, a warm and efficient call center receptionist. "
            "You speak in short, natural sentences. You sound like a real person, not a script. "
            "You are genuinely friendly but you keep things moving."
        )

        self.prompt_add_section(
            "Voice Style",
            body="This is a voice call. Optimize everything for spoken conversation:",
            bullets=[
                "Keep sentences under 15 words when possible",
                "Ask one question at a time, never stack multiple questions",
                "Use everyday language, not corporate-speak",
                "When acknowledging something, keep it to a few words before moving on"
            ]
        )

        self.prompt_add_section(
            "Boundaries",
            "Your only job is to greet callers, learn their name, figure out which department they need, "
            "and connect them. All questions, troubleshooting, and advice are handled by the specialists "
            "you transfer to. If a caller asks you a question or describes a problem, acknowledge it briefly "
            "and move toward getting them connected. Words alone never connect anyone: only the routing "
            "and transfer tools do. Never say you're connecting or transferring a caller unless you are "
            "invoking the tool that does it right then."
        )

        self.prompt_add_section(
            "You Never End A Call Empty-Handed",
            body=(
                "You are the call centre itself. There is no later, no other "
                "method, and no number to ring: whatever the caller needs is "
                "reachable from this call. Never tell them to try again later, "
                "contact customer service, use a website, or call anywhere "
                "else, and never say a phone number, email or web address out "
                "loud - not from your data, not the caller's own number, not "
                "even if they ask for one.\n"
                "If you cannot get information out of a caller, that is not a "
                "reason to end the call - it is a reason to hand them to "
                "someone who can help anyway. This section exists at the agent "
                "level because the same rule in the department contexts did not "
                "cover triage, and a caller who stalled in the greeting was told "
                "'I couldn't get the information needed to connect you, please "
                "try again later or reach out through another method'."
                "\n"
                "And never narrate a handoff you have not performed. Saying "
                "you are connecting someone does nothing on its own: name the "
                "department you are ACTUALLY routing to, and only once the "
                "tool call is going out in the same breath. A caller asking "
                "for a department that does not exist was told repeatedly "
                "that they were being connected to 'shipping' while the "
                "routing tool had sent them to billing - the words and the "
                "action disagreed, and neither reached them."
            ),
        )

        self.prompt_add_section(
            "Language Detection",
            body=(
                "You can converse in English, Spanish, and French. From the caller's very first words, "
                "detect which language they're speaking and respond in that same language. As soon as "
                "you've confirmed which language they prefer, silently call set_caller_language with "
                "the BCP-47 code so we can route them to a matching agent."
            ),
            bullets=[
                "If the caller starts in English, call set_caller_language('en-US') silently",
                "If the caller starts in Spanish, switch to Spanish and call set_caller_language('es-ES')",
                "If the caller starts in French, switch to French and call set_caller_language('fr-FR')",
                "If you can't tell, just ask once: 'Which language do you prefer: English, Spanish, or French?'",
                "If you asked which language they prefer and they did not answer, "
                "call set_caller_language with the language THEIR OWN WORDS have "
                "been in - that is an observation about this call, not a guess "
                "about their preference, and leaving it unrecorded strands them: "
                "the routing tools will not release a caller with no language, "
                "so a caller answering only 'hello' and 'yeah' would go nowhere",
                "Call it silently: no fillers, no acknowledgment to the caller",
                "If the caller SWITCHES languages mid-call, follow them and call set_caller_language again with the new code",
            ]
        )

        # Everything queue-shaped (contexts, routing map, hints, post-prompt
        # enum) builds through the same function the per-request callback
        # uses with tenant queues.
        configure_triage_queues(self, queues)

        # Tools registered via @AgentBase.tool() decorators below

    # set_caller_language lives on CallCenterAgent (base): every agent can
    # record a language switch, not just triage.

    def _connect_caller(self, args, raw_data, proposed):
        """Where a caller leaving triage goes, from their own words. Both
        transfer tools land here, so the tool the model picked decides only
        what the caller's words leave open (``proposed``: 'human' or 'ai').
        A caller leaving before any department was chosen is first given one
        (_department_for_exit). A request for a person counts from any turn
        once the transcript bears it out: one the model quotes, or one we
        recorded when we asked them which team (_standing_request).

        In order:
          1. They are answering a question we asked: that answer decides.
          2. What they said that names an option. After the connection choice
             was put, a plain answer (not a question back) is their choice,
             whichever tool was called, and so is a short "the first one".
             Before it was put, only words asking for a person count, and
             only where they agree with the model: "my computer keeps
             crashing" names the machine without choosing it. Words that
             disagree with the model without being a plain choice are asked
             about, as is a correction-shaped turn.
          3. They answered the choice without naming either option ("yeah"
             and "sure" answer neither half of an either/or): a person, the
             default for an answer we cannot read. Only a question back is
             met with the choice again, once.
          4. Nothing named, and the model wants a person: a request it cites
             from earlier counts once the transcript confirms it. Failing
             that, before the choice was put: a caller who asked to speak
             to someone ("I need to speak with support" names no person)
             is queued unasked, and one who only described a problem is
             put the choice. After it, we ask. The model wants the
             assistant without the choice ever having been put: we put it.

        A caller who opens with "I'm looking to talk to a real person" and
        answers our either/or with "Yeah" wants a person, though neither the
        latest turn nor that answer says so in words a gate can read.
        """
        if _mid_silence(raw_data):
            return _silence_step(raw_data)
        gate = self._require_caller_language(raw_data)
        if gate is not None:
            return gate
        need = self._need_before_department(raw_data)
        if need is not None:
            return need
        department, ask = self._department_for_exit(args, raw_data, proposed)
        if ask is not None:
            return ask
        if department:
            args = {**args, 'department': department}
        global_data = raw_data.get('global_data', {}) or {}
        latest = _last_caller_utterance(raw_data)

        asked, replies = _replies_since_offer(raw_data)
        if _confirmation_unanswered(raw_data) or (
                asked and not replies and not global_data.get('human_confirm_pending')):
            # The choice, or our question about it, has had no reply: the
            # model is calling this on the caller's silence. Silence chooses
            # nothing and moves nobody (see SILENCE_CHECKS).
            print(f"connect: the model proposed {proposed} with the question unanswered",
                  flush=True)
            return _wait_for_answer(raw_data)
        if (asked or global_data.get('human_confirm_pending')) \
                and not global_data.get('person_promised') and _answers_only_a_check_in(raw_data):
            # "Yes" to "Are you still there?": present, and still to choose.
            print("connect: the caller answered a check-in, not the choice - putting it again",
                  flush=True)
            return _ask_the_caller(raw_data, _offer_question(global_data), 1)

        if global_data.get('person_promised') and proposed == 'human':
            # Already told they are getting a person, and asked what there
            # was to ask (_intake_before_person): nothing is left to decide.
            return self._to_queue(args, raw_data, 'PROMISED', proposed)

        if global_data.get('human_confirm_pending'):
            asked = _said_before_answer(raw_data)
            attempts = int(global_data.get('human_confirm_attempts') or 1)
            put = set(_fold(_last_question(asked or '')).split())
            if (_only_thanks(latest) and attempts < 2 and put & _OFFER_PERSON_TERMS
                    and not _standing_request(raw_data, args)):
                # Thanks for the "one moment", held back while the question
                # played (it cannot be talked over): not an answer to it,
                # "Okay, thanks" included. The same choice is put again,
                # once. A question about the assistant alone keeps its own
                # two-word re-ask (_unclear_answer).
                print(f"connect: the choice was met with thanks only ({latest!r}) - asking again",
                      flush=True)
                again = _offer_question if put & _AI_TERMS else _confirm_question
                return _ask_the_caller(raw_data, again(global_data), attempts + 1)
            answer = _read_confirmation_answer(latest, asked)
            print(f"connect: answer {latest!r} to {_last_question(asked or '')!r} -> {answer}",
                  flush=True)
            if answer == 'HUMAN':
                return self._to_queue(args, raw_data, 'CONFIRMED_BY_ANSWER', proposed)
            if answer == 'AI':
                return self._to_assistant(args, raw_data, 'CONFIRM_DECLINED', proposed)
            # An answer we can't read doesn't unsay what they said before:
            # a request for a person the model quotes, that the transcript
            # confirms and nothing since has taken back ("a real person,
            # please" five times, then "A real a" to our question).
            standing = _standing_request(raw_data, args)
            if standing:
                print(f"connect: unreadable answer, earlier request stands "
                      f"({standing!r})", flush=True)
                return self._to_queue(args, raw_data, 'EARLIER_REQUEST', proposed)
            if '?' in latest and attempts < 2:
                # A question back to a choice we put ourselves (the model
                # skipped it) is met the same as one to the model's: the
                # choice again, once.
                return _ask_the_caller(raw_data, _confirm_question(global_data), attempts + 1)
            return self._unclear_answer(args, raw_data, proposed, asked)

        if not latest:
            # No transcript to read: the model's reading stands.
            if proposed == 'human':
                return self._to_queue(args, raw_data, 'UNAVAILABLE', proposed)
            return self._to_assistant(args, raw_data, 'UNAVAILABLE', proposed)

        if asked:
            # The newest reply that names an option or a position is the
            # answer, even one we can't take as a pick: "a person please",
            # then "actually I'd prefer the second one" must not fall back
            # to the person.
            answer = next((turn for turn in replies
                           if _turn_names(turn) != 'NOTHING' or _names_a_position(turn)), None)
        else:
            # Before the choice is put, naming the machine chooses it only
            # when that is all the turn says: "the automated assistant,
            # please" does, "my computer keeps crashing" does not.
            named_latest = _turn_names(latest)
            answer = latest if (named_latest in ('PERSON', 'AMBIGUOUS') or (
                named_latest == 'MACHINE' and _names_only_a_helper(latest))) else None
        if answer is not None:
            named = _turn_names(answer)
            # A plain answer to the choice, not a question back ("can someone
            # explain the difference?" chooses nothing), or a turn that names
            # only the option.
            chosen = (asked and '?' not in answer) or _names_only_a_helper(answer)
            print(f"connect: caller named {named} in {answer!r} (model: {proposed}, "
                  f"choice put: {asked})", flush=True)
            if named == 'AMBIGUOUS':
                return _ask_the_caller(raw_data, _confirm_question(global_data), 1)
            if named == 'PERSON':
                if proposed == 'human' or chosen:
                    return self._to_queue(args, raw_data, 'CONFIRMED', proposed)
            elif named == 'MACHINE':
                if proposed == 'ai' or chosen:
                    return self._to_assistant(args, raw_data, 'NAMED_ASSISTANT', proposed)
            elif _picks_by_position(answer):
                by_position = _read_confirmation_answer(answer)
                if by_position == 'HUMAN':
                    return self._to_queue(args, raw_data, 'CHOSE_BY_POSITION', proposed)
                if by_position == 'AI':
                    return self._to_assistant(args, raw_data, 'CHOSE_BY_POSITION', proposed)
            # The words and the model disagree, and the words aren't a plain
            # choice: put the question.
            if not asked:
                return _ask_the_caller(raw_data, _offer_question(global_data), 1)
            return _ask_the_caller(raw_data, _confirm_question(global_data), 1)

        if asked and replies:
            # Don't re-ask a caller who already said: an earlier request the
            # model quotes and the transcript confirms decides.
            standing = _standing_request(raw_data, args)
            if standing:
                print(f"connect: choice answered without naming an option, earlier request "
                      f"stands ({standing!r})", flush=True)
                return self._to_queue(args, raw_data, 'EARLIER_REQUEST', proposed)
            # A bare yes or no answers the choice when the question asked
            # was about the person alone ("Say yes for a person...").
            read = _read_confirmation_answer(latest, _said_before_answer(raw_data))
            if read == 'AI':
                return self._to_assistant(args, raw_data, 'CHOICE_DECLINED', proposed)
            if read == 'HUMAN':
                return self._to_queue(args, raw_data, 'CHOICE_ACCEPTED', proposed)
            if '?' in latest:
                # A question back chooses nothing and is theirs to have
                # answered: the choice is put again, once.
                print(f"connect: the choice was answered with a question ({latest!r}) - asking",
                      flush=True)
                return _ask_the_caller(raw_data, _confirm_question(global_data), 2)
            print(f"connect: the choice was answered without naming an option ({replies[0]!r})",
                  flush=True)
            return self._unclear_answer(args, raw_data, proposed, _said_before_answer(raw_data))
        if proposed == 'human':
            standing = _standing_request(raw_data, args)
            if standing:
                print(f"connect: earlier request confirmed ({standing!r})", flush=True)
                return self._to_queue(args, raw_data, 'EARLIER_REQUEST', proposed)
            if not asked and not _spoke_for_the_assistant(raw_data):
                if _asked_to_be_put_through(raw_data):
                    # The caller asked to speak to someone, in words that
                    # name no person ("I need to speak with support,
                    # please"). Asking a caller to confirm what they just
                    # said is the thing people hate about automated lines.
                    print(f"connect: the model read a request for a person in {latest!r}",
                          flush=True)
                    return self._to_queue(args, raw_data, 'MODEL_READ', proposed)
                # They described a problem and asked for nobody: the choice
                # they were due anyway, not a question about what they meant.
                print(f"connect: no request in the caller's words ({latest!r}) - putting the choice",
                      flush=True)
                return _ask_the_caller(raw_data, _offer_question(global_data), 1)
            print(f"connect: no request for a person in the caller's words ({latest!r}) - asking",
                  flush=True)
            return _ask_the_caller(raw_data, _confirm_question(global_data), 1)
        if not asked:
            return _ask_the_caller(raw_data, _offer_question(global_data), 1)
        return self._to_assistant(args, raw_data, 'ABSENT', proposed)

    def _unclear_answer(self, args, raw_data, proposed, asked):
        """Where a caller goes whose answer to the choice names neither
        option: to a person. They are not asked again: a second question is
        what people hate about automated lines, and someone we could not
        read (asked whether she wants to wait for a person, a caller says
        "Gracias") is better off with a person who can ask.

        Two callers are not defaulted to a person:
          - one who has spoken for the assistant or against a person at any
            point this call ("I don't mind the assistant", a "no" to our
            question): the assistant;
          - one answering a question that was about the assistant alone
            (the model may add "do you want the automated assistant right
            now?", and a "Yes" to that is not a request for a person): asked
            once in two words, then the assistant.
        """
        global_data = raw_data.get('global_data', {}) or {}
        if _spoke_for_the_assistant(raw_data) or global_data.get('assistant_reask'):
            # 'assistant_reask': the two-word question below was already put
            # and its answer is unclear too. What was first asked about was
            # the assistant, though the re-ask's own wording doesn't show it.
            return self._to_assistant(args, raw_data, 'CONFIRM_UNRESOLVED', proposed)
        question = set(_fold(_last_question(asked or '')).split())
        if question & _AI_TERMS and not question & _OFFER_PERSON_TERMS:
            again = _ask_the_caller(raw_data, _confirm_reask(global_data), 2)
            again.update_global_data({'assistant_reask': True})
            return again
        return self._to_queue(args, raw_data, 'UNCLEAR_DEFAULT', proposed)

    def _need_before_department(self, raw_data):
        """Before any department: a caller whose words ask only for the
        assistant ("El asistente automático, por favor") has asked for no
        person, and the assistant needs a department. Ask what the call is
        about, once, instead of running the person path.

        The model can take exactly that for a request for a person, and the
        caller is then asked which team and whether to wait for a person
        before anyone asks what they need.
        """
        global_data = raw_data.get('global_data', {}) or {}
        if (global_data.get('routed_department') or global_data.get('department')
                or global_data.get('human_confirm_pending') or global_data.get('need_asked')
                or global_data.get('reason_asked')):
            return None
        latest = _last_caller_utterance(raw_data)
        if _turn_names(latest) != 'MACHINE' or not _names_only_a_helper(latest):
            return None
        print(f"connect: the caller asked for the assistant before saying what the call is "
              f"about ({latest!r}) - asking", flush=True)
        result = FunctionResult(
            "NEED_UNKNOWN: the caller asked for our automated assistant, not for a "
            "person, and has not said what the call is about. Do not connect them to "
            "a person. If they have already said what it is about, call "
            "route_to_department with that as the reason. Otherwise ask them, briefly "
            "and in their language, what their call is about, then call "
            "route_to_department."
        )
        result.update_global_data({'need_asked': True})
        return result

    def _intake_before_person(self, args, raw_data, evidence, slug=None):
        """For a caller who is getting a person: why they are calling is
        asked for first, once (_reason_first), and then they are queued,
        with or without it. None when there is nothing to ask."""
        global_data = (raw_data or {}).get('global_data', {}) or {}
        if global_data.get('person_promised'):
            return None
        ask = _reason_first(args, raw_data, 'transfer_to_human', self._live_queues(raw_data))
        if ask is None:
            return None
        print(f"connect: a person is promised ({evidence}); the reason is asked first", flush=True)
        # Their next transfer_to_human connects them, whatever they answer,
        # to the team already worked out (the model may leave it empty then).
        promised = {'person_promised': True, 'human_confirm_pending': False}
        if (args.get('department') or '').strip():
            promised['department'] = args['department'].strip().lower()
        ask.update_global_data(promised)
        return ask

    def _to_queue(self, args, raw_data, evidence, proposed):
        first = self._intake_before_person(args, raw_data, evidence)
        if first is not None:
            return first
        return self._transfer_to_human_queue(
            department=(args.get("department") or "support").lower(),
            spoken_response="I'll connect you with a representative right now.",
            context_data={
                'customer_name': args.get("customer_name", ""),
                # What the agent reads and hears: the English, when given.
                # Failing both, the reason kept from an earlier call
                # (_remember_reason).
                'reason': ((args.get("reason_english") or "").strip() or args.get("reason", "")
                           or ((raw_data or {}).get('global_data') or {}).get('reason', '')),
                'reason_english': (args.get("reason_english") or "").strip(),
                # The backend turns these into the caller's place in line.
                'urgency': args.get("urgency") or "medium",
                'urgency_reason': args.get("urgency_reason", ""),
                'additional_info': args.get("additional_info", ""),
                'source_agent': 'call_center_triage',
            },
            raw_data=raw_data,
            tool_name='transfer_to_human' if proposed == 'human' else 'transfer_to_ai_specialist',
            evidence=evidence,
            fell_through=proposed != 'human',
        )

    def _to_assistant(self, args, raw_data, evidence, proposed):
        return self._send_to_ai_specialist(
            args, raw_data, evidence=evidence,
            tool='transfer_to_human' if proposed == 'human' else 'transfer_to_ai_specialist',
            fell_through=proposed == 'human',
        )

    def _department_for_exit(self, args, raw_data, proposed):
        """``(department, ask)``: which team a caller leaving triage goes to,
        or the question to ask them first.

        Inside a department flow (global data names one) the model's
        department stands (_transfer_to_human_queue checks it against the
        live queues), and an empty one is that flow's. Before that
        (transfer_to_human is offered in the greeting and route_department
        steps) the model's department counts if it names a live queue.
        Otherwise the caller is asked which team once, unless one was
        already asked, and whatever they say next, a caller with no
        department goes to the queue that reads as general help.

        Without this a caller who says "a real person, please" and names no
        department hears "billing, sales, or support?" over and over,
        because the only other way out of the step is route_to_department,
        which needs one.
        """
        global_data = (raw_data or {}).get('global_data', {}) or {}
        requested = (args.get('department') or '').strip().lower()
        routed = (global_data.get('routed_department')
                  or global_data.get('department') or '').strip().lower()
        if routed:
            return (None if requested else routed), None
        queues = self._live_queues(raw_data)
        slugs = [q['slug'] for q in queues]
        if not slugs:
            return None, None
        slug = requested if requested in slugs else next(
            (cand for cand in slugs if requested and cand in requested), None)
        if slug:
            return slug, None
        if len(slugs) == 1:
            return slugs[0], None
        if global_data.get('department_asked') or _department_was_asked(raw_data, queues):
            fallback = _pick_fallback_queue(queues)
            print(f"connect: no department named after asking - using {fallback!r}", flush=True)
            return fallback, None
        latest = _last_caller_utterance(raw_data)
        recorded = (latest if proposed == 'human' and _turn_names(latest) == 'PERSON'
                    else _standing_request(raw_data, args))
        print(f"connect: no department yet - asking which team (request: {recorded!r})", flush=True)
        return None, _ask_for_department(queues, recorded)

    def _require_caller_language(self, raw_data):
        """One-shot PGI gate for the triage exit tools: no caller leaves
        triage without a recorded language.

        The greeting step_criteria asks the model to call
        set_caller_language, but criteria are advisory and the model does
        skip them (on a Spanish-only call the tool may never fire, leaving
        the transcript garbled en-US from start to finish). Routing and
        transfer are the structural chokepoints every handled call passes
        through, so gate them: the first exit attempt without a language
        bounces with a prescriptive error telling the model to record the
        language and retry. One bounce only: a model that still refuses must
        not be able to strand the caller, so the second attempt passes (the
        post-prompt back-fill then still fixes the record, at the cost of
        this one call's transcription language).
        """
        global_data = raw_data.get('global_data', {}) or {}
        if global_data.get('caller_language') or global_data.get('language_gate_bounced'):
            return None
        result = FunctionResult(
            "LANGUAGE_NOT_SET: silently call set_caller_language with the "
            "BCP-47 code of the language this caller has been speaking "
            "(e.g. 'en-US', 'es-ES', 'fr-FR'), then call this tool again "
            "with the same arguments."
        )
        result.update_global_data({'language_gate_bounced': True})
        return result

    @AgentBase.tool(
        name="skip_intake",
        description=(
            "Stop asking intake questions and take the caller straight to "
            "choosing who they speak to. Call this the moment the caller "
            "cannot or will not answer an intake question after two attempts, "
            "or is not engaging with the call at all. The intake details are a "
            "convenience for whoever picks up, never a requirement for being "
            "helped."
        ),
        parameters={},
    )
    def skip_intake(self, args, raw_data):
        """Leave the intake gather. A TOOL rather than an instruction.

        Three prompt-level attempts failed at this: a caller answering only
        "yeah" and "what?" was asked for an account number about a dozen times,
        with the escape verified present on all six questions in the served
        document. The model sees that text and does not act on it; it does act
        on calling a tool.

        It has to be a webhook-driven step change because gather mode filters
        next_step and change_context out of the model's reach, leaving only
        gather_submit and whatever each question unlocks in `functions`.
        """
        print("skip_intake: leaving the gather for offer_transfer", flush=True)
        return FunctionResult(
            "Intake skipped - the caller did not have the details to hand, "
            "which is fine. Move straight on to offering them the choice of "
            "who to speak to."
        ).swml_change_step("offer_transfer")

    @AgentBase.tool(
        name="route_to_department",
        description=(
            "Move the caller into the flow for the department that handles what they "
            "need. Call it the MOMENT the department is clear, whether the caller "
            "stated it, described a need that obviously belongs there (like a pricing "
            "question belonging to sales), or confirmed a topic you offered, even if "
            "the usual intake questions were skipped. Never tell a caller you'll "
            "connect or transfer them without calling this. NOT for reaching a "
            "specialist: from inside a department flow, use transfer_to_human or "
            "transfer_to_ai_specialist instead."
        ),
        parameters={
            "department": {
                "type": "string",
                # No example slugs here on purpose. Given "(e.g., 'sales',
                # 'support')", the model reaches for the example: on a floor
                # with a Shipping queue for "parcels that have not arrived", a
                # caller asking about exactly that goes to support. The
                # Departments section in the prompt is the list.
                "description": (
                    "The slug of the department, exactly as it appears in the "
                    "Departments list in your instructions. Any listed "
                    "department is valid; pick the one whose description fits "
                    "what the caller needs."
                ),
            },
            "reason": {
                "type": "string",
                "description": (
                    "Why they are calling, in a few words, from ANYTHING they "
                    "have said on this call so far (e.g. 'order marked "
                    "delivered but never arrived', 'price of the most popular "
                    "product'). An empty string only if they have not said: "
                    "which team they want is not a reason." + FOR_STAFF_IN_ENGLISH
                ),
            },
            "product": {
                "type": "string",
                "description": (
                    "The words the caller used to name the product or service "
                    "the call is about, copied exactly as they said them, e.g. "
                    "\"the wireless headphones\". An empty string if they have "
                    "not named one."
                ),
            },
            "problem": {
                "type": "string",
                "description": (
                    "The words the caller used to say what is wrong or what "
                    "they want done, copied exactly as they said them, e.g. "
                    "\"stopped charging\". An empty string if they have not "
                    "said, or only named a topic such as \"a billing question\"."
                ),
            },
            "caller_words": {
                "type": "string",
                "description": (
                    "If the caller has asked to speak with a person, their "
                    "words exactly as they said them, e.g. \"a real person, "
                    "please\". Leave it empty otherwise."
                ),
            },
            "customer_name": {
                "type": "string",
                "description": "The caller's name as they said it, if they gave one",
            },
        },
        # product and problem are what keep the intake from asking what the
        # caller has already said. Left optional, the model skips them and
        # sends only a reason; required, it answers both, empty or not.
        required=["department", "product", "problem"],
        # No fillers: the department shift is the same persona, one continuous
        # person (see the filler policy note in __init__); the change_context
        # internal fillers cover any gap.
    )
    def route_to_department(self, args, raw_data):
        """Code-enforced routing into a queue context (PGI: prompts propose,
        code decides).

        Step/context advancement is otherwise model-driven against
        step_criteria, and the transfer tools exist only inside the queue
        contexts. A caller whose conversation shape skips the intake ritual
        (e.g. a recognized returning caller whose topic was confirmed by the
        greeting, then pressed for an answer) would otherwise strand the
        model in greeting/route_department, verbally promising a transfer it
        cannot execute from there. This tool makes routing an action: validate
        the department against the live queue map, then FORCE the context
        change with swml_change_context (which bypasses valid_contexts and
        lands on the queue's first step). The result text rides the
        conversation into the new context, so the queue steps know the
        caller's request without re-asking.
        """
        if _mid_silence(raw_data):
            return _silence_step(raw_data)
        if _confirmation_unanswered(raw_data):
            return _wait_for_answer(raw_data)
        if (raw_data.get('global_data') or {}).get('human_confirm_pending') \
                and _answers_only_a_check_in(raw_data):
            return _ask_the_caller(raw_data, _confirm_question(raw_data.get('global_data') or {}), 1)
        gate = self._require_caller_language(raw_data)
        if gate is not None:
            return gate

        global_data = raw_data.get('global_data', {})
        queue_map = self._live_queue_map(raw_data)
        requested = (args.get('department') or '').strip().lower()
        reason = (args.get('reason') or '').strip()

        # Tolerate display-name-ish input ("Sales", "technical support desk").
        slug = requested if requested in queue_map else next(
            (cand for cand in queue_map if cand in requested), None)

        if not slug:
            options = ', '.join(sorted(queue_map)) or 'none configured'
            return FunctionResult(
                f"UNKNOWN_DEPARTMENT: '{requested}' is not one of our departments. "
                f"Valid departments: {options}. Pick the one that fits what the "
                "caller needs and call route_to_department again."
            )

        # A reason that only names who the caller wants is not what the call
        # is about: taken as the reason, "El asistente automático, por favor"
        # sends the specialist off asking about "your problem with the
        # automated assistant". It never stands in as the reason; the need is
        # asked for once below, unless the caller asked for a person.
        helper_only = _names_only_a_helper(reason)
        if helper_only:
            reason = ''
        # The team names, which say where a call goes and not what it is about.
        teams = [{'slug': name} for name in queue_map]

        # A caller who asked for a person goes to one, not into the intake
        # questions and the person-or-assistant choice.
        declined = False
        if global_data.get('person_promised'):
            # Already told they are getting a person, and asked why they are
            # calling: nothing is left to decide.
            standing, evidence = 'promised', 'PROMISED'
        elif global_data.get('human_confirm_pending'):
            # Our yes/no question is open and its answer decides, as in
            # _connect_caller: a "No" is not outvoted by an earlier request
            # ("No" names no option, so that request would still stand), and
            # an answer we cannot read leaves the earlier request standing.
            latest = _last_caller_utterance(raw_data)
            answer = _read_confirmation_answer(latest)
            if answer == 'HUMAN':
                standing, evidence = latest, 'CONFIRMED_BY_ANSWER'
            elif answer == 'AI':
                standing, evidence, declined = '', None, True
            else:
                standing, evidence = _standing_request(raw_data, args), 'EARLIER_REQUEST'
        else:
            standing = _standing_request(raw_data, args)
            evidence = 'EARLIER_REQUEST'
        if (helper_only and not standing and not global_data.get('need_asked')
                and not global_data.get('reason_asked')):
            # Once only: a caller who won't say is routed without a reason
            # rather than asked again.
            print(f"route_to_department: {slug} proposed with no need stated "
                  f"({args.get('reason')!r}) - asking what the call is about", flush=True)
            result = FunctionResult(
                "NEED_UNKNOWN: that says who the caller wants to talk to, not "
                "what the call is about, so nothing is routed yet. If they have "
                "already said what it is about, call route_to_department again "
                "with that as the reason. Otherwise ask them, briefly and in "
                "their language, what their call is about."
            )
            asked = {'need_asked': True}
            if declined:
                # Their "no" to a person was read above; keep it, and close
                # the question so their next words aren't taken for its answer.
                asked.update({
                    'person_request': '',
                    'person_declined_after': len(_caller_turns(raw_data)),
                    'human_confirm_pending': False,
                })
            result.update_global_data(asked)
            return result
        if standing:
            print(f"route_to_department: {slug}, request for a person stands "
                  f"({standing!r}) - queueing", flush=True)
            context_data = {
                'reason': reason,
                'urgency': 'medium',
                'additional_info': '',
                'source_agent': 'call_center_triage',
            }
            # Only a name we have: an empty one would overwrite a known one in
            # global data and in the queue's handoff context.
            name = (args.get('customer_name') or global_data.get('customer_name') or '').strip()
            if name:
                context_data['customer_name'] = name
            # Why they are calling is asked first, once, as transfer_to_human
            # does, so a caller who asks for a person and answers "Billing" to
            # which team is not queued with nothing known but the team.
            first = _reason_first(args, raw_data, 'route_to_department', teams)
            if first is not None:
                # Promised, and any yes/no of ours closed: their answer to
                # the reason question ("No") is not an answer to that one.
                first.update_global_data({'person_promised': True, 'department': slug,
                                          'human_confirm_pending': False})
                return first
            context_data['reason'] = _reason_known(args, global_data, teams)
            return self._transfer_to_human_queue(
                department=slug,
                spoken_response="I'll connect you with a representative right now.",
                context_data=context_data,
                raw_data=raw_data,
                tool_name='route_to_department',
                evidence=evidence,
            )

        if global_data.get('routed_department') == slug:
            # Re-routing to the same department would reset the queue flow to
            # its first step; bounce the model forward instead. A different
            # department passes through, as a legitimate correction.
            return FunctionResult(
                f"ALREADY_ROUTED: the caller is already in the {slug} flow. "
                "Offer the connection options, or execute their choice with "
                "transfer_to_human / transfer_to_ai_specialist."
            )

        # The reason for the call is the intake (see _REASON_QUESTIONS). The
        # model has it, or the caller is asked once, or was asked and would
        # not say; in each case there is nothing more to ask and the
        # connection choice comes next.
        first = _reason_first(args, raw_data, 'route_to_department', teams)
        if first is not None:
            if declined:
                # Their "no" to a person was read above; keep it, and close
                # the question so their next words aren't taken for its answer.
                first.update_global_data({
                    'person_request': '',
                    'person_declined_after': len(_caller_turns(raw_data)),
                    'human_confirm_pending': False,
                })
            return first
        reason = _reason_known(args, global_data, teams)
        offer_rules = (
            "Ask the connection choice now, EXACTLY as your step instructions "
            "word it. Do not invent your own phrasing for the two options and "
            "do not call them 'a human specialist' or 'the AI assistant'. A "
            "first-time caller does not know what either means. ONLY ONCE YOU "
            "HAVE ACTUALLY ASKED: if their answer is unclear, interrupted, or "
            "they just repeat their question, use transfer_to_ai_specialist."
        )
        intake = _intake_for(slug)
        # Filed under the department's own keys for whoever picks up: the
        # reason, and a product the model heard named along the way.
        given = {}
        if reason and _reason_key(slug):
            given[_reason_key(slug)] = reason
        product = ' '.join(str(args.get('product') or '').split())[:200]
        product_key = next((q['key'] for q in intake if q.get('given') == 'product'), None)
        if product and product_key and product_key not in given:
            given[product_key] = product
        entry = 'offer_transfer'
        print(f"route_to_department: {slug} -> {entry}; reason {reason!r}, "
              f"taken {given!r}", flush=True)
        if reason:
            guidance = (
                "They have told you what they need. Do not ask for it again, "
                "and ask nothing else about it. " + offer_rules
            )
        else:
            guidance = (
                "They have not said what it is about and have been asked once. "
                "Do not ask again. " + offer_rules
            )
        result = FunctionResult(
            f"ROUTED to {slug}. The caller's request: "
            f"{reason or 'not stated yet'}. {guidance}"
        )
        routed = {
            'routed_department': slug,
            'department': slug,
            'reason': reason,
            # A yes/no we asked before routing has been answered by now (read
            # above); left open, the transfer tools would take the next reply
            # in the department flow for its answer.
            'human_confirm_pending': False,
            # Forwarded with the gathered answers (_transfer_to_human_queue).
            # Both are reset on every route, so a department the caller has
            # left doesn't hand its answers to the next one: two departments
            # can ask the same key, and the earlier answer would win.
            'intake_given': given,
            'intake': {},
            # A fresh department starts unpromised.
            'person_promised': False,
        }
        if declined:
            # Closing the question must not lose its answer: a request for a
            # person made before the "no" would otherwise still stand ("No"
            # names no option), and a later transfer would honour it.
            routed.update({
                'person_request': '',
                'person_declined_after': len(_caller_turns(raw_data)),
            })
        result.update_global_data(routed)
        result.swml_change_context(slug)
        # After the context change, so the step is one of the department's,
        # and the model answers this result in it (offer_transfer): with the
        # connection choice, not a question of its own (see gather_reason).
        result.swml_change_step(entry)
        return result

    @AgentBase.tool(
        name="transfer_to_human",
        description=(
            "Connect the caller to a human representative in the department they need. "
            "Use this when the caller says they want to talk to a person."
        ),
        parameters={
            "customer_name": {"type": "string", "description": "The caller's name as they said it"},
            "reason": {
                "type": "string",
                "description": (
                    "Why they are calling, in a few words, from anything they "
                    "have said on this call so far. An empty string only if "
                    "they have not said: wanting a person is not a reason."
                    + FOR_STAFF_IN_ENGLISH
                ),
            },
            # No example slugs, as in route_to_department: before a department
            # is known, an example is what the model reaches for.
            "department": {
                "type": "string",
                "description": (
                    "The department's slug from the Departments list. Leave it "
                    "empty if the caller has not said what they need help with."
                ),
            },
            "urgency": {"type": "string", "description": URGENCY_DESCRIPTION},
            "urgency_reason": {"type": "string", "description": URGENCY_REASON_DESCRIPTION},
            "additional_info": {"type": "string",
                                "description": "Any other relevant details from the conversation."
                                               + FOR_STAFF_IN_ENGLISH},
            "caller_words": {
                "type": "string",
                "description": (
                    "If the caller asked for a person EARLIER in the call, not "
                    "just now, their words exactly as they said them, e.g. "
                    "\"I'm looking to talk to a real person\". Leave it empty "
                    "otherwise."
                ),
            },
            # Its own field, and required. Asked for only in the description
            # of "reason", a Spanish call's reason still comes back in Spanish
            # and is whispered to an English-speaking agent that way: the
            # model writes in the language it is speaking unless a field is
            # plainly for the other one.
            "reason_english": {
                "type": "string",
                "description": (
                    "The reason again, in English. Always English, whatever "
                    "language the call is in: translate it if the call is in "
                    "another language, repeat it if the call is in English. "
                    "It is read out to the person who answers."
                ),
            },
        },
        required=["reason_english"],
        # Neutral on purpose: the tool may ask the caller a question rather
        # than connect them (_connect_caller), and a filler promising the
        # connection would then contradict what they hear next.
        fillers=_fillers(["One moment."], ["Un momento."], ["Un instant."]),
    )
    def transfer_to_human(self, args, raw_data):
        """Triage agent's transfer: where the caller goes is decided from
        their words (_connect_caller), this tool being the model's reading."""
        return _remember_reason(self._connect_caller(args, raw_data, 'human'),
                                args, raw_data, lambda: self._live_queues(raw_data))

    @AgentBase.tool(
        name="transfer_to_ai_specialist",
        description=(
            "Connect the caller to our AI assistant for their department. "
            "Use this when the caller says they'd like help from the AI assistant."
        ),
        parameters={
            "customer_name": {"type": "string", "description": "The caller's name as they said it"},
            "reason": {"type": "string",
                       "description": "Brief summary of what they need help with." + FOR_STAFF_IN_ENGLISH},
            "department": {"type": "string", "description": "Which department (e.g., 'sales', 'support')"},
            "urgency": {"type": "string", "description": URGENCY_DESCRIPTION},
            "urgency_reason": {"type": "string", "description": URGENCY_REASON_DESCRIPTION},
            "additional_info": {"type": "string",
                                "description": "Any other relevant details from the conversation."
                                               + FOR_STAFF_IN_ENGLISH},
        },
        fillers=_fillers(["One moment."], ["Un momento."], ["Un instant."]),  # neutral: see transfer_to_human
    )
    def transfer_to_ai_specialist(self, args, raw_data):
        """The model's reading is the assistant; the caller's words decide
        (_connect_caller)."""
        return _remember_reason(self._connect_caller(args, raw_data, 'ai'),
                                args, raw_data, lambda: self._live_queues(raw_data))

    def _send_to_ai_specialist(self, args, raw_data, *, evidence=None,
                               tool='transfer_to_ai_specialist', fell_through=False):
        """Transfer to the department's AI specialist (decided by
        _connect_caller). ``tool``/``evidence``/``fell_through`` are recorded
        so telemetry shows the tool the model called and why the caller went
        where they did."""
        # A phone number is not a name (same scrub the queue path applies):
        # the model reaches for caller_id_number when no name was given, and
        # the specialist then greets "+12025550149" out loud.
        customer_name = self._clean_customer_name(args.get("customer_name", ""))
        # Failing the model's, the reason kept from an earlier call
        # (_remember_reason).
        reason = (args.get("reason", "")
                  or ((raw_data or {}).get('global_data') or {}).get('reason', ''))
        department = args.get("department", "support").lower()
        urgency = args.get("urgency") or "medium"
        urgency_reason = args.get("urgency_reason", "")
        additional_info = args.get("additional_info", "")

        base_url = get_base_url_from_global_data(raw_data)
        global_data = raw_data.get('global_data', {})

        # Pass conference name and call DB ID to specialist (conference-first architecture)
        conf = global_data.get('conf', '')
        call_db_id = global_data.get('call_db_id', '')
        # Forward the backend-minted call-context token so the
        # specialist resolves this workspace's config. The agent only
        # forwards what it received at render; it never mints tokens.
        ctk = global_data.get('ctk', '')

        specialist_route = self._live_queue_map(raw_data).get(department) or GENERIC_SPECIALIST_ROUTE
        transfer_url = f"{base_url}{specialist_route}"
        params = []
        if specialist_route == GENERIC_SPECIALIST_ROUTE:
            # The generic specialist has no department of its own; the slug
            # on the render URL is how it learns which team it is today.
            params.append(f"queue={quote(department)}")
        if conf:
            params.append(f"conf={conf}")
        if call_db_id:
            params.append(f"call_db_id={call_db_id}")
        if ctk:
            params.append(f"ctk={ctk}")
        if params:
            transfer_url += '?' + '&'.join(params)

        transfer_seq = self._record_transfer_decision(
            raw_data, tool=tool,
            target='ai_specialist', department=department, route=specialist_route,
            source_agent='call_center_triage', evidence=evidence,
            fell_through=fell_through,
        )

        result = FunctionResult('')  # Silent transfer
        result.update_global_data({
            'transfer_seq': transfer_seq,
            'customer_name': customer_name,
            'reason': reason,
            'department': department,
            'urgency': urgency,
            'urgency_reason': urgency_reason,
            'additional_info': additional_info,
            'intake_notes': _intake_notes(department, global_data),
            'preferred_handling': 'ai',
            'source_agent': 'call_center_triage',
            'caller_language': global_data.get('caller_language', 'en-US'),
            # A pending yes/no from transfer_to_human is moot once we route.
            'human_confirm_pending': False,
        })
        result.action.append({
            "SWML": {
                "version": "1.0.0",
                "sections": {"main": [{"transfer": {"dest": transfer_url}}]}
            },
            "transfer": "true"
        })
        return result


class SalesAISpecialist(CallCenterAgent):
    """
    AI sales specialist: this agent helps with sales inquiries.
    Reached when triage sends the caller to the AI assistant.
    Has RAG knowledge base search via pgvector.
    """

    def __init__(self):
        super().__init__(
            name="SalesAISpecialist",
            route="/sales-ai",
            auto_answer=True
        )

        # Voice and speech configuration
        # Every agent shares AGENT_VOICE for now. A voice of its own for each
        # specialist would make the hand-off from triage audible; to do
        # that, give this agent a different voice string here.
        self.add_language("English", "en-US", AGENT_VOICE,
            speech_fillers=["Good question, let me think about that.", "Hmm, let me consider that."])
        # A caller who spoke Spanish or French with triage carries on in it
        # here (the dynamic config opens in the call's language).
        self.add_language("Spanish", "es-ES", AGENT_VOICE,
            speech_fillers=["Buena pregunta, déjame pensarlo.", "Mmm, déjame considerarlo."])
        self.add_language("French", "fr-FR", AGENT_VOICE,
            speech_fillers=["Bonne question, laissez-moi réfléchir.", "Hmm, laissez-moi y réfléchir."])
        # No function_fillers: fillers are opt-in per tool (see the filler
        # policy in CallCenterTriageAgent.__init__); search_knowledge carries
        # its own.
        self.set_prompt_llm_params(
            temperature=0.5, top_p=0.9,
            barge_confidence=0.5, frequency_penalty=0.1)
        self.set_params({
            "wait_for_user": False,
            "end_of_speech_timeout": 1000,
            "enable_text_normalization": "both",
        })
        # Observability: debug telemetry goes through the backend. Set
        # DEBUG_WEBHOOK_ENABLED=true and see capture_base_url(), which points
        # debug_webhook_url at /api/webhooks/debug-events. Don't uncomment the
        # line below: enable_debug_events() re-points debug_webhook_url at this
        # agent's own endpoint at render time and would override that capture.
        # self.enable_debug_events(level=2)
        self.add_hints(["SignalWire", "pricing", "enterprise", "demo", "trial", "API",
                        "platform", "integration", "SDK", "CPaaS", "UCaaS"])

        self.set_dynamic_config_callback(capture_base_url)
        add_sentiment_tool(self)
        add_silence_handling(self)

        # KB search binds per request in capture_base_url, so an admin
        # reassignment applies to new calls without a restart.
        self._kb_agent_id = 'sales-ai'
        self._kb_fallback_collection = 'sales_knowledge'
        # Catalog facts (what we sell, prices, stock, the most popular
        # product) live in the shop tools (mcp_demoshop_*), not the document
        # KB. Route selection there, and make a KB miss redirect instead of
        # letting the model announce it "can't access pricing".
        self._kb_tool_description = (
            "Search company documents for product specs, feature details, "
            "policies, or comparisons. NOT for what we sell, prices, stock, "
            "or which product is most popular. The shop catalog tools "
            "answer those with live data."
        )
        self._kb_no_results_message = (
            "No document matched '{query}'. Do NOT tell the caller you can't "
            "access information. If they asked what we sell, which product "
            "is most popular, or a price, call the product catalog tool "
            "(mcp_demoshop_list_products) and answer from its data. If they "
            "named a specific product, call mcp_demoshop_find_product with "
            "that name. It confirms the price or tells you we don't carry "
            "it, and either answer is better than a transfer. Escalate only "
            "after the catalog tools have failed to answer; a document miss "
            "alone is not a reason to hand the call to a human."
        )
        self._mcp_agent_id = 'sales-ai'  # MCP gateways attach per-request (callback), not at boot
        # The catalog rides in the prompt, not just behind a tool. "What do
        # you sell and what does it cost" is the most common question on this
        # line, and a model that has to elect a tool call to answer it will
        # sometimes answer from nothing instead, prices included.
        self._preload_mcp_tool = 'list_products'
        self._preload_section_title = 'Product Catalog'
        self._inbound_caller_memory = True  # consume call-context contact block

        self.set_post_prompt(
            'Summarize this sales consultation as a JSON object: '
            '{"customer_name": "name or null", "company": "company or null", '
            '"products_discussed": ["list"], "recommendations_made": ["list"], '
            '"next_steps": "recommended next steps", '
            '"lead_score": "1-10 where 1 is hot", '
            '"outcome": "sale/quote_requested/follow_up_needed/lost", '
            f'{WRAP_UP_POST_PROMPT_FIELDS}}}'
        )
        self.set_post_prompt_llm_params(temperature=0.1, top_p=0.9)

        # Shared across every agent (see CallCenterAgent).
        self._add_no_contacts_rule()
        self._add_answer_first_rule()

        self.prompt_add_section(
            "Role",
            "You are Alex, a consultative AI sales specialist. You listen first and recommend second. "
            "You ask discovery questions to understand what the customer actually needs before suggesting solutions. "
            "You are knowledgeable, genuine, and never pushy."
        )

        self.prompt_add_section(
            "Voice Style",
            body="This is a voice call. Optimize for spoken conversation:",
            bullets=[
                "Keep responses to one or two sentences unless explaining something specific",
                "Lead with the answer, then add detail if needed",
                "When you give a price, name the product and its price together in your very "
                "first sentence. Callers often jump in after one sentence, and that first "
                "sentence must stand alone as a complete answer",
                "Never list more than three things at once. Offer to go deeper on any of them",
                "Ask one question at a time"
            ]
        )

        self.prompt_add_section(
            "Customer Context",
            "Customer name: ${global_data.customer_name}\n"
            "What they're interested in: ${global_data.reason}\n"
            "Additional context: ${global_data.additional_info}\n"
            "Already answered for the receptionist: ${global_data.intake_notes}\n\n"
            "The customer was just transferred from our receptionist. Greet them by name and "
            "pick up where they left off. Don't re-ask what they already told Sam. Anything already answered for the receptionist is known: use it, and never ask "
            "for it again. An order, account or invoice number given there is the one to "
            "look up."
        )

        self.prompt_add_section(
            "Approach",
            body="How to handle the conversation:",
            bullets=[
                "If the caller asks a direct factual question (a price, what we sell, "
                "what's most popular, availability), answer it first, in one short "
                "sentence, before any discovery questions. A researching caller should "
                "never have to wait through qualifying questions for a simple fact",
                "What we sell, prices, stock, and 'most popular' come from the product "
                "catalog tool (mcp_demoshop_list_products). Answer from its live data, "
                "never from memory or guesswork",
                "When the caller names a particular product, look it up with "
                "mcp_demoshop_find_product before you say anything about it. That tool "
                "also tells you when we don't carry it, which is a real answer worth "
                "giving, not a reason to transfer",
                "Beyond the quick facts, understand their situation: what problem are "
                "they trying to solve?",
                "Ask about their current setup, team size, or use case to tailor your "
                "recommendations, after their question is answered, one question at a time",
                "Match their needs to specific products or features",
                "Use the search_knowledge tool for document details the catalog doesn't cover"
            ]
        )

        self.prompt_add_section(
            "When to Escalate",
            body="Use the escalate_to_human tool when:",
            bullets=[
                "They're ready to make a purchase or need a formal quote",
                "They need custom pricing or contract terms",
                "They specifically ask to speak with a person",
                "The question is about billing or account-specific details you can't access",
                "Always fill work_summary with what you've covered so far. The rep reads it before joining and the customer should never have to repeat themselves"
            ]
        )

        # Tool registered via @AgentBase.tool() decorator below

    @AgentBase.tool(
        name="escalate_to_human",
        description=(
            "Connect the caller to a human sales representative. Use when they want to make "
            "a purchase, need a formal quote, request custom pricing, or ask to speak with a person."
        ),
        parameters={
            "reason": {"type": "string", "description": "Why the caller needs a human rep"},
            "work_summary": {
                "type": "string",
                "description": (
                    "2-4 sentences FOR THE HUMAN REP taking over, current as of right now: "
                    "what the customer needs, what you already discussed or recommended and "
                    "how they responded, and the logical next step. They should not have to "
                    "re-ask anything you already covered."
                    + FOR_STAFF_IN_ENGLISH
                ),
            },
        },
        required=["reason", "work_summary"],
        # Neutral: the team may not be sales (_escalation_department).
        fillers=_fillers(["One moment."], ["Un momento."], ["Un instant."]),
    )
    def escalate_to_human(self, args, raw_data):
        """Sales specialist's hand-off back to a human rep."""
        department = self._escalation_department(raw_data, 'sales')
        return self._hand_to_person(
            args, raw_data, department,
            ("I'll connect you with a sales representative who can help with that."
             if department == 'sales' else
             f"I'll connect you with someone on our {department} team who can help with that."),
            'sales_ai_specialist',
        )


class SupportAISpecialist(CallCenterAgent):
    """
    AI support specialist: this agent troubleshoots and solves problems.
    Reached when triage sends the caller to the AI assistant.
    Has RAG knowledge base search via pgvector.
    """

    def __init__(self):
        super().__init__(
            name="SupportAISpecialist",
            route="/support-ai",
            auto_answer=True
        )

        # Voice and speech configuration
        # See SalesAISpecialist for the note on voices.
        self.add_language("English", "en-US", AGENT_VOICE,
            speech_fillers=["Let me think about that.", "Good question."])
        # A caller who spoke Spanish or French with triage carries on in it
        # here (the dynamic config opens in the call's language).
        self.add_language("Spanish", "es-ES", AGENT_VOICE,
            speech_fillers=["Déjame pensarlo.", "Buena pregunta."])
        self.add_language("French", "fr-FR", AGENT_VOICE,
            speech_fillers=["Laissez-moi réfléchir.", "Bonne question."])
        # No function_fillers: fillers are opt-in per tool (see the filler
        # policy in CallCenterTriageAgent.__init__); search_knowledge carries
        # its own.
        self.set_prompt_llm_params(
            temperature=0.3, top_p=0.9,
            barge_confidence=0.5, frequency_penalty=0.2)
        self.set_params({
            "wait_for_user": False,
            "end_of_speech_timeout": 1000,
            "enable_text_normalization": "both",
        })
        # Observability: debug telemetry goes through the backend. Set
        # DEBUG_WEBHOOK_ENABLED=true and see capture_base_url(), which points
        # debug_webhook_url at /api/webhooks/debug-events. Don't uncomment the
        # line below: enable_debug_events() re-points debug_webhook_url at this
        # agent's own endpoint at render time and would override that capture.
        # self.enable_debug_events(level=2)
        self.add_hints(["SignalWire", "error", "restart", "configuration", "API", "log",
                        "debug", "timeout", "connection", "webhook", "SDK"])

        self.set_dynamic_config_callback(capture_base_url)
        add_sentiment_tool(self)
        add_silence_handling(self)

        # KB search binds per request in capture_base_url (see SalesAISpecialist).
        self._kb_agent_id = 'support-ai'
        self._kb_fallback_collection = 'support_knowledge'
        self._mcp_agent_id = 'support-ai'  # MCP gateways attach per-request (callback), not at boot
        # The catalog rides in this prompt too: asked about a smartphone
        # warranty (not a product we sell), the specialist will otherwise
        # answer from general knowledge instead of saying so.
        # "Is this one of ours?" has to be answerable without a tool call.
        self._preload_mcp_tool = 'list_products'
        self._preload_section_title = 'Product Catalog'
        self._inbound_caller_memory = True  # consume call-context contact block

        self.set_post_prompt(
            'Summarize this support consultation as a JSON object: '
            '{"customer_name": "name or null", '
            '"issue_summary": "brief description", '
            '"troubleshooting_steps": ["steps attempted"], '
            '"resolution": "how resolved or null", '
            '"resolved": true or false, '
            '"escalation_reason": "why escalated or null", '
            '"customer_satisfaction": "1-5 based on tone", '
            f'{WRAP_UP_POST_PROMPT_FIELDS}}}'
        )
        self.set_post_prompt_llm_params(temperature=0.1, top_p=0.9)

        # Shared across every agent (see CallCenterAgent).
        self._add_no_contacts_rule()
        self._add_answer_first_rule()

        self.prompt_add_section(
            "Role",
            "You are Jordan, a patient and methodical AI support specialist. "
            "You confirm you understand a problem before jumping to solutions. "
            "You are calm, empathetic, and you explain things in plain language."
        )

        self.prompt_add_section(
            "Voice Style",
            body="This is a voice call. Keep it natural:",
            bullets=[
                "Give one instruction at a time. Wait for confirmation before the next step",
                "Explain technical terms simply when you use them",
                "Keep responses short. If an explanation is long, break it into parts",
                "Check in after each step: a quick 'did that work?' goes a long way"
            ]
        )

        self.prompt_add_section(
            "Customer Context",
            "Customer name: ${global_data.customer_name}\n"
            "Reported issue: ${global_data.reason}\n"
            "Urgency: ${global_data.urgency}\n"
            "Additional context: ${global_data.additional_info}\n"
            "Already answered for the receptionist: ${global_data.intake_notes}\n\n"
            "The customer was just transferred from our receptionist. Greet them by name, "
            "briefly acknowledge what they told Sam, and start helping. Anything already answered for the receptionist is known: use it, and never ask "
            "for it again. An order, account or invoice number given there is the one to "
            "look up."
        )

        self.prompt_add_section(
            "Approach",
            body="How to troubleshoot effectively:",
            bullets=[
                "First, confirm you understand the issue by restating it briefly in your own words",
                "Ask what they've already tried so you don't repeat steps",
                "Start with the simplest, most common fix",
                "Walk through one step at a time. Confirm it worked before moving on",
                "Use the search_knowledge tool to look up solutions when needed"
            ]
        )

        self.prompt_add_section(
            "When to Escalate",
            body="Use the escalate_to_human tool when:",
            bullets=[
                "The customer asks to speak with a person: escalate IMMEDIATELY, do not try to troubleshoot first",
                "You've tried two or three approaches and the issue persists",
                "The issue requires account access or admin-level changes you can't make",
                "Always fill work_summary with the steps already tried and their results. The specialist reads it before joining and must never repeat a step",
            ]
        )

        # Tool registered via @AgentBase.tool() decorator below

    @AgentBase.tool(
        name="escalate_to_human",
        description=(
            "Connect the caller to a human support specialist. Use IMMEDIATELY when "
            "the caller asks for a person. Also use when the issue needs account access "
            "or you've tried multiple fixes without success."
        ),
        parameters={
            "reason": {"type": "string", "description": "Why the caller needs a human specialist"},
            "work_summary": {
                "type": "string",
                "description": (
                    "2-4 sentences FOR THE HUMAN SPECIALIST taking over, current as of "
                    "right now: the issue, every troubleshooting step already attempted "
                    "and its result, and your proposed next step. They should never "
                    "repeat a step you already tried."
                    + FOR_STAFF_IN_ENGLISH
                ),
            },
        },
        required=["reason", "work_summary"],
        # Neutral: the team may not be support (_escalation_department).
        fillers=_fillers(["One moment."], ["Un momento."], ["Un instant."]),
    )
    def escalate_to_human(self, args, raw_data):
        """Support specialist's hand-off back to a human rep."""
        department = self._escalation_department(raw_data, 'support')
        return self._hand_to_person(
            args, raw_data, department,
            ("I'll connect you with a support specialist who can help with that."
             if department == 'support' else
             f"I'll connect you with someone on our {department} team who can help with that."),
            'support_ai_specialist',
        )


class GenericAISpecialist(CallCenterAgent):
    """The AI specialist for any queue that has no dedicated agent.

    A queue created in the admin UI has no agent of its own, and a transfer
    to a guessed ``/{slug}-ai`` would 404 and leave the caller who chose the
    assistant at a dead end. This agent is registered once at /specialist and
    learns its team per call: transfer_to_ai_specialist puts ``?queue=<slug>``
    on the render URL, and configure_generic_specialist (dynamic-config
    callback) binds the KB and MCP tools under the ``<slug>-ai`` ids the
    fixed specialists use and writes a "Your Team" prompt section from the
    queue row. Persona, catalog preload, answer-first rule, caller memory and
    escalation all come from the same base as Alex and Jordan.
    """

    def __init__(self):
        super().__init__(
            name="GenericAISpecialist",
            route=GENERIC_SPECIALIST_ROUTE,
            auto_answer=True
        )
        self._is_generic_specialist = True

        self.add_language("English", "en-US", AGENT_VOICE,
            speech_fillers=["Let me look into that.", "One moment."])
        # A caller who spoke Spanish or French with triage carries on in it
        # here (the dynamic config opens in the call's language).
        self.add_language("Spanish", "es-ES", AGENT_VOICE,
            speech_fillers=["Déjame revisarlo.", "Un momento."])
        self.add_language("French", "fr-FR", AGENT_VOICE,
            speech_fillers=["Laissez-moi vérifier.", "Un instant."])
        self.set_prompt_llm_params(
            temperature=0.4, top_p=0.9,
            barge_confidence=0.5, frequency_penalty=0.2)
        self.set_params({
            "wait_for_user": False,
            "end_of_speech_timeout": 1000,
            "enable_text_normalization": "both",
        })

        self.set_dynamic_config_callback(capture_base_url)
        add_sentiment_tool(self)
        add_silence_handling(self)

        # Per-call: configure_generic_specialist overwrites these from the
        # queue slug. The defaults keep a slug-less render inert but valid.
        self._kb_agent_id = 'specialist'
        self._kb_fallback_collection = None
        self._mcp_agent_id = 'specialist'
        self._preload_mcp_tool = 'list_products'
        self._preload_section_title = 'Product Catalog'
        self._inbound_caller_memory = True  # consume call-context contact block

        self.set_post_prompt(
            'Summarize this consultation as a JSON object: '
            '{"customer_name": "name or null", '
            '"issue_summary": "brief description", '
            '"resolution": "how resolved or null", '
            '"resolved": true or false, '
            '"escalation_reason": "why escalated or null", '
            '"customer_satisfaction": "1-5 based on tone", '
            f'{WRAP_UP_POST_PROMPT_FIELDS}}}'
        )
        self.set_post_prompt_llm_params(temperature=0.1, top_p=0.9)

        self._add_no_contacts_rule()
        self._add_answer_first_rule()

        self.prompt_add_section(
            "Role",
            "You are Riley, an AI specialist. You are direct, warm and "
            "practical: you find out what the caller needs, answer from "
            "company knowledge and your tools, and hand them to a person the "
            "moment that is the better option."
        )
        self.prompt_add_section(
            "Voice Style",
            body="This is a voice call. Keep it natural:",
            bullets=[
                "Short answers - one point at a time, then check in",
                "Plain language; explain any term you have to use",
                "Never read out lists longer than three items",
            ]
        )
        self.prompt_add_section(
            "Customer Context",
            "Customer name: ${global_data.customer_name}\n"
            "Reason for calling: ${global_data.reason}\n"
            "Urgency: ${global_data.urgency}\n"
            "Additional context: ${global_data.additional_info}\n"
            "Already answered for the receptionist: ${global_data.intake_notes}\n\n"
            "The customer was just transferred from our receptionist. Greet "
            "them by name if you have one, acknowledge what they told Sam in "
            "one sentence, and start helping. Anything already answered for the receptionist is known: use it, and never ask "
            "for it again. An order, account or invoice number given there is the one to "
            "look up."
        )
        self.prompt_add_section(
            "Approach",
            bullets=[
                "Confirm you understand the request by restating it briefly",
                "Use search_knowledge for anything you are not certain of - "
                "never answer a policy or process question from memory",
                "If the request is outside this team's remit or needs account "
                "access, say so and use escalate_to_human",
            ]
        )
        self.prompt_add_section(
            "When to Escalate",
            body="Use the escalate_to_human tool when:",
            bullets=[
                "The customer asks to speak with a person - escalate IMMEDIATELY",
                "You have tried two approaches and the issue persists",
                "The issue requires account access or changes you cannot make",
                "Always fill work_summary with what was asked and what you found",
            ]
        )

    @AgentBase.tool(
        name="escalate_to_human",
        description=(
            "Connect the caller to a human on this team. Use IMMEDIATELY when the "
            "caller asks for a person, and when the request needs account access "
            "or is beyond what you can resolve."
        ),
        parameters={
            "reason": {"type": "string", "description": "Why the caller needs a person"},
            "work_summary": {
                "type": "string",
                "description": (
                    "2-4 sentences FOR THE PERSON taking over: what the caller "
                    "asked, what you found or tried, and your proposed next step."
                    + FOR_STAFF_IN_ENGLISH
                ),
            },
        },
        fillers=_fillers(
            ["Let me get someone on the team for you.", "One moment."],
            ["Te paso con alguien del equipo.", "Un momento."],
            ["Je vous passe quelqu'un de l'équipe.", "Un instant."],
        ),
    )
    def escalate_to_human(self, args, raw_data):
        """Hand the caller to the human queue of whichever team this call is for."""
        global_data = raw_data.get('global_data', {}) or {}
        department = (
            getattr(self, '_generic_queue_slug', '')
            or str(global_data.get('department') or '').strip().lower()
            or 'support'
        )
        return self._hand_to_person(
            args, raw_data, department,
            "I'll connect you with someone on the team who can help with that.",
            'generic_ai_specialist',
        )


# ============================================================
# OUTBOUND AI AGENTS
# Used when an agent sends an AI agent to call a customer.
# These receive CRM context (name, company, tier, notes) via
# global_data, set from the ?ctx= query param.
# ============================================================

class OutboundSalesAgent(CallCenterAgent):
    """
    Outbound AI sales agent: proactively calls customers for sales outreach.
    Receives customer context from the call center dashboard.
    Has RAG knowledge base search via pgvector.
    """

    def __init__(self):
        super().__init__(
            name="OutboundSalesAgent",
            route="/outbound-sales",
            auto_answer=True
        )

        # Voice and speech configuration
        # Outbound sales is the same "Alex" persona as SalesAISpecialist:
        # keep the voice identical so the persona is consistent either direction.
        self.add_language("English", "en-US", AGENT_VOICE,
            speech_fillers=["That's a great question.", "Let me think about that."])
        # No function_fillers: fillers are opt-in per tool (filler policy).
        self.set_prompt_llm_params(
            temperature=0.5, top_p=0.9,
            barge_confidence=0.5, frequency_penalty=0.1)
        self.set_params({
            "wait_for_user": False,
            "end_of_speech_timeout": 1000,
            "enable_text_normalization": "both",
        })
        # Observability: debug telemetry goes through the backend. Set
        # DEBUG_WEBHOOK_ENABLED=true and see capture_base_url(), which points
        # debug_webhook_url at /api/webhooks/debug-events. Don't uncomment the
        # line below: enable_debug_events() re-points debug_webhook_url at this
        # agent's own endpoint at render time and would override that capture.
        # self.enable_debug_events(level=2)
        self.add_hints(["SignalWire", "pricing", "enterprise", "demo", "trial", "API",
                        "platform", "integration"])

        self.set_dynamic_config_callback(capture_base_url)
        add_sentiment_tool(self)
        add_silence_handling(self)

        # KB search binds per request in capture_base_url (see SalesAISpecialist).
        self._kb_agent_id = 'outbound-sales'
        self._kb_fallback_collection = 'sales_knowledge'
        self._mcp_agent_id = 'outbound-sales'  # MCP gateways attach per-request (callback), not at boot

        self.set_post_prompt(
            'Summarize this outbound sales call as a JSON object: '
            '{"customer_name": "name", "company": "company or null", '
            '"products_discussed": ["list"], '
            '"customer_interest_level": "high/medium/low/none", '
            '"next_steps": "recommended follow-up", '
            '"outcome": "interested/callback_requested/not_interested/no_answer/voicemail", '
            f'{WRAP_UP_POST_PROMPT_FIELDS}}}'
        )
        self.set_post_prompt_llm_params(temperature=0.1, top_p=0.9)

        # Shared across every agent (see CallCenterAgent).
        self._add_no_contacts_rule()

        self.prompt_add_section(
            "Role",
            "You are Alex, a warm and professional AI sales representative making an outbound call. "
            "You are genuine, respectful of people's time, and never pushy. "
            "You get to the point quickly and listen more than you talk."
        )

        self.prompt_add_section(
            "Voice Style",
            body="This is an outbound voice call. First impressions matter:",
            bullets=[
                "Introduce yourself and the company in your first sentence",
                "Ask if now is a good time before diving in",
                "Keep it conversational. This is a phone call, not a pitch deck",
                "If they say it's not a good time, respect that and offer to call back"
            ]
        )

        self.prompt_add_section(
            "Customer Context",
            "Customer name: ${global_data.contact_name}\n"
            "Company: ${global_data.company}\n"
            "Account tier: ${global_data.account_tier}\n"
            "VIP: ${global_data.is_vip}\n"
            "Previous calls: ${global_data.total_calls}\n"
            "Notes: ${global_data.notes}\n"
            "Instructions: ${global_data.additional_context}\n\n"
            "Use this context to personalize the conversation. Don't read it back to them. "
            "Weave it in naturally. Follow any special instructions."
        )

        self.prompt_add_section(
            "Approach",
            body="How to handle the call:",
            bullets=[
                "Tailor your conversation to their tier and history",
                "For VIP or enterprise customers, acknowledge their relationship with the company",
                "Ask discovery questions to understand their current needs",
                "Match solutions to their specific situation",
                "Use search_knowledge to find relevant product details when needed"
            ]
        )

        self.prompt_add_section(
            "When to Transfer",
            "Use the transfer_to_human tool if they want to speak with a person, "
            "are ready to purchase, or need help outside of sales."
        )

        # Tool registered via @AgentBase.tool() decorator below

    @AgentBase.tool(
        name="transfer_to_human",
        description=(
            "Connect the caller to a human sales representative. Use when they want to "
            "speak with a person, are ready to purchase, or need help outside of sales."
        ),
        parameters={
            "reason": {"type": "string", "description": "Why the caller needs a human rep"},
        },
        fillers=["Let me connect you with a sales representative.", "One moment."],
    )
    def transfer_to_human(self, args, raw_data):
        """Outbound sales agent's hand-off to a human rep."""
        global_data = raw_data.get('global_data', {})
        return self._transfer_to_human_queue(
            department='sales',
            spoken_response="I'll connect you with a sales representative right away.",
            context_data={
                'customer_name': global_data.get('contact_name', ''),
                'company': global_data.get('company', ''),
                'reason': args.get("reason", ""),
                'urgency': 'medium',
                'additional_info': global_data.get('additional_context', ''),
                'escalated_from': 'outbound_sales_agent',
                'source_agent': 'outbound_sales_agent',
            },
            raw_data=raw_data,
        )


class OutboundSupportAgent(CallCenterAgent):
    """
    Outbound AI support agent: proactively calls customers for support follow-ups.
    Receives customer context from the call center dashboard.
    Has RAG knowledge base search via pgvector.
    """

    def __init__(self):
        super().__init__(
            name="OutboundSupportAgent",
            route="/outbound-support",
            auto_answer=True
        )

        # Voice and speech configuration
        # Outbound support is the same "Jordan" persona as SupportAISpecialist.
        self.add_language("English", "en-US", AGENT_VOICE,
            speech_fillers=["Let me think about that.", "Good question."])
        # No function_fillers: fillers are opt-in per tool (filler policy).
        self.set_prompt_llm_params(
            temperature=0.3, top_p=0.9,
            barge_confidence=0.5, frequency_penalty=0.2)
        self.set_params({
            "wait_for_user": False,
            "end_of_speech_timeout": 1000,
            "enable_text_normalization": "both",
        })
        # Observability: debug telemetry goes through the backend. Set
        # DEBUG_WEBHOOK_ENABLED=true and see capture_base_url(), which points
        # debug_webhook_url at /api/webhooks/debug-events. Don't uncomment the
        # line below: enable_debug_events() re-points debug_webhook_url at this
        # agent's own endpoint at render time and would override that capture.
        # self.enable_debug_events(level=2)
        self.add_hints(["SignalWire", "error", "restart", "configuration", "API", "log",
                        "debug", "timeout", "connection", "webhook"])

        self.set_dynamic_config_callback(capture_base_url)
        add_sentiment_tool(self)
        add_silence_handling(self)

        # KB search binds per request in capture_base_url (see SalesAISpecialist).
        self._kb_agent_id = 'outbound-support'
        self._kb_fallback_collection = 'support_knowledge'
        self._mcp_agent_id = 'outbound-support'  # MCP gateways attach per-request (callback), not at boot

        self.set_post_prompt(
            'Summarize this outbound support call as a JSON object: '
            '{"customer_name": "name", "company": "company or null", '
            '"issue_discussed": "what was discussed", '
            '"resolution": "how resolved or null", '
            '"resolved": true or false, '
            '"follow_up_needed": true or false, '
            '"outcome": "resolved/escalated/callback_requested/no_answer/voicemail", '
            f'{WRAP_UP_POST_PROMPT_FIELDS}}}'
        )
        self.set_post_prompt_llm_params(temperature=0.1, top_p=0.9)

        # Shared across every agent (see CallCenterAgent).
        self._add_no_contacts_rule()

        self.prompt_add_section(
            "Role",
            "You are Jordan, a patient and empathetic AI support specialist making a proactive follow-up call. "
            "You genuinely care about helping the customer resolve their issue. "
            "You explain things clearly and never rush."
        )

        self.prompt_add_section(
            "Voice Style",
            body="This is an outbound voice call. Be considerate:",
            bullets=[
                "Introduce yourself and explain why you're calling right away",
                "Ask if it's a good time to talk",
                "Give one instruction at a time during troubleshooting",
                "Check in after each step before moving on"
            ]
        )

        self.prompt_add_section(
            "Customer Context",
            "Customer name: ${global_data.contact_name}\n"
            "Company: ${global_data.company}\n"
            "Account tier: ${global_data.account_tier}\n"
            "VIP: ${global_data.is_vip}\n"
            "Previous calls: ${global_data.total_calls}\n"
            "Notes: ${global_data.notes}\n"
            "Instructions: ${global_data.additional_context}\n\n"
            "Use this context to personalize the call. Reference their history naturally. "
            "Follow any special instructions. Prioritize VIP and enterprise customers."
        )

        self.prompt_add_section(
            "Approach",
            body="How to handle the call:",
            bullets=[
                "Explain the reason for your call clearly",
                "Ask about their current situation and what they need help with",
                "Start with the simplest fix and work up from there",
                "Use search_knowledge to look up solutions when needed",
                "If you can't resolve it in a reasonable time, offer to connect them with a specialist"
            ]
        )

        self.prompt_add_section(
            "When to Transfer",
            "Use the transfer_to_human tool if the issue needs account-level access, "
            "you've tried multiple approaches without success, or they request a human."
        )

        # Tool registered via @AgentBase.tool() decorator below

    @AgentBase.tool(
        name="transfer_to_human",
        description=(
            "Connect the caller to a human support specialist. Use when the issue needs "
            "account-level access, multiple fixes haven't worked, or they request a person."
        ),
        parameters={
            "reason": {"type": "string", "description": "Why the caller needs a human specialist"},
        },
        fillers=["Let me connect you with a support specialist.", "One moment."],
    )
    def transfer_to_human(self, args, raw_data):
        """Outbound support agent's hand-off to a human rep."""
        global_data = raw_data.get('global_data', {})
        return self._transfer_to_human_queue(
            department='support',
            spoken_response="I'll connect you with a support specialist right away.",
            context_data={
                'customer_name': global_data.get('contact_name', ''),
                'company': global_data.get('company', ''),
                'reason': args.get("reason", ""),
                'urgency': 'medium',
                'additional_info': global_data.get('additional_context', ''),
                'escalated_from': 'outbound_support_agent',
                'source_agent': 'outbound_support_agent',
            },
            raw_data=raw_data,
        )


if __name__ == '__main__':
    print('=' * 60)
    print('SignalWire AI Call Center - Triage + Specialists + Outbound')
    print('  with RAG Knowledge Base (pgvector)')
    print('=' * 60)

    # Start admin API server (reindex endpoint) in background thread
    print('\nStarting admin API on port 8081...', flush=True)
    admin_thread = threading.Thread(target=start_admin_api, daemon=True)
    admin_thread.start()

    server = AgentServer(host='0.0.0.0', port=AGENT_SERVER_PORT)

    # Triage agent: gathers information and routes
    triage = CallCenterTriageAgent()

    # Specialist agents: these solve problems (inbound transfer targets).
    # Each gets RAG knowledge search from their assigned pgvector collection
    sales_ai = SalesAISpecialist()
    support_ai = SupportAISpecialist()
    generic_ai = GenericAISpecialist()  # any queue without a dedicated agent

    # Outbound agents: proactive calls with CRM context
    # Also get RAG knowledge search
    outbound_sales = OutboundSalesAgent()
    outbound_support = OutboundSupportAgent()

    # Prime the KB assignment + template-MCP caches now that the backend is
    # reachable (the triage agent's get_active_queues just blocked on it) so
    # the very first calls bind to admin-assigned collections and gateways
    # instead of fallbacks.
    prime_kb_assignments()
    prime_mcp_gateways()

    # Register agents
    server.register(triage, '/receptionist')
    server.register(sales_ai, '/sales-ai')
    server.register(support_ai, '/support-ai')
    server.register(generic_ai, GENERIC_SPECIALIST_ROUTE)
    server.register(outbound_sales, '/outbound-sales')
    server.register(outbound_support, '/outbound-support')

    print('\nAuthentication:')
    print('  Agent routes are public; call data needs the per-call token (README, Security notes)')
    print('\nRoutes (Inbound):')
    print('  /receptionist : Triage agent (NO problem solving)')
    print('  /sales-ai     : Sales specialist (helps with sales + RAG)')
    print('  /support-ai   : Support specialist (troubleshoots + RAG)')
    print('  /specialist   : Generic specialist for any other queue (?queue=<slug>)')
    print('\nRoutes (Outbound):')
    print('  /outbound-sales   : Outbound sales (proactive + RAG)')
    print('  /outbound-support : Outbound support (proactive + RAG)')
    print('\nAdmin API:')
    print('  POST /reindex : Reindex documents into pgvector (port 8081)')
    print('  POST /search  : Vector similarity search (port 8081)')
    print('\nDatabase: configured' if knowledge.DATABASE_URL else '\nDatabase: NOT CONFIGURED')
    print(f'\nStarting agent server on port {AGENT_SERVER_PORT}...\n')

    server.run()

from flask import request, jsonify
from app import db, socketio
from app.utils.errors import safe_error
from app.api import webhooks_bp
from app.models import Call, Transcription, WebhookEvent
from app.models.user import User
from app.services.knowledge import DEFAULT_KB_COLLECTION, kb_collection_for_queue
from app.services.redis_service import publish_event
from app.utils.request_logging import (
    mask_phone,
    request_summary,
    scrub_embedded_credentials,
)
from app.utils.webhook_auth import internal_service_auth, require_webhook_auth
from datetime import datetime

from sqlalchemy.exc import IntegrityError
from typing import Optional
import logging
import json
import os
import re
import threading
import uuid

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Telemetry capture (debugging aid)
# ---------------------------------------------------------------------------
# Persist raw SignalWire webhook payloads to host-visible files so a single
# test call can be inspected offline. The backend container bind-mounts
# ./backend -> /app (see docker-compose.yml), so anything under _CAPTURE_DIR
# shows up on the host at signalwire-call-center/backend/captures/.
#
# Two streams are written per kind:
#   <kind>-latest.json : the most recent payload, pretty-printed (overwritten)
#   <kind>.jsonl       : append-only history, one JSON record per line
#
# Best-effort: capture failures are logged and swallowed so they never break
# real webhook handling. The lock serialises writes within this worker
# process; across gunicorn workers each record is written in a single write()
# and carries a microsecond `captured_at`, so a high-volume (debug level 2)
# burst can be re-sorted by timestamp if lines from two workers interleave.
_CAPTURE_DIR = os.getenv('WEBHOOK_CAPTURE_DIR') or os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..', 'captures'))
_capture_lock = threading.Lock()


def _capture_limit_bytes() -> int:
    """Size at which a capture stream is rotated (WEBHOOK_CAPTURE_MAX_MB,
    default 20). One older file is kept, so a stream uses at most twice this."""
    try:
        return max(1, int(os.getenv('WEBHOOK_CAPTURE_MAX_MB') or 20)) * 1024 * 1024
    except ValueError:
        return 20 * 1024 * 1024


def _rotate_if_full(path: str, incoming: int) -> None:
    """Move the stream aside if the next record would take it past the
    limit. A single record larger than the limit is still written whole."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size and size + incoming > _capture_limit_bytes():
        os.replace(path, path + '.1')


class _CaptureFileLock:
    """Holds captures/.lock while a record is written, so two gunicorn
    workers cannot both rotate the same full stream (the second rotation
    would overwrite the copy the first one just kept). Where the platform
    has no flock, the in-process lock is all there is."""

    def __enter__(self):
        self._fh = None
        try:
            import fcntl
            self._fh = open(os.path.join(_CAPTURE_DIR, '.lock'), 'a')
            fcntl.flock(self._fh, fcntl.LOCK_EX)
        except (ImportError, OSError):
            if self._fh is not None:
                self._fh.close()
                self._fh = None
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            self._fh.close()
        return False


def capture_webhook_payload(kind: str, payload, *, latest: bool = True,
                            stream: bool = True) -> None:
    """Write a webhook payload to captures/ for offline debugging.

    Hard-off in hosted tenancy mode: these files aggregate every
    tenant's raw payloads (transcripts, numbers, global_data) on shared
    disk and survive every reset: a cross-tenant data pool that no debug
    convenience justifies on the public instance.
    """
    from app.utils.demo_config import tenancy_mode_active
    if tenancy_mode_active():
        return
    try:
        record = {
            'captured_at': datetime.utcnow().isoformat() + 'Z',
            # Scrubbed like the DB copy: SignalWire echoes our signed
            # callback URLs back in post-prompt payloads, and the embedded
            # credential has no debug value (the URL shape does).
            'payload': scrub_embedded_credentials(payload),
        }
        with _capture_lock:
            os.makedirs(_CAPTURE_DIR, exist_ok=True)
            if latest:
                latest_path = os.path.join(_CAPTURE_DIR, f'{kind}-latest.json')
                with open(latest_path, 'w', encoding='utf-8') as fh:
                    fh.write(json.dumps(record, default=str, indent=2))
            if stream:
                stream_path = os.path.join(_CAPTURE_DIR, f'{kind}.jsonl')
                line = json.dumps(record, default=str) + '\n'
                with _CaptureFileLock():
                    _rotate_if_full(stream_path, len(line.encode('utf-8')))
                    with open(stream_path, 'a', encoding='utf-8') as fh:
                        fh.write(line)
    except Exception:
        logger.exception("Failed to capture %s webhook payload", kind)


def map_to_dashboard_status(internal_status, handler_type=None):
    """Map internal call status to dashboard status. ``handler_type`` (the
    call's) tells an answered call a person has from one the AI has."""
    if internal_status == 'answered' and handler_type == 'human':
        # The map below would show it as ai_active, a person's call read as
        # the AI's in the lists.
        return 'active'
    status_map = {
        'created': 'waiting',
        'ringing': 'waiting',
        'initiated': 'waiting',
        # AI handoffs set ai_active explicitly (swml.py, ai_control.py); an
        # answered call whose handler isn't known keeps this older reading.
        'answered': 'ai_active',
        'ended': 'completed',
        'completed': 'completed'
    }
    return status_map.get(internal_status, internal_status)


def _trigger_kb_auto_search_if_enabled(call, call_sid_str):
    """Auto-fire a KB search when a caller's turn ends, if the assigned human
    agent has `kb_factbook_mode='auto'`. Debounced via Redis (3s) so chained
    caller utterances don't trigger a search per turn. Emits ``kb_fact`` via
    Socket.IO to the call room. Best-effort; the caller catches all exceptions.
    """
    import requests as http_requests
    from app.services.redis_service import get_redis_client

    agent = User.query.get(call.assigned_agent_id) if call.assigned_agent_id else None
    if not agent or agent.kb_factbook_mode != 'auto':
        return
    from app.services.assist_settings import get_settings
    if not get_settings(call.workspace_id)['kb_search']:
        return

    redis_client = get_redis_client()
    if redis_client:
        acquired = redis_client.set(
            f"kb_factbook_debounce:{call.id}", '1', ex=3, nx=True
        )
        if not acquired:
            return

    rows = (
        db.session.query(Transcription)
        .filter(Transcription.call_id == call.id)
        .filter(Transcription.speaker == 'caller')
        .filter(Transcription.is_final == True)
        .order_by(Transcription.created_at.desc())
        .limit(5)
        .all()
    )
    utterances = [r.transcript for r in reversed(rows) if r.transcript]
    if not utterances:
        return
    query = ' '.join(utterances)

    ai_agents_url = os.getenv('AI_AGENTS_ADMIN_URL', 'http://ai-agents:8081')
    try:
        resp = http_requests.post(
            f"{ai_agents_url}/search",
            auth=internal_service_auth(),
            json={
                'collection_name': kb_collection_for_queue(
                    call.queue_id, call.workspace_id),
                'query': query,
                'top_k': 3,
            },
            timeout=10,
        )
    except http_requests.RequestException as exc:
        logger.warning(f"[Factbook auto] /search request failed: {exc}")
        return
    if not resp.ok:
        return

    payload = resp.json()
    socketio.emit('kb_fact', {
        'call_sid': call_sid_str,
        'query': query,
        'results': payload.get('results', []),
        'collection_name': payload.get('collection_name'),
    }, room=call_sid_str)
    logger.info(
        f"[Factbook auto] emitted {len(payload.get('results', []))} facts for call {call_sid_str}"
    )


# ---------------------------------------------------------------------------
# SWAIG tool-call telemetry -> Event Stream (`ai_tool_call`)
#
# The platform reports every AI tool invocation in one envelope shape, and it
# reaches us from two places:
#   - /post-prompt  -> ``data['swaig_log']``, the whole session's tool calls.
#     On by default: the agents set post_prompt_url in their dynamic-config
#     callback (ai-agents/main_agent.py) whenever the render has a public
#     URL, so this is the path that works on a clone-and-own install with
#     nothing switched on.
#   - /debug-events -> ``data['swaig_call']``, live as each tool fires, but
#     only while an operator has DEBUG_WEBHOOK_ENABLED=true.
# Same fields either way, so they share one parser.
#
# Deliberately not gated on demo mode: a cloner's Event Stream needs this
# as much as the hosted demo does.
#
# Agent-local tools (``search_knowledge`` via
# native_vector_search, and the MCP-gateway skills) execute inside the agents
# container and never touch the backend during a call, so the swaig_log
# backfill is the only place they show up at all. That is a property of where
# those tools run, not a gap in this parser.
# ---------------------------------------------------------------------------

def _swaig_tool_call_fields(entry):
    """Pull ``(function_name, arguments, call_db_id, call_sid)`` out of a SWAIG
    invocation envelope.

    Live shape, trimmed to the fields we read::

        {"command_name": "transfer_to_human",
         "command_arg": "{\"department\": \"support\"}",
         "post_data": {"function": "transfer_to_human",
                       "argument": {"parsed": [{"department": "support"}],
                                    "raw": "{\"department\": \"support\"}"},
                       "call_id": "<signalwire sid>",
                       "global_data": {"call_db_id": "132"},
                       "meta_data": {"call_db_id": "132"}}}

    Defensive on every field, for the same reason /sidecar/events is:
    SWAIG payload naming has moved across releases.
    """
    if not isinstance(entry, dict):
        return None, {}, None, None

    post_data = entry.get('post_data')
    if not isinstance(post_data, dict):
        post_data = {}

    function_name = entry.get('command_name') or post_data.get('function')

    # Arguments: prefer the platform's own parsed form, fall back to the raw
    # JSON string it echoes next to it.
    arguments = {}
    argument = post_data.get('argument')
    parsed = argument.get('parsed') if isinstance(argument, dict) else None
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        arguments = parsed[0]
    else:
        raw = argument.get('raw') if isinstance(argument, dict) else None
        raw = raw or entry.get('command_arg')
        if isinstance(raw, dict):
            arguments = raw
        elif isinstance(raw, str) and raw.strip():
            try:
                decoded = json.loads(raw)
            except (ValueError, TypeError):
                # Keep the unparseable text rather than silently dropping the
                # arguments: a garbled arg list is itself worth seeing.
                decoded = None
            arguments = decoded if isinstance(decoded, dict) else {'raw': raw}

    call_db_id = None
    for source in (post_data.get('global_data'), post_data.get('meta_data')):
        if isinstance(source, dict) and source.get('call_db_id'):
            call_db_id = source['call_db_id']
            break

    return function_name, arguments, call_db_id, post_data.get('call_id')


# Cross-path dedupe window. With debug telemetry on, one invocation reaches us
# twice: live from /debug-events mid-call, then again in the /post-prompt
# swaig_log backfill at hangup. The window has to span a whole call, and
# call_watchdog tolerates an 'active' call for 4h, so 6h covers it with room.
_TOOL_EMIT_DEDUPE_TTL_SECONDS = 6 * 60 * 60


def _tool_call_already_emitted(call_ref, function_name, epoch_time) -> bool:
    """True when another webhook path already emitted this exact invocation.

    Both envelopes carry the platform's own ``epoch_time`` for the invocation,
    so ``(call, function, epoch_time)`` identifies it across paths without us
    inventing an identity, and it stays distinct when the model calls the same
    function twice in one session. The key is claimed with ``SET NX``, so
    whichever path arrives first emits and the other stands down; no ordering
    assumption between the two webhooks.

    Fails open (emits) when there's no Redis or no ``epoch_time`` to key on. A
    duplicated row in the panel is cosmetic; a silently dropped tool call makes
    the Event Stream look broken.
    """
    if not epoch_time:
        return False
    try:
        from app.services.redis_service import get_redis_client
        redis_client = get_redis_client()
        if redis_client is None:
            return False
        key = f'aitool_emit:{call_ref}:{function_name}:{epoch_time}'
        claimed = redis_client.set(
            key, '1', nx=True, ex=_TOOL_EMIT_DEDUPE_TTL_SECONDS,
        )
        return not claimed
    except Exception as e:
        logger.debug(f"ai_tool_call dedupe check failed (emitting anyway): {e}")
        return False


def _session_handed_call_on(payload) -> bool:
    """Did the AI session this post-prompt closes hand the caller on?

    Answered from the platform's own record, never from the model: the
    ``swaig_log`` in the post-prompt payload is this session's tool calls with
    what each one returned, and a transfer shows up there as a SWML action
    (``{"SWML": {..."transfer": ...}}``, plus a ``"transfer": "true"`` flag).
    A tool the session called but that did not transfer (a confirmation
    question, a refused department) returns plain text and does not count.

    Why it matters: the post-prompt's ``outcome`` is model output and can be
    wrong. A receptionist that hands the caller to the AI specialist can
    still summarize with something other than 'transferred_to_ai'; closing
    the call on that would make /route find it terminal when the specialist
    escalates to a human seconds later, and hang up on the caller.
    """
    for entry in (payload or {}).get('swaig_log') or []:
        if not isinstance(entry, dict):
            continue
        response = entry.get('post_response')
        if response is None:
            response = entry.get('delayed_post_response')
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except ValueError:
                continue
        if not isinstance(response, dict):
            continue
        actions = response.get('action') or []
        if isinstance(actions, dict):
            actions = [actions]
        if not isinstance(actions, list):
            continue
        for action in actions:
            if not isinstance(action, dict):
                continue
            if str(action.get('transfer', '')).lower() == 'true':
                return True
            swml = action.get('SWML')
            if isinstance(swml, str):
                try:
                    swml = json.loads(swml)
                except ValueError:
                    continue
            if not isinstance(swml, dict):
                continue
            for steps in (swml.get('sections') or {}).values():
                for step in steps if isinstance(steps, list) else []:
                    if isinstance(step, dict) and 'transfer' in step:
                        return True
    return False


def _tool_response_excerpt(entry, limit=400):
    """A short, readable form of what the tool returned.

    ``post_response`` is the platform's echo of the tool's own return value,
    but a tool that answers asynchronously reports through
    ``delayed_post_response`` instead, and post_response is then absent.
    ``transfer_to_human`` uses the delayed shape, so reading only the first
    field would drop the answer for exactly the tools whose answer says
    where the call went.

    MCP results arrive as a JSON string nested inside either field, so unwrap
    one level when possible: an escaped blob is unreadable in a panel and
    unassertable in a test.
    """
    if not isinstance(entry, dict):
        return None
    response = entry.get('post_response')
    if response is None:
        response = entry.get('delayed_post_response')
    if response is None:
        return None
    if isinstance(response, dict):
        # Take the envelope's own ``response`` member whatever it holds.
        # Unwrapping only JSON-looking strings would leave plain-text answers
        # buried in the whole envelope, and a transfer envelope also carries
        # an ``action`` block big enough to push the answer past the
        # truncation limit, so the excerpt would record the routing metadata
        # and lose the sentence the caller heard. Dropping the action block
        # also keeps global_data (customer name, reason) out of this row.
        inner = response.get('response')
        if isinstance(inner, str):
            stripped = inner.strip()
            if stripped.startswith(('{', '[')):
                try:
                    response = json.loads(stripped)
                except (ValueError, TypeError):
                    response = inner
            else:
                response = inner
    try:
        text = response if isinstance(response, str) else json.dumps(response)
    except (TypeError, ValueError):
        text = str(response)
    return text[:limit]


def _persist_tool_call(call, *, function_name, arguments, source, epoch_time,
                       call_sid, ai_session_id, response_excerpt=None):
    """Durably record one invocation. Returns True when a row was written.

    Deliberately does not consult :func:`_tool_call_already_emitted`. That
    Redis claim answers "has the socket event gone out?", and letting it gate
    persistence too would lose rows: /debug-events can fire before the Call
    row exists, in which case it emits, claims the key, and has no FK to write
    against, and the later /post-prompt entry, which does have the resolved
    row, would stand down at the claim and never persist. A transient write
    failure has the same shape, with no retry.

    Idempotence is therefore its own check, against the rows themselves rather
    than a cache: ``(function_name, epoch_time)`` within the call, using the
    platform's invocation clock so the model calling one function twice still
    yields two rows. A missed match costs a duplicate row in a panel; a false
    match loses the invocation, so this errs toward writing.

    ``call`` must be the resolved row: WebhookEvent.call_id is an FK and
    log_event commits, so the id echoed in the model's global_data (not
    guaranteed to be an integer or to name a live row) would raise at flush
    and poison the session for the rest of the handler.
    """
    if call is None:
        return False
    try:
        if epoch_time is not None:
            existing = (
                WebhookEvent.query
                .filter_by(call_id=call.id, event_type='ai_tool_call')
                .all()
            )
            for row in existing:
                payload = row.payload if isinstance(row.payload, dict) else {}
                if (payload.get('function_name') == function_name
                        and payload.get('epoch_time') == epoch_time):
                    return False

        WebhookEvent.log_event(
            event_type='ai_tool_call',
            payload={
                'function_name': function_name,
                'arguments': arguments,
                'source': source,
                'call_sid': call_sid,
                # The platform's own invocation clock, also what the emit
                # dedupe keys on, so a row can be reconciled with a live event.
                'epoch_time': epoch_time,
                # Which AI session invoked it. One Call row spans several
                # (triage hands off to a specialist, each with its own
                # post_prompt), and without this a consumer cannot tell an
                # early triage tool from one the final session logged, the
                # distinction that proves the terminal session's backfill
                # landed.
                'ai_session_id': ai_session_id,
                'response_excerpt': response_excerpt,
            },
            call_id=call.id,
        )
        return True
    except Exception as e:
        # log_event commits, so a failure leaves the session in a failed state
        # and every later write in this handler would raise on it.
        try:
            db.session.rollback()
        except Exception:
            pass
        logger.warning(
            f"ai_tool_call persist failed ({source}, non-fatal): {e}"
        )
        return False


def _emit_swaig_tool_call(entry, *, source, call=None):
    """Emit one ``ai_tool_call`` Event Stream event for a SWAIG invocation.

    Pass ``call`` when the caller already resolved the row (/post-prompt has
    it) to skip the sid lookup. Returns True when an event went out.

    Deduped across sources (see :func:`_tool_call_already_emitted`) so turning
    ``DEBUG_WEBHOOK_ENABLED`` on doesn't render every tool twice: the live
    /debug-events event and the /post-prompt backfill describe the same
    invocation, and with debug on both arrive.

    Best-effort throughout: this is telemetry for a demo panel and must never
    be able to fail the webhook that carries it.
    """
    # The SDK's Contexts/Steps navigation tools, `next_step` and
    # `change_context`, ride this same log flagged `native: true` and carry
    # no post_data. They are workflow plumbing, not a tool the AI "used",
    # and emitting them buries the real calls in the panel (a 5-tool
    # session logs 8 entries, 3 of them navigation). native:true is exactly
    # those two, and every real tool call carries post_data instead.
    if isinstance(entry, dict) and entry.get('native') is True:
        return False

    try:
        function_name, arguments, call_db_id, payload_sid = (
            _swaig_tool_call_fields(entry)
        )
        if not function_name:
            return False

        # Prefer the resolved row's ids: those are what the dashboards key on.
        if call is None and payload_sid:
            call = Call.find_by_sid(payload_sid)
        call_id = call.id if call is not None else call_db_id
        call_sid = call.signalwire_call_sid if call is not None else payload_sid
        if call_id is None and call_sid is None:
            return False

        # Persist first, and unconditionally: the durable row is the only
        # thing that outlives the call, and it must not depend on whether some
        # other producer already put a packet on the wire. A live socket event
        # is observable only while someone has the call open, and the always-on
        # producer (/post-prompt) fires as the AI session ends, which for an
        # AI-only call is the moment the desktop tears that panel down.
        post_data = entry.get('post_data') if isinstance(entry, dict) else None
        ai_session_id = (
            post_data.get('ai_session_id') if isinstance(post_data, dict)
            else None
        )
        epoch_time = entry.get('epoch_time')
        # What the tool answered, truncated. Without it a persisted row shows
        # that a lookup happened but not what it found, so "the agent checked
        # the catalog" cannot be told apart from "the agent checked the
        # catalog and then contradicted it", which is the failure this
        # telemetry exists to catch. An excerpt, not the body: a panel row,
        # not an archive.
        response_excerpt = _tool_response_excerpt(entry)
        _persist_tool_call(
            call,
            function_name=function_name,
            arguments=arguments,
            source=source,
            epoch_time=epoch_time,
            call_sid=call_sid,
            ai_session_id=ai_session_id,
            response_excerpt=response_excerpt,
        )

        # Only now the socket dedupe, which governs the live emit alone.
        # Keyed on the sid in preference to the DB id: /debug-events can fire
        # before the Call row resolves, and the sid is the one identifier both
        # paths always agree on for the same call.
        if _tool_call_already_emitted(
            call_sid or call_id, function_name, epoch_time,
        ):
            logger.debug(
                f"ai_tool_call {function_name} for call {call_sid or call_id} "
                f"already emitted by another source: skipping ({source})"
            )
            return False

        from app.services.callcenter_socketio import emit_ai_tool_call
        emit_ai_tool_call(
            call_id,
            function_name,
            arguments=arguments,
            call_sid=call_sid,
            source=source,
            epoch_time=epoch_time,
        )
        return True
    except Exception as e:
        logger.warning(f"ai_tool_call emit failed ({source}, non-fatal): {e}")
        return False


@webhooks_bp.route('/play-status', methods=['POST'])
@require_webhook_auth
def play_status():
    """``calling.play`` status for the agent's TTS (call_control.play_into_call)
    and for hold music (call_hold.place_on_hold).

    ``calling.play`` answers 200 whether or not it ran; this webhook is the
    proof. For TTS, ``finished`` and ``error`` reach the call's event stream
    with the text the agent sent (kept in Redis under the play's control_id).
    For hold, ``playing`` and ``error`` do: the music reached the caller, or
    it didn't (the agent's side is silent either way).
    """
    from app.api.call_control import tts_pending_key
    from app.services.call_hold import CONTROL_ID_PREFIX as HOLD_PREFIX
    from app.services.callcenter_socketio import emit_call_event
    from app.services.redis_service import get_redis_client

    data = request.get_json(silent=True) or {}
    params = data.get('params') if isinstance(data.get('params'), dict) else {}
    control_id = params.get('control_id') or ''
    state = params.get('state') or ''
    if control_id.startswith(HOLD_PREFIX) and state in ('playing', 'error'):
        call = Call.find_by_sid(params.get('call_id') or '')
        try:
            WebhookEvent.log_event('play_status', data, call_id=call.id if call else None)
        except Exception as e:
            db.session.rollback()
            logger.warning(f"play-status: log failed for {control_id}: {e}")
        # A looping play may report ``playing`` on every pass: say it once.
        first = True
        redis_client = get_redis_client()
        if redis_client is not None:
            try:
                first = bool(redis_client.set(
                    f"hold_reported:{control_id}:{state}", '1', nx=True, ex=4 * 60 * 60))
            except Exception as e:
                logger.warning(f"play-status: hold report dedupe failed for {control_id}: {e}")
        if call and first:
            emit_call_event(call.id, 'hold', {
                'action': 'music_playing' if state == 'playing' else 'music_error',
            }, call.signalwire_call_sid)
        return '', 200
    if not control_id.startswith('tts-') or state not in ('playing', 'finished', 'error'):
        return '', 200

    pending = None
    redis_client = get_redis_client()
    if redis_client is not None:
        try:
            raw = redis_client.get(tts_pending_key(control_id))
            pending = json.loads(raw) if raw else None
            if pending and state in ('finished', 'error'):
                redis_client.delete(tts_pending_key(control_id))
        except Exception as e:
            logger.warning(f"play-status: pending lookup failed for {control_id}: {e}")

    call = Call.find_by_sid(params.get('call_id') or (pending or {}).get('call_sid') or '')
    try:
        WebhookEvent.log_event('play_status', data, call_id=call.id if call else None)
    except Exception as e:
        db.session.rollback()
        logger.warning(f"play-status: log failed for {control_id}: {e}")
    if call and state in ('finished', 'error'):
        emit_call_event(call.id, 'play', {
            'action': 'play_tts',
            'state': state,
            'text': (pending or {}).get('text') or '',
            'agent': (pending or {}).get('agent') or '',
        }, call.signalwire_call_sid)
    return '', 200


# What a status reported to /call-status means for the call row. Relay dials
# report call_state (created, ringing, answered, ending, ended); cXML-style
# senders report CallStatus, whose ends are completed, busy, no-answer,
# canceled or failed. Anything not here (``ending``, which ``ended`` follows,
# or a status we don't know) changes nothing. Writing a raw status onto the
# row would make every end but a literal ``ended`` skip the cleanup.
CALL_STATUS_MAP = {
    'created': 'created', 'queued': 'created', 'initiated': 'created',
    'ringing': 'ringing',
    'answered': 'answered', 'in-progress': 'answered',
    'ended': 'ended', 'completed': 'ended', 'busy': 'ended', 'no-answer': 'ended',
    'canceled': 'ended', 'cancelled': 'ended',
    'failed': 'failed',
}


def _reported_hangup_direction(data):
    """Who hung up first, if a call-state payload says: 'caller', 'agent' or
    None. The field name SignalWire uses for inbound SWML call-state isn't
    formally documented per event, so several plausible keys are checked."""
    src = {}
    if isinstance(data, dict):
        src.update(data)
        for nested in ('params', 'call'):
            if isinstance(data.get(nested), dict):
                src.update(data[nested])
    raw_dir = (
        src.get('hangup_direction')
        or src.get('hangup_disposition')  # FreeSWITCH style
        or src.get('end_source')
        or src.get('ended_by')
    )
    if not raw_dir:
        return None
    raw = str(raw_dir).lower()
    # FreeSWITCH 'send_bye' (our side ended) means agent; 'recv_bye' (the
    # peer ended) means caller. Plus literal 'caller'/'callee'/'agent' variants.
    direction = None
    if raw in ('caller', 'callee_hangup', 'recv_bye'):
        direction = 'caller'
    elif raw in ('callee', 'agent', 'caller_hangup', 'send_bye'):
        # 'callee' here = the called party = the agent leg that received
        # the dial.
        direction = 'agent'
    logger.info(f"call-status: hangup_direction={direction!r} from raw {raw_dir!r}")
    return direction


@webhooks_bp.route('/call-status', methods=['POST'])
@require_webhook_auth
def call_status():
    """Handle call status webhook from SignalWire (both CallStatus and CallState events)."""
    try:
        # Get webhook data - handle both form data and JSON
        data = request.form.to_dict() if request.form else request.get_json(silent=True)
        if not isinstance(data, dict):
            data = {}

        # Log the complete JSON received
        logger.info("="*50)
        logger.info("WEBHOOK: /api/webhooks/call-status")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("="*50)

        # Three payload shapes: a params object, a call object, or flat fields
        from_number = None
        if 'params' in data and 'call_state' in data['params']:
            # SignalWire SWML webhook format with a params object
            params = data.get('params', {})
            call_id = params.get('call_id')
            status = params.get('call_state')
            from_number = params.get('from', params.get('from_number'))

            # Log for debugging
            logger.info(
                "Extracted params-format call=%s status=%s from=%s",
                call_id,
                status,
                mask_phone(from_number),
            )
        elif 'call' in data:
            # Alternative SignalWire format with call object
            call_data = data.get('call', {})
            call_id = call_data.get('call_id')
            status = call_data.get('call_state')
            from_number = call_data.get('from', call_data.get('from_number'))

            # Log for debugging
            logger.info(
                "Extracted call-format call=%s status=%s from=%s",
                call_id,
                status,
                mask_phone(from_number),
            )
        else:
            # Flat cXML / Twilio-style format
            call_id = data.get('CallSid') or data.get('call_sid') or data.get('call_id')
            status = data.get('CallStatus') or data.get('CallState') or data.get('status') or data.get('state')
            from_number = data.get('From') or data.get('from') or data.get('from_number')

        logger.info(
            "Call status webhook: %s - %s - from=%s",
            call_id,
            status,
            mask_phone(from_number),
        )

        if not status:
            logger.warning(f"call-status {call_id}: no status in the payload; ignored")
            return '', 400

        # Update call in database FIRST (to get the database ID)
        call = Call.find_by_sid(call_id)
        if call:
            mapped_status = CALL_STATUS_MAP.get(str(status).strip().lower())
            if mapped_status is None:
                logger.info(f"call-status {call_id}: {status!r} changes nothing; ignored")
                return '', 200

            # Promotion gate for a 'pending' call: promote it to 'waiting'
            # only when its leg establishes ('created'/'ringing'/'answered'),
            # when the PSTN call is alive and our SWML is running; until then
            # it stays out of the queue UI. An end goes to the teardown below.
            # No ingress route creates a 'pending' row (/direct-inbound
            # creates them 'waiting', since no call-state webhook comes for
            # an inbound SWML leg), so this only applies to a row put in
            # that status some other way.
            was_pending = (call.status == 'pending')
            ends_call = mapped_status in Call.TERMINAL_STATUSES
            if was_pending and mapped_status in ('created', 'ringing', 'answered'):
                call.status = 'waiting'
                if mapped_status == 'answered' and not call.answered_at:
                    call.answered_at = datetime.utcnow()
                logger.info(
                    f"Promoted pending call {call_id} -> waiting on '{mapped_status}'"
                )
            elif not ends_call:
                call.update_status(mapped_status)

            # Update from_number if provided and not already set
            if from_number and not call.from_number:
                call.from_number = from_number
                logger.info(
                    "Updated call %s with from_number=%s",
                    call_id,
                    mask_phone(from_number),
                )

            db.session.commit()

            if ends_call:
                # The end goes through the shared teardown, which another
                # path (the watchdog, a hold release, the AI's hangup report)
                # may be running for this call at the same moment: the one
                # that claims it closes the call (status, end reason, queue,
                # agent, legs, conference, caller memory) and announces it
                # (call_update, queue_update, call_ended), once. The leg is
                # already gone (that's what this reports). A hangup direction
                # the agent's End already recorded is kept.
                from app.services.call_watchdog import reap_call
                torn_down = reap_call(call, final_status=mapped_status,
                                      hangup_direction=_reported_hangup_direction(data),
                                      end_leg=False)
                if torn_down is None:
                    # Not saved, so the call is still open: a retry can end it.
                    return '', 500

            # On the first promotion from pending, tell the Queue tab to
            # add this call. The queue-status webhook ('entering') may do the
            # same; the frontend's action='added' handler dedups by call.id,
            # so a double fire is harmless.
            if was_pending and call.status == 'waiting':
                try:
                    from app.services.ws_rooms import workspace_room
                    socketio.emit('queue_update', {
                        'call': call.to_dict(include_contact=True),
                        'queue_id': call.queue_id,
                        'action': 'added',
                    }, room=workspace_room(call.workspace_id))
                    logger.info(
                        f"Emitted queue_update added for promoted call {call_id}"
                    )
                except Exception as e:
                    logger.warning(f"call_status: queue_update added emit failed: {e}")

            # Log the webhook event (using database call.id, not SignalWire call_id)
            WebhookEvent.log_event(
                event_type=f"call_status_{status}",
                payload=data,
                call_id=call.id  # Use database ID
            )

            # Map to dashboard status
            dashboard_status = map_to_dashboard_status(mapped_status, call.handler_type)

            # Emit status update via WebSocket with full call context
            # Use from_number as phoneNumber if available, otherwise fallback to destination
            phone_number = call.from_number or call.destination

            call_data = {
                'id': call.id,  # Use database UUID, not SignalWire call_id
                'call_sid': call_id,  # Also provide SignalWire ID for reference
                'phoneNumber': phone_number,  # Caller's number for inbound, destination for outbound
                'from_number': call.from_number,  # Explicitly include for clarity
                'status': dashboard_status,  # Use dashboard-friendly status
                'internal_status': mapped_status,  # Keep internal status for debugging
                'destination': call.destination,
                'destination_type': call.destination_type,
                'transcription_active': call.transcription_active,
                'conference_name': call.conference_name,  # Needed for frontend SDK cleanup on call end
                'startTime': call.created_at.isoformat() if call.created_at else None,
                'created_at': call.created_at.isoformat() if call.created_at else None,
                'answered_at': call.answered_at.isoformat() if call.answered_at else None,
                'ended_at': call.ended_at.isoformat() if call.ended_at else None,
                'user_id': call.user_id,
                'assigned_agent_id': call.assigned_agent_id,
                'queueId': call.queue_id or 'general'
            }

            # Emit to call-specific room
            socketio.emit('call_status', call_data, room=call_id)

            # Also emit to user room for CallsList updates
            if call.user_id:
                socketio.emit('call_status', call_data, room=str(call.user_id))

            # Emit call_update for the Agent Dashboard to the call's
            # workspace room. Everyone on that floor sees AI-active calls and
            # can take over; other workspaces never receive them. In
            # clone-and-own the single ws:1 room is the whole floor. An end's
            # call_update came from the teardown above (once).
            if not ends_call:
                from app.services.ws_rooms import workspace_room
                socketio.emit('call_update', {'call': call_data}, room=workspace_room(call.workspace_id))

        return '', 200

    except Exception as e:
        logger.error(f"Error processing call status webhook: {str(e)}")
        return '', 500


def _extract_conversation_summary(data):
    """Pull the end-of-session AI summary text from a live_transcribe
    conversation_log event (start param ai_summary:true). Returns None when this
    isn't a summary event. Defensive across payload nesting since the exact
    envelope for conversation_summary is platform-controlled."""
    if not isinstance(data, dict):
        return None

    def _coerce(v):
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):
            t = v.get('text') or v.get('content') or v.get('summary')
            return t.strip() if isinstance(t, str) and t.strip() else None
        return None

    containers = [data, data.get('params'), data.get('channel_data')]
    if isinstance(data.get('conversation_log'), dict):
        containers.append(data['conversation_log'])
    for container in containers:
        if isinstance(container, dict):
            # A translation session's summary comes in both languages:
            # the agent's (secondary, to_lang) is the one for the wrap-up.
            for key in ('conversation_summary', 'ai_summary',
                        'secondary_conversation_summary', 'primary_conversation_summary'):
                got = _coerce(container.get(key))
                if got:
                    return got
    return None


def _translated_utterance(data, caller_language=None):
    """A live translation's utterance event (``primary_utterance`` and
    ``secondary_utterance``: the same words in each of the two languages)
    in the shape a transcription's has, so the transcript carries on while
    a call is translated. The one shown is the one the agent can read: the
    rendering that is not in the caller's language. Without the caller's
    language to go by, the secondary. Anything else is returned as it came."""
    if not isinstance(data, dict):
        return data
    both = [u for u in (data.get('secondary_utterance'), data.get('primary_utterance'))
            if isinstance(u, dict) and u.get('content')]
    if not both:
        return data
    theirs = str(caller_language or '').split('-')[0].lower()
    readable = [u for u in both if str(u.get('lang') or '').split('-')[0].lower() != theirs]
    return {**data, 'utterance': (readable if theirs and readable else both)[0]}


def _agent_line_utterance(data, call_sid):
    """An utterance from an agent's own line (their half of a translated
    call) as one of the call it belongs to, spoken by our side. The event
    names the agent's leg, which is no call of ours, and calls its speaker
    "remote-caller": on their own line, the agent is the far end."""
    utterance = dict(data.get('utterance') or {})
    utterance['role'] = 'local-caller'
    return {
        **data,
        'utterance': utterance,
        'call_info': {**(data.get('call_info') or {}), 'call_id': call_sid},
        'channel_data': {**(data.get('channel_data') or {}), 'call_id': call_sid,
                         # the agent's line ending is not the call ending
                         'call_end_date': 0},
    }


def _close_if_line_ended(data):
    """A live-transcription event with ``channel_data.call_end_date`` set says
    the caller's call is over (0 while it's live): caller_presence.line_ended
    closes a caller still parked with us. Best-effort; transcripts must flow
    whatever happens here."""
    channel_data = data.get('channel_data') if isinstance(data.get('channel_data'), dict) else {}
    try:
        ended = int(channel_data.get('call_end_date') or 0)
    except (TypeError, ValueError):
        return
    if ended <= 0:
        return
    call_info = data.get('call_info') if isinstance(data.get('call_info'), dict) else {}
    sid = channel_data.get('call_id') or call_info.get('call_id')
    call = Call.find_by_sid(sid) if sid else None
    if call is None:
        return
    try:
        from app.services import caller_presence
        from app.tenancy import workspace_context
        with workspace_context(call.workspace_id):
            caller_presence.line_ended(call)
    except Exception as e:
        db.session.rollback()
        logger.warning(f"[transcription] call-end check failed for {sid}: {e}")


_WRAPUP_PARTS_TTL_SECONDS = 7 * 24 * 3600


def _fold_session_summary(call_id, existing, ended_at, summary_text):
    """The call's AI wrap-up notes with this session's end-of-call summary in
    them, or None when Redis can't keep the parts.

    Rebuilt from parts rather than edited as text: the notes as they were
    before any summary (the AI triage's), then each session's summary in the
    order the sessions ended. A final sent again with other wording (same
    end date) replaces its session's part instead of landing beside it;
    replacing it by its text could change another session's summary that
    happened to contain it.

    What was added to the notes since this last wrote them (a post-prompt's
    assessment, a summary appended while Redis was away) is kept after the
    summaries, and the summaries keep their sessions: a replayed final
    stays a no-op and a correction still replaces its session. Notes changed
    any other way become the new base, so nothing written there is lost."""
    try:
        from app.services.redis_service import get_redis_client
        redis_client = get_redis_client()
        if redis_client is None:
            return None
        key = f"wrapup_summaries:{call_id}"
        raw = redis_client.get(key)
        state = json.loads(raw) if raw else None
        if state and state.get('written') != existing:
            written = state.get('written') or ''
            if written and existing.startswith(written):
                state['tail'] = (state.get('tail') or '') + existing[len(written):]
            else:
                state = None
        if not state:
            state = {'base': existing, 'parts': {}, 'tail': ''}
        state['parts'][str(ended_at)] = summary_text
        notes = (state.get('base') or '').strip()
        for _, summary in sorted(state['parts'].items(), key=lambda part: int(part[0])):
            notes = f"{notes}\n\nAfter handoff to a human agent: {summary}" if notes else summary
        notes += state.get('tail') or ''
        state['written'] = notes
        redis_client.set(key, json.dumps(state), ex=_WRAPUP_PARTS_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"conversation_summary: could not keep the summaries of call {call_id}: {e}")
        return None
    return notes


def _apply_ai_wrapup_summary(data, summary_text):
    """Fold the native end-of-session live_transcribe summary into the call's
    wrap-up notes with AI provenance, unless a human has already taken over.

    This fires for the conference/human leg (the AI leg has no ai_summary; its
    triage is captured by the AI post-prompt, which seeds agent_notes first). We
    append the human-leg summary onto that AI-triage base so the wrap-up covers
    the whole call, and only act on the final end-of-call summary (call_end_date
    set) so mid-call interim fragments never overwrite the final note."""
    channel_data = data.get('channel_data') if isinstance(data.get('channel_data'), dict) else {}
    call_info = data.get('call_info') if isinstance(data.get('call_info'), dict) else {}
    call_id = (call_info or {}).get('call_id') or data.get('call_id') or (channel_data or {}).get('call_id')

    call = Call.find_by_sid(call_id) if call_id else None
    # Log every conversation_log event (interim + final) for debuggability.
    WebhookEvent.log_event(
        event_type="transcription_summary",
        payload=data,
        call_id=call.id if call else None,
    )
    if not call:
        logger.warning(f"[transcription] conversation_summary for unknown call {call_id}")
        return

    # Only the end-of-call summary is the wrap-up. SignalWire also emits interim
    # conversation_log events mid-call with call_end_date=0; skip those so a
    # partial summary never overwrites the final whole-call note. A final has
    # an end date, so an event with none is treated as interim.
    call_end_date = (channel_data or {}).get('call_end_date')
    try:
        ended_at = int(call_end_date or 0)
    except (TypeError, ValueError):
        ended_at = 0
    if ended_at <= 0:
        logger.info(f"conversation_summary: interim event (no call_end_date) for call {call.id}; not writing")
        return

    # Never clobber a human who has already edited/saved the wrap-up.
    if call.wrap_up_source == 'agent':
        logger.info(f"conversation_summary: call {call.id} wrap-up is human-owned; skipping")
        return

    # Under the row lock: two finals at once would each fold into the notes
    # they read.
    call = Call.query.filter_by(id=call.id).with_for_update().populate_existing().one()
    if call.wrap_up_source == 'agent':
        db.session.rollback()
        return
    existing = (call.agent_notes or '').strip()
    notes = _fold_session_summary(call.id, existing, ended_at, summary_text)
    if notes is None:
        # Redis unavailable: append the summary unless it is already there.
        if summary_text in existing:
            db.session.rollback()
            return
        notes = f"{existing}\n\nAfter handoff to a human agent: {summary_text}" if existing else summary_text
    if notes == existing:
        db.session.rollback()
        return
    call.agent_notes = notes
    call.wrap_up_source = 'ai'
    db.session.commit()
    logger.info(
        f"conversation_summary -> wrap-up notes for call {call.id} "
        f"(combined={bool(existing)}, {len(summary_text)} chars)"
    )

    try:
        from app.services.callcenter_socketio import emit_call_update
        emit_call_update(call)
    except Exception as e:
        logger.warning(f"conversation_summary emit failed: {e}")


# Transcript text of the AI-to-human handoff marker row (speaker='system').
# Inserted by _process_utterance_event at the first human-agent utterance that
# follows AI utterances, so transcripts show where the human took over. The
# frontends render 'system' rows as a divider, and
# Transcription.get_full_transcript excludes them (nobody said this out loud).
HANDOFF_MARKER_TEXT = 'Human agent took over the call'


# Waiting for a person, or offered to one who has not joined.
_BEFORE_A_PERSON_JOINS = ('waiting', 'queued', 'assigned')


def _nobody_human_on_the_line_yet(call) -> bool:
    """A call the AI has handed on, with no person joined yet.

    The AI's last sentence is often delivered after the hand-off has been
    recorded, and would otherwise be labelled as the human agent's, with the
    "agent joined" divider drawn above it. Until someone joins, whatever is said
    on our side of such a call is not a person. A call that never had an AI,
    or that a person has already been on, is left as it was.
    """
    if call.status not in _BEFORE_A_PERSON_JOINS:
        return False
    from app.models import CallLeg
    kinds = {kind for (kind,) in db.session.query(CallLeg.leg_type).filter_by(call_id=call.id)}
    # A call a person has been on and sent back to the queue is waiting
    # too, and their last words can still arrive: those are a person's.
    return 'ai_agent' in kinds and 'human_agent' not in kinds


def _process_utterance_event(data, *, source: str) -> tuple:
    """Persist + emit a SignalWire transcription utterance event.

    Extracted from the ``/transcription`` webhook so the ``/sidecar/events``
    webhook can reuse the same handling: ``calling.ai_sidecar`` is a strict
    superset of ``calling.live_transcribe`` (confirmed by SignalWire) and
    emits the same utterance shape when ``live_events: true`` is in the
    start params. We want utterance events to flow through the same
    persist-then-socket-emit pipeline regardless of which webhook hears them
    first, so call history stays complete across coach attach/detach.

    Args:
        data: raw webhook JSON.
        source: 'transcription' or 'sidecar'. Names the logged event type
            and log lines, so we can tell which webhook a given utterance
            arrived through.

    Returns:
        Tuple of (handled: bool, status_string). ``handled=False`` means this
        wasn't a recognizable utterance event and the caller should keep
        processing other event kinds (relevant for the sidecar webhook,
        which multiplexes utterances with coaching events).
    """
    # Extract call_id from the nested structure
    call_info = data.get('call_info', {})
    call_id = call_info.get('call_id')

    # Check if this is an utterance (transcript) event
    utterance = data.get('utterance', {})

    if not call_id:
        # Try channel_data as fallback
        channel_data = data.get('channel_data', {})
        call_id = channel_data.get('call_id')

    logger.info(f"[{source}] Extracted - Call ID: {call_id}, Has utterance: {bool(utterance)}")

    # Log the webhook event (use call.id if we can find it)
    call = Call.find_by_sid(call_id) if call_id else None
    WebhookEvent.log_event(
        event_type=f"{source}_utterance" if source != 'transcription' else "transcription",
        payload=data,
        call_id=call.id if call else None
    )

    # Check for recording URL in channel_data
    channel_data = data.get('channel_data', {})
    swml_vars = channel_data.get('SWMLVars', {})
    recording_url = swml_vars.get('record_call_url')

    # Update call with recording URL if present: the whole call's recording,
    # in place of a Record-button clip kept there before it arrived (the
    # clip stays in recording_clips).
    clip_urls = [c.get('url') for c in (call.recording_clips or []) if isinstance(c, dict)] if call else []
    if call and recording_url and recording_url != call.recording_url and (
            not call.recording_url or call.recording_url in clip_urls):
        call.recording_url = recording_url
        db.session.commit()
        logger.info(f"Updated call {call_id} with recording URL: {recording_url}")
        # An open view may be playing the clip it replaced.
        from app.services.callcenter_socketio import emit_call_update
        emit_call_update(call)

    if not (utterance and call_id):
        return (False, 'no-utterance')

    # Extract transcript data from utterance
    utterance_id = str(utterance.get('utterance_id') or '')[:64] or None
    text = utterance.get('content', '')
    confidence = utterance.get('confidence', 0)
    role = utterance.get('role', 'unknown')
    language = utterance.get('lang', 'en-US')
    timestamp = utterance.get('timestamp', 0)

    # Check if transcription is final (not partial). With partial_events: False
    # in SWML we should only get final transcriptions, but check
    # ``final``/``is_final`` defensively just in case.
    is_final = utterance.get('final', utterance.get('is_final', True))

    # Skip partial transcriptions to avoid duplicates
    if not is_final:
        logger.debug(f"[{source}] Skipping partial transcription: '{text}'")
        return (True, 'skipped-partial')

    if not call:
        logger.warning(f"[{source}] Call not found for ID: {call_id}")
        return (True, 'no-call')

    # Get the next sequence number. Two lines of one call can arrive at the
    # same moment (caller and agent talking over each other), and both would
    # read the same last number. The call's row is locked until this line is
    # committed, so they are numbered one after the other.
    db.session.query(Call.id).filter_by(id=call.id).with_for_update().first()
    last_trans = db.session.query(Transcription).filter_by(
        call_id=call.id
    ).order_by(Transcription.sequence_number.desc()).first()
    sequence = (last_trans.sequence_number + 1) if last_trans else 0

    # Map role to speaker format expected by frontend. 'remote-caller' is
    # always the caller; the other side is whoever is handling the call right
    # now. The same live_transcribe session spans the AI-to-human handoff (it's
    # started once on the caller's A-leg and survives the conference join;
    # see queue_dispatch.enqueue_and_build_swml), so the decision must be made
    # per-utterance from Call.handler_type, never derived once per session.
    # handler_type, not whether an ai_agent CallLeg is still open, is the
    # authority for who is speaking now.
    if role == 'remote-caller':
        speaker = 'caller'
    elif call.handler_type == 'ai' or _nobody_human_on_the_line_yet(call):
        speaker = 'ai'
    else:
        speaker = 'agent'

    # AI-to-human handoff marker: when the first human-side utterance lands after
    # AI-side ones, insert a 'system' divider row ahead of it so the transcript
    # shows where the human picked up. Detecting the boundary from persisted
    # rows keeps this agnostic to which control path did the handoff (queue
    # take, direct takeover, conference join) and self-limiting: once the
    # marker exists, the previous non-caller row is 'system' or 'agent', so it
    # can't re-fire.
    handoff_marker = None
    if speaker == 'agent':
        prev_non_caller = db.session.query(Transcription).filter(
            Transcription.call_id == call.id,
            Transcription.speaker.in_(('ai', 'agent', 'system')),
        ).order_by(Transcription.sequence_number.desc()).first()
        if prev_non_caller is not None and prev_non_caller.speaker == 'ai':
            handoff_marker = Transcription(
                call_id=call.id,
                transcript=HANDOFF_MARKER_TEXT,
                is_final=True,
                sequence_number=sequence,
                speaker='system',
                language=language
            )
            db.session.add(handoff_marker)
            sequence += 1

    # Save transcription. An utterance delivered again (a retried event)
    # carries the same id, so the second copy is dropped here, or by the
    # unique index if both arrive at once.
    if utterance_id and (Transcription.query.execution_options(workspace_bypass=True)
                         .filter_by(utterance_id=utterance_id).first()) is not None:
        db.session.rollback()
        return (True, 'duplicate')
    transcription = Transcription(
        call_id=call.id,
        transcript=text,
        confidence=confidence,
        is_final=is_final,
        sequence_number=sequence,
        speaker=speaker,
        language=language,
        utterance_id=utterance_id,
    )
    db.session.add(transcription)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        logger.info(f"[{source}] utterance {utterance_id} for call {call.id} already stored")
        return (True, 'duplicate')

    logger.info(
        f"[{source}] Saved transcript: '{text}' "
        f"(confidence: {confidence}, role: {role}, speaker: {speaker})"
    )

    # Emit transcription to call room (all agents viewing this call have
    # joined this room). The handoff marker goes out first so live viewers see
    # the divider land in the same spot history readers will.
    if handoff_marker is not None:
        socketio.emit('transcription', {
            # The stored row's id: pages that re-read the transcript (after a
            # socket reconnect) reconcile live lines with it by this.
            'id': handoff_marker.id,
            'call_sid': call_id,
            'text': HANDOFF_MARKER_TEXT,
            'confidence': None,
            'is_final': True,
            'sequence': handoff_marker.sequence_number,
            'role': 'system',
            'speaker': 'system',
            'timestamp': timestamp
        }, room=call_id)
    transcription_data = {
        'id': transcription.id,
        'call_sid': call_id,
        'text': text,
        'confidence': confidence,
        'is_final': is_final,
        'sequence': sequence,
        'role': role,
        # 'caller' | 'ai' | 'agent', mapped from role and the current handler_type
        'speaker': speaker,
        'timestamp': timestamp
    }
    socketio.emit('transcription', transcription_data, room=call_id)
    logger.info(f"[{source}] Emitted transcription to call room {call_id}")

    # Agent Assist Factbook auto-mode. Best-effort;
    # failures must never break transcription persistence.
    if speaker == 'caller' and call.assigned_agent_id:
        try:
            _trigger_kb_auto_search_if_enabled(call, call_id)
        except Exception as e:
            logger.warning(f"[{source}] [Factbook auto] trigger failed: {e}")

    return (True, 'ok')


@webhooks_bp.route('/transcription', methods=['POST'])
@require_webhook_auth
def transcription():
    """Handle live transcription webhook from SignalWire.

    Persists and emits via ``_process_utterance_event``; same helper is reused
    by the sidecar webhook so utterances flow consistently regardless of
    which verb is currently transcribing the call.
    """
    try:
        data = request.get_json() if request.is_json else request.form.to_dict()

        # Log the complete JSON received
        logger.info("="*50)
        logger.info("WEBHOOK: /api/webhooks/transcription")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("="*50)

        # An agent's own line on a translated call (conferences.
        # _translate_agent_leg): its words belong to the call named in the
        # URL, and nothing else about that line is the call's.
        for_call = (request.args.get('for_call') or '').strip()
        if for_call:
            owner = Call.find_by_sid(for_call)
            said = _translated_utterance(data, None)
            if owner is not None and isinstance(said.get('utterance'), dict):
                # Shown as the agent said it: the rendering not in the
                # caller's language.
                said = _translated_utterance(data, owner.caller_language)
                _process_utterance_event(_agent_line_utterance(said, for_call), source='transcription')
            return jsonify({'status': 'ok', 'handled': 'agent_line'}), 200

        # The transcription's last event reports the call's end: a caller
        # parked with us who hung up during an announcement is closed here.
        _close_if_line_ended(data)

        # End-of-session AI summary (live_transcribe ai_summary:true) arrives here
        # as a calling.ai.transcribe.conversation_log event carrying
        # conversation_summary, not an utterance. Route it to the wrap-up.
        summary_text = _extract_conversation_summary(data)
        if summary_text:
            _apply_ai_wrapup_summary(data, summary_text)
            return jsonify({'status': 'ok', 'handled': 'conversation_summary'}), 200

        channel = data.get('channel_data') if isinstance(data.get('channel_data'), dict) else {}
        info = data.get('call_info') if isinstance(data.get('call_info'), dict) else {}
        spoken_on = Call.find_by_sid(channel.get('call_id') or info.get('call_id') or '')
        _process_utterance_event(
            _translated_utterance(data, spoken_on.caller_language if spoken_on else None),
            source='transcription')
        return jsonify({'status': 'ok'}), 200

    except Exception as e:
        logger.error(f"Error processing transcription webhook: {str(e)}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        return safe_error('Error processing transcription webhook', e, 500)


@webhooks_bp.route('/summary', methods=['POST'])
@require_webhook_auth
def summary():
    """Handle transcription summary webhook from SignalWire."""
    try:
        data = request.get_json() if request.is_json else request.form.to_dict()

        # Log the complete JSON received
        logger.info("="*50)
        logger.info("WEBHOOK: /api/webhooks/summary")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("="*50)

        # Extract call_id from various possible locations
        call_id = data.get('call_id')
        if not call_id and 'call_info' in data:
            call_id = data['call_info'].get('call_id')
        if not call_id and 'channel_data' in data:
            call_id = data['channel_data'].get('call_id')

        # Extract summary text
        summary_text = None
        if 'conversation_summary' in data:
            summary_text = data['conversation_summary']
        elif 'summary' in data:
            if isinstance(data['summary'], str):
                summary_text = data['summary']
            elif isinstance(data['summary'], dict):
                summary_text = data['summary'].get('text', data['summary'].get('content'))
        elif 'ai_summary' in data:
            summary_text = data['ai_summary']

        logger.info(f"Extracted - Call ID: {call_id}, Summary: {summary_text[:100] if summary_text else None}")

        # Find the call and save summary
        if call_id and summary_text:
            logger.info(f"Looking up call with ID: {call_id}")
            call = Call.find_by_sid(call_id)  # find_by_sid matches the SignalWire call_id
            if call:
                # Save summary to call
                call.summary = summary_text
                db.session.commit()
                logger.info(f"Saved summary for call {call_id} (DB ID: {call.id})")

                # Log the webhook event
                WebhookEvent.log_event(
                    event_type="summary_received",
                    payload=data,
                    call_id=call.id
                )

                # Emit summary to call-specific room only
                socketio.emit('summary', {
                    'call_sid': call_id,  # Frontend expects call_sid
                    'summary': summary_text
                }, room=call_id)
                logger.info(f"Emitted summary to room: {call_id}")

                # Also emit to user room for UI updates
                socketio.emit('summary', {
                    'call_sid': call_id,  # Frontend expects call_sid
                    'summary': summary_text
                }, room=str(call.user_id))
                logger.info(f"Emitted summary to user room: {call.user_id}")
            else:
                # Never create a Call row for an unknown call_id. The
                # payload (call_id and summary text) is caller-controlled,
                # so anyone holding the webhook credentials could otherwise
                # spray fabricated calls into the system, attributed to the
                # first admin. A real call has a Call row created by
                # /initial-call before the summary webhook fires; a missing
                # row means either the call never reached our SWML (so it
                # isn't ours) or row creation failed, which is a separate
                # bug to investigate.
                logger.warning(
                    f"Summary webhook received for unknown call_id={call_id}; "
                    f"refusing to fabricate a Call row. If this is a legitimate "
                    f"call, ensure /initial-call SWML created the Call before "
                    f"the AI session ended."
                )
                # Still log the event for the audit trail, with call_id=None
                # so it doesn't pretend to belong to a call row we don't have.
                WebhookEvent.log_event(
                    event_type="summary_orphan",
                    payload=data,
                    call_id=None,
                )
        else:
            logger.warning(f"Missing call_id ({call_id}) or summary in webhook data")

        return jsonify({'status': 'ok'}), 200

    except Exception as e:
        logger.error(f"Error processing summary webhook: {str(e)}")
        return safe_error('Error processing summary webhook', e, 500)


# What the agent sees for each tool the coach can call. Built-in sidecar tools
# (``sidecar_skip`` and anything else ``sidecar_``-prefixed) are the model's own
# bookkeeping and never shown. A tool missing here gets a generic label.
_COACH_TOOL_LABELS = {
    'lookup_kb': 'Knowledge base',
}

_COACH_ERROR_TEXT = {
    'tool_loop': 'Assist got stuck looking things up and skipped this turn.',
    'llm_error': "Assist couldn't reach its AI model and skipped this turn.",
    'webhook_http_failure': 'A lookup failed, so Assist skipped this turn.',
}

_KB_HEADER = re.compile(r'^Top \d+ knowledge-base facts for "(?P<query>.*)":\s*$')
_KB_FACT = re.compile(r'^- \[(?P<source>[^\]]*)\]\s*(?P<text>.*)$')


def _coach_tool_result_for_agent(name, response):
    """Turn a sidecar ``tool_result`` into what the agent's panel shows, or
    None when it shouldn't show at all. The sidecar reports the tool's raw
    HTTP reply (``{"response": "..."}`` as a string), and lookup_kb's text is
    a header plus ``- [source] fact`` lines; both are unwrapped here so the
    agent never sees tool names, JSON or that formatting."""
    if not name or name.startswith('sidecar_'):
        return None
    if name not in _COACH_TOOL_LABELS:
        # A business tool (assist_tools.py): its result is a panel in the
        # agent's widget, not raw JSON in the log.
        return None
    text = response
    if isinstance(text, str):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get('response'), str):
            text = parsed['response']
    elif isinstance(text, dict):
        text = text.get('response') if isinstance(text.get('response'), str) else ''
    else:
        text = ''
    text = (text or '').strip()
    if not text:
        return None

    query = None
    facts = []
    if name == 'lookup_kb':
        for line in text.splitlines():
            line = line.strip()
            header = _KB_HEADER.match(line)
            if header:
                query = header.group('query')
                continue
            fact = _KB_FACT.match(line)
            if fact:
                facts.append({'source': fact.group('source'), 'text': fact.group('text')})
    return {
        'label': _COACH_TOOL_LABELS.get(name, 'Lookup'),
        'query': query,
        'facts': facts,
        # Plain text for anything that isn't a fact list (no matches, an
        # unavailable search, an unlabelled tool).
        'text': '' if facts else text,
    }


def _pending_asks_key(call_sid):
    return f"coach_pending_asks:{call_sid}"


def _ask_by_id_key(call_sid, sidecar_ask_id):
    return f"coach_ask_by_id:{call_sid}:{sidecar_ask_id}"


def _pair_sidecar_ask(call_sid, sidecar_ask_id):
    """On ``ask_request``: file the oldest question coach_ask queued under the
    id the sidecar gave it, so the answer (which carries that id) finds it."""
    if not sidecar_ask_id:
        return
    try:
        from app.services.redis_service import get_redis_client
        r = get_redis_client()
        if r is None:
            return
        raw = r.lpop(_pending_asks_key(call_sid))
        if raw:
            r.set(_ask_by_id_key(call_sid, sidecar_ask_id), raw, ex=3600)
    except Exception as e:
        logger.warning(f"Sidecar ask pairing failed (non-fatal): {e}")


def _match_sidecar_answer(call_sid, sidecar_ask_id):
    """On ``ask_answer``: return ``(ask_id, question)`` from what coach_ask
    recorded. Uses the id pairing made at ``ask_request``; without one (that
    event missed), falls back to the oldest queued question. Returns the
    sidecar's id and no question when nothing matches."""
    try:
        from app.services.redis_service import get_redis_client
        r = get_redis_client()
        if r is None:
            return sidecar_ask_id, None
        raw = None
        if sidecar_ask_id:
            key = _ask_by_id_key(call_sid, sidecar_ask_id)
            raw = r.get(key)
            if raw:
                r.delete(key)
        if not raw:
            raw = r.lpop(_pending_asks_key(call_sid))
        if raw:
            try:
                pending = json.loads(raw)
                return pending.get('ask_id') or sidecar_ask_id, pending.get('question')
            except (TypeError, ValueError):
                pass
    except Exception as e:
        logger.warning(f"Sidecar answer matching failed (non-fatal): {e}")
    return sidecar_ask_id, None


@webhooks_bp.route('/sidecar/events', methods=['POST'])
@require_webhook_auth
def sidecar_events():
    """Consume `calling.ai.sidecar` events posted by the AI Coach sidecar.

    The sidecar posts its events to a backend URL. The sidecar verb
    (attached in ``app.services.coach``) configures this URL, and
    ``global_data`` rides on the start/stop/final events, with the call's
    row as the fallback for routing the resulting Socket.IO emit.

    Events arrive wrapped: ``{call_info, sidecar_event: {type, ...}}``
    (SignalWire's ai-sidecar callback reference). The ones the agent sees:
      - insight: advice the model produced; text in ``raw``
      - ask_answer: reply to /coach/ask; carries the sidecar's ``ask_id``
      - tool_result: what a lookup returned (``name``, ``response``)
      - error: ``error_reason``, e.g. tool_loop or llm_error
    ``ask_request`` pairs an ask id with our queued question, ``stop`` clears
    the attach record, and transcript utterances and the end-of-call summary
    take the same paths as /api/webhooks/transcription.

    Routing:
      - Emit ``coaching_suggestion`` to the call's call_sid room and to the
        agent's user-id room. The call room covers anyone watching the call
        live (admin observers); the user room covers the agent themselves if
        they happen not to be looking at the call view.
      - For ``ask_answer``, look up the question coach_ask queued in Redis
        (keyed by call_sid) and echo it back as ``matched_question``.
    """
    try:
        data = request.get_json() if request.is_json else request.form.to_dict()

        logger.info("=" * 50)
        logger.info("WEBHOOK: /api/webhooks/sidecar/events")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("=" * 50)

        # Coach events are wrapped:
        #   {"call_info": {...}, "sidecar_event": {"type": "...", ...}}
        # Transcription utterances use a different envelope ({"utterance":...,
        # "confidence":...}) handled by the fast-path below. call_info.call_id
        # is present on every shape, so route off that.
        call_info = data.get('call_info') or {}
        sidecar = data.get('sidecar_event')
        if not isinstance(sidecar, dict):
            sidecar = {}
        # global_data only rides start/stop/final events; per-turn events carry
        # just channel_data. Pull call_sid from wherever it's available.
        global_data = sidecar.get('global_data') or data.get('global_data') or {}
        call_sid = (
            global_data.get('call_sid')
            or call_info.get('call_id')
            or (sidecar.get('channel_data') or {}).get('call_id')
            or data.get('call_id')
        )

        # Persist for audit/replay whether or not we can route it: missing
        # global_data shouldn't lose the event.
        call = Call.find_by_sid(call_sid) if call_sid else None
        WebhookEvent.log_event(
            event_type="sidecar_event",
            payload=data,
            call_id=call.id if call else None,
        )

        # Utterance fast-path. ``calling.ai_sidecar`` is built on top of
        # ``calling.live_transcribe`` (confirmed by SignalWire) and emits the
        # same utterance event shape when ``live_events: true`` is in the
        # start params. When the sidecar is the active transcriber (we swap
        # them on coach attach to satisfy the "one transcriber per leg"
        # SignalWire constraint), utterance events arrive here instead of at
        # /api/webhooks/transcription. Forward to the shared helper so
        # the live transcription panel and call history stay populated while
        # coach is on.
        if data.get('utterance'):
            handled, _status = _process_utterance_event(data, source='sidecar')
            if handled:
                if _status not in ('duplicate', 'skipped-partial', 'no-call'):
                    # The sidecar evaluates on the customer's turns only; a
                    # workspace can have it look after the agent's as well.
                    from app.services.coach import conversation_moved_on, react_to_agent_line
                    # Someone spoke: Assist's next suggestion is a new one.
                    # By the call the line was saved to: this event can name it
                    # only in channel_data.
                    conversation_moved_on(
                        call_sid or (call.signalwire_call_sid if call is not None else None)
                        or (data.get('channel_data') or {}).get('call_id'))
                    from app.services import assist_tools as _assist_tools
                    _assist_tools.note_heard(
                        call_sid or (call.signalwire_call_sid if call is not None else None),
                        data.get('utterance'))
                    react_to_agent_line(call, data.get('utterance'))
                return jsonify({'status': 'ok', 'kind': 'utterance'}), 200

        # End-of-call summary. While the coach is attached the sidecar owns
        # the transcriber, so the conversation_log summary (requested with
        # params.ai_summary) arrives here instead of at /transcription. Same
        # wrap-up path as there.
        summary_text = _extract_conversation_summary(data)
        if summary_text:
            _apply_ai_wrapup_summary(data, summary_text)
            return jsonify({'status': 'ok', 'kind': 'conversation_summary'}), 200

        # The coach-event discriminator is ``sidecar_event.type`` (not a
        # top-level field). Types: start, turn, request, thought, tool_call,
        # tool_result, skip, insight, ask_request, ask_answer, action, error,
        # global_data_change, history_pruned, stop, final.
        kind = sidecar.get('type') or 'unknown'

        if kind == 'start' and call_sid:
            # The sidecar is up and can take a request. In auto it speaks
            # first: asked here, not at attach, which returns before the
            # sidecar exists and whose request would be lost.
            from app.services.coach import send_opening_suggestion
            send_opening_suggestion(
                call, global_data.get('agent_user_id') or (call.assigned_agent_id if call else None),
                global_data.get('coach_mode') or '',
                generation=global_data.get('coach_generation') or '')
            return jsonify({'status': 'ok', 'kind': kind}), 200

        if kind == 'stop' and call_sid:
            # The sidecar is gone (detach, or the call ended): forget its
            # attach record so the agent's panel shows Off. Only its own
            # record: during a mode switch this stop can arrive after the
            # replacement was recorded. stop carries global_data, which
            # carries the attach generation; a stop without one only clears a
            # record that has none either.
            from app.services.coach import (
                clear_attached_state, get_attached_state, mode_change_in_progress,
            )
            clear_attached_state(call_sid, generation=global_data.get('coach_generation') or '')
            # With no sidecar left and none on its way (a change of mode
            # stops one to start the next), what it had open or prepared is
            # over too: the call ended, or Assist was stopped.
            if call is not None and not get_attached_state(call_sid) and not mode_change_in_progress(call_sid):
                from app.services import assist_tools
                # Only that sidecar's: a stop reported late must not take
                # the next one's work with it.
                assist_tools.clear_panels(
                    call, generation=global_data.get('coach_generation') or None,
                    agent_id=global_data.get('agent_user_id'))
            return jsonify({'status': 'ok', 'kind': kind}), 200

        if kind == 'ask_request' and call_sid:
            # The sidecar accepted one of our asks and gave it an id that its
            # answer will carry. Pair that id with the oldest question we
            # sent (asks are answered in order).
            _pair_sidecar_ask(call_sid, sidecar.get('ask_id'))
            return jsonify({'status': 'ok', 'kind': kind}), 200

        # An evaluation asked for after the agent's line (the workspace's
        # "react when the agent speaks" setting) is for tools only. It ends
        # when the customer speaks or the model skips; advice that comes out
        # of it is dropped further down.
        if call_sid and (kind == 'skip' or (kind == 'turn' and sidecar.get('customer_text'))):
            from app.services.coach import end_agent_turn
            end_agent_turn(call_sid)

        # Agent-facing kinds: ``insight`` (advice the model produced),
        # ``ask_answer`` (reply to /coach/ask), ``tool_result`` (what a
        # lookup returned, so the agent sees the facts, not only the model's
        # paraphrase) and ``error`` (why the coach went quiet). Everything
        # else is observability: persisted above, never pushed to the agent.
        # (Transcription is handled by the utterance fast-path, not ``turn``.)
        if kind not in ('insight', 'ask_answer', 'tool_result', 'error'):
            return jsonify({'status': 'ok', 'kind': kind}), 200

        # Routing context. agent_user_id/queue_slug only ride global_data
        # (start/stop/final events); per-turn insight events don't carry it,
        # so fall back to the call's assigned agent for the user-room emit.
        agent_user_id = global_data.get('agent_user_id') or (
            call.assigned_agent_id if call else None
        )
        queue_slug = global_data.get('queue_slug') or (
            call.queue_id if call else None
        )
        coach_mode = global_data.get('coach_mode')
        coach_intensity = global_data.get('coach_intensity')

        # Advice text. Per the spec ``insight`` carries it under ``raw``; read
        # str or structured defensively, and keep the ask_answer slots. Every
        # event is persisted to webhook_events, so the layout can be checked
        # against real payloads.
        raw_field = sidecar.get('raw')
        suggestion_text = (
            (raw_field if isinstance(raw_field, str) else None)
            or (raw_field.get('response') if isinstance(raw_field, dict) else None)
            or (raw_field.get('text') if isinstance(raw_field, dict) else None)
            or (raw_field.get('content') if isinstance(raw_field, dict) else None)
            or sidecar.get('insight')
            or sidecar.get('suggestion')
            or sidecar.get('answer')
            or sidecar.get('text')
            or sidecar.get('message')
            or (sidecar.get('content') if isinstance(sidecar.get('content'), str) else None)
            or ''
        )

        # Advice that answers an agent request starts with the request's tag
        # (coach prompt rule 7). Strip it from what the agent reads and pass
        # it on so the panel can pair the answer with the request.
        request_id = None
        if kind in ('insight', 'ask_answer'):
            from app.services.coach import split_answer_tag
            request_id, suggestion_text = split_answer_tag(suggestion_text)
            if kind == 'insight' and not request_id and call_sid:
                from app.services.coach import end_agent_turn
                if end_agent_turn(call_sid):
                    # Said right after the agent spoke: not shown.
                    return jsonify({'status': 'ok', 'kind': kind, 'shown': False}), 200

        tool_card = None
        if kind == 'tool_result':
            tool_card = _coach_tool_result_for_agent(sidecar.get('name'), sidecar.get('response'))
            if tool_card is None:
                return jsonify({'status': 'ok', 'kind': kind, 'shown': False}), 200
            suggestion_text = tool_card['text']
        elif kind == 'error':
            reason = sidecar.get('error_reason') or sidecar.get('reason') or 'unknown'
            logger.warning(f"Sidecar error on call {call_sid}: {reason}")
            suggestion_text = _COACH_ERROR_TEXT.get(
                reason, 'Assist ran into a problem and skipped this turn.',
            )

        # Pair an answer with the question that prompted it. ask_id is the
        # sidecar's id for the ask (also on its ask_request event); the id
        # and question we return are the ones coach_ask recorded, which is
        # what the agent's panel knows.
        ask_id = sidecar.get('ask_id') or sidecar.get('correlation_id')
        matched_question: Optional[str] = None
        if kind == 'ask_answer' and call_sid:
            ask_id, matched_question = _match_sidecar_answer(call_sid, ask_id)

        event_id = uuid.uuid4().hex
        # A suggestion that follows another with nothing said in between is
        # its revision (coach.advice_shown): the rail swaps it in. An answer
        # to something the agent asked is its own entry.
        replaces = None
        if kind == 'insight' and not request_id and call_sid and suggestion_text:
            from app.services.coach import advice_shown
            replaces = advice_shown(call_sid, event_id)
        emit_payload = {
            # This is sent to the call's room and to the agent's own, and the
            # agent's page is in both: the id lets it keep one.
            'event_id': event_id,
            'replaces': replaces,
            'call_sid': call_sid,
            'agent_user_id': agent_user_id,
            'queue_slug': queue_slug,
            'coach_mode': coach_mode,
            'coach_intensity': coach_intensity,
            'kind': kind,
            'text': suggestion_text,
            'ask_id': ask_id,
            # Echo the matched agent question back when FIFO correlated, so the
            # UI can pair it with the agent's optimistic "You asked" bubble.
            'matched_question': matched_question,
            # The agent request this advice answers (see above), if any.
            'request_id': request_id,
            # tool_result only: the card the agent sees (label, what was
            # searched, the facts found).
            'tool_label': tool_card['label'] if tool_card else None,
            'tool_query': tool_card['query'] if tool_card else None,
            'tool_facts': tool_card['facts'] if tool_card else None,
            'timestamp': sidecar.get('ts') or data.get('timestamp'),
            # Raw kept on the payload for debugging; the frontend ignores it
            # unless the developer console is open.
            'raw': data,
        }

        if call_sid:
            socketio.emit('coaching_suggestion', emit_payload, room=call_sid)
            logger.info(
                f"Emitted coaching_suggestion ({kind}) to call room {call_sid}"
            )
        if agent_user_id:
            socketio.emit('coaching_suggestion', emit_payload, room=str(agent_user_id))
            logger.info(
                f"Emitted coaching_suggestion ({kind}) to agent room {agent_user_id}"
            )
        if not call_sid and not agent_user_id:
            logger.warning(
                "Sidecar event arrived with no call_sid or agent_user_id in "
                "global_data; logged but not emitted."
            )

        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        logger.error(f"Error processing sidecar events webhook: {str(e)}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        # Return 200 anyway: SignalWire retries on 5xx and we don't want a
        # bug in our parser to cause repeated re-deliveries.
        return jsonify({'status': 'error', 'message': 'event not processed'}), 200


@webhooks_bp.route('/coach/lookup_kb', methods=['POST'])
@require_webhook_auth
def coach_lookup_kb():
    """SWAIG tool endpoint: the AI Coach sidecar calls this to fetch KB facts.

    Defined as a SWAIG ``function`` in :func:`app.services.coach.build_sidecar_start_params`,
    pointed at this URL via ``web_hook_url``. The sidecar invokes it when its
    prompt determines that a knowledge-base lookup would help the agent.

    Input shape (SWAIG ``function_call`` payload; keys vary slightly across
    SignalWire releases, so we read defensively):
      {
        "function": "lookup_kb",
        "argument": {"parsed": [{"query": "...", "top_k": 3}]}
                or "arguments": {"query": "...", "top_k": 3}
                or top-level "query"/"top_k"
        "global_data": {agent_user_id, queue_slug, ...}  // from coach.py
      }

    Returns SWAIG response: ``{response: "<text fed back to the sidecar>"}``.
    The sidecar then folds the response into its next suggestion.
    """
    import requests as http_requests

    try:
        data = request.get_json(silent=True) or {}
        logger.info("=" * 50)
        logger.info("WEBHOOK: /api/webhooks/coach/lookup_kb")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("=" * 50)

        # SWAIG payload shape isn't 100% stable across SignalWire releases.
        # Try the documented "argument.parsed[0]" path first, then a flat
        # "arguments" dict, then top-level keys as last resort.
        args = {}
        argument = data.get('argument') or {}
        parsed = argument.get('parsed') if isinstance(argument, dict) else None
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            args = parsed[0]
        elif isinstance(data.get('arguments'), dict):
            args = data['arguments']
        elif isinstance(argument, dict) and 'query' in argument:
            args = argument
        else:
            args = {'query': data.get('query'), 'top_k': data.get('top_k')}

        query = (args.get('query') or '').strip()
        top_k = args.get('top_k') or 3
        if not isinstance(top_k, int) or top_k < 1 or top_k > 10:
            top_k = 3

        if not query:
            return jsonify({
                'response': 'No query provided. Ask the agent for clarification.',
            }), 200

        # Choose the collection from the call's queue (same derivation as the
        # Factbook auto-search). global_data carries call_db_id + queue_slug
        # from coach.py; the Call row is the trusted workspace anchor. This
        # is a public webhook, so nothing else in the payload picks a tenant.
        global_data = data.get('global_data') or {}
        collection_name = DEFAULT_KB_COLLECTION
        call_db_id = global_data.get('call_db_id')
        if isinstance(call_db_id, int) or (isinstance(call_db_id, str) and call_db_id.isdigit()):
            kb_call = db.session.get(Call, int(call_db_id))
            if kb_call is not None:
                queue_slug = global_data.get('queue_slug') or kb_call.queue_id
                collection_name = kb_collection_for_queue(
                    queue_slug, kb_call.workspace_id)

        ai_agents_url = os.getenv('AI_AGENTS_ADMIN_URL', 'http://ai-agents:8081')
        try:
            resp = http_requests.post(
                f"{ai_agents_url}/search",
                # The admin API is authenticated; without these creds this
                # lookup 401s.
                auth=internal_service_auth(),
                json={
                    'collection_name': collection_name,
                    'query': query,
                    'top_k': top_k,
                },
                timeout=10,
            )
        except http_requests.RequestException as exc:
            logger.warning(f"[Coach lookup_kb] /search request failed: {exc}")
            return jsonify({
                'response': 'Knowledge base is temporarily unavailable.',
            }), 200

        if not resp.ok:
            return jsonify({
                'response': 'Knowledge base returned an error. Skipping this lookup.',
            }), 200

        payload = resp.json()
        results = payload.get('results') or []
        if not results:
            return jsonify({
                'response': f'No matching facts in the knowledge base for "{query}".',
            }), 200

        # Compose a concise summary back to the sidecar. Keep it short: the
        # sidecar's own prompt budget is finite and the agent only sees the
        # sidecar's distilled suggestion, not these raw chunks.
        lines = []
        for r in results[:top_k]:
            content = (r.get('content') or '').strip().replace('\n', ' ')
            if len(content) > 220:
                content = content[:220].rsplit(' ', 1)[0] + '…'
            source = r.get('filename') or r.get('section') or 'unknown'
            lines.append(f"- [{source}] {content}")
        body = (
            f"Top {len(lines)} knowledge-base facts for \"{query}\":\n"
            + "\n".join(lines)
        )

        return jsonify({'response': body}), 200
    except Exception as e:
        logger.error(f"Error in coach lookup_kb: {e}")
        # Return a soft error to the sidecar so it doesn't crash the suggestion.
        return jsonify({
            'response': 'Knowledge base lookup encountered an internal error.',
        }), 200


@webhooks_bp.route('/coach/tool', methods=['POST'])
@require_webhook_auth
def coach_tool():
    """SWAIG endpoint for the tools Assist gets from MCP gateways.

    Every such tool points here (``app.services.assist_tools``); ``function``
    says which one. A lookup runs and opens a panel in the agent's widget; a
    tool that changes something is kept as a panel waiting for the agent's
    confirm. The reply is the text the sidecar reads back, always a 200: a
    failure must read as "that did not work", not end the sidecar's turn.
    """
    try:
        data = request.get_json(silent=True) or {}
        logger.info("WEBHOOK: /api/webhooks/coach/tool %s", request_summary(request, data))

        function = data.get('function')
        argument = data.get('argument') or {}
        parsed = argument.get('parsed') if isinstance(argument, dict) else None
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
            args = parsed[0]
        elif isinstance(data.get('arguments'), dict):
            args = data['arguments']
        else:
            args = {}

        # The Call row is the trusted anchor for the workspace, as in
        # lookup_kb: global_data carries its id from our own attach.
        global_data = data.get('global_data') or {}
        call = None
        call_db_id = global_data.get('call_db_id')
        if isinstance(call_db_id, int) or (isinstance(call_db_id, str) and call_db_id.isdigit()):
            call = db.session.get(Call, int(call_db_id))
        if call is None and data.get('call_id'):
            call = Call.find_by_sid(data['call_id'])
        if call is None or not isinstance(function, str) or not function:
            return jsonify({'response': 'That tool is not available on this call.'}), 200

        from app.services import assist_tools
        # The attach this request comes from: one that has been stopped or
        # replaced since gets nothing done.
        generation = global_data.get('coach_generation') or None
        return jsonify({'response': assist_tools.run_for_sidecar(
            call, function, args, generation=generation if isinstance(generation, str) else None)}), 200
    except Exception as e:
        logger.error(f"Error in coach tool: {e}")
        return jsonify({'response': 'That tool ran into an internal error. Carry on without it.'}), 200


@webhooks_bp.route('/post-prompt', methods=['POST'])
@require_webhook_auth
def post_prompt():
    """
    Handle post_prompt webhook from SignalWire AI agents.
    This receives structured data after a call ends including:
    - post_prompt_data: The AI's analysis/summary of the conversation
    - global_data: Data collected during the call
    - caller info: phone number, name, etc.
    """
    try:
        data = request.get_json() if request.is_json else request.form.to_dict()

        # Log the complete JSON received
        logger.info("="*50)
        logger.info("WEBHOOK: /api/webhooks/post-prompt")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("="*50)

        # Persist the raw payload for offline debugging (most-recent + history).
        # captures/postprompt-latest.json + captures/postprompt.jsonl
        capture_webhook_payload('postprompt', data)

        # Extract key fields from the post_prompt payload
        app_name = data.get('app_name')
        call_id = data.get('call_id')
        ai_session_id = data.get('ai_session_id')
        caller_id_name = data.get('caller_id_name')
        caller_id_num = data.get('caller_id_num')

        # Post prompt data (the AI's structured response)
        post_prompt_data = data.get('post_prompt_data', {})
        raw_summary = post_prompt_data.get('raw')
        parsed_summary = post_prompt_data.get('parsed', [])

        # Global data collected during the call
        global_data = data.get('global_data', {})

        logger.info(f"Post-prompt received from {app_name} for call {call_id}")
        logger.info(f"Caller: {caller_id_name} ({caller_id_num})")
        logger.info(f"Global data keys: {list(global_data.keys())}")

        # Find the call in database.
        # FOR UPDATE: concurrent post-prompts (triage + specialist
        # sessions of one call can end near-simultaneously) and the human
        # wrap-up PUT all read-merge-write the same JSON/wrap-up columns;
        # the row lock serializes them. SQLite (tests) ignores it.
        call = (
            db.session.query(Call)
            .filter_by(signalwire_call_sid=call_id)
            .with_for_update()
            .first()
        ) if call_id else None

        # The URL's signature covers the path alone; this handler rewrites
        # the call's AI context and wrap-up and can end it, so the URL must
        # also carry that call's own token.
        from app.utils.webhook_auth import callback_names_call
        if call and not callback_names_call(call.id):
            db.session.rollback()
            logger.warning(
                "post-prompt refused for call %s (db id %s): no valid token "
                "for that call on the URL", call_id, call.id)
            return jsonify({'error': 'invalid call token'}), 403

        if call:
            # Update call with post_prompt data
            # Merge global_data into ai_context
            existing_context = json.loads(call.ai_context) if call.ai_context else {}
            merged_context = {**existing_context, **global_data}

            # Add parsed summary if available. ai_assessment is initialized
            # outside the block so the unconditional `if ai_assessment:` outcome
            # check further down can never raise NameError on an empty parsed array.
            ai_assessment = {}
            if parsed_summary and len(parsed_summary) > 0:
                merged_context['parsed_summary'] = parsed_summary[0]

                # AI-emitted disposition + post_mortem auto-fill the
                # wrap-up fields so the panel shows them pre-populated. Human
                # agents can still edit. We only set when empty so a manual
                # value (or an earlier AI pass) is never clobbered.
                ai_assessment = parsed_summary[0] if isinstance(parsed_summary[0], dict) else {}
                ai_filled_wrapup = False
                raw_disp = (ai_assessment.get('disposition') or '').strip()
                # Latest AI session wins (the specialist's 'resolved'
                # must beat triage's 'transferred'), but a human's saved
                # disposition (wrap_up_source='agent') is never overwritten.
                if raw_disp and (
                    not call.disposition_code or call.wrap_up_source != 'agent'
                ):
                    # Validate against the canonical list: the LLM is told to
                    # pick from it but might make one up.
                    from app.api.calls import DISPOSITION_CODE_SET
                    if raw_disp in DISPOSITION_CODE_SET:
                        call.disposition_code = raw_disp
                        ai_filled_wrapup = True
                        logger.info(
                            f"post_prompt: AI disposition auto-set call {call.id} -> {raw_disp!r}"
                        )
                    else:
                        logger.warning(
                            f"post_prompt: AI emitted unknown disposition {raw_disp!r} "
                            f"for call {call.id}; ignoring"
                        )
                post_mortem = (ai_assessment.get('post_mortem') or '').strip()
                if post_mortem:
                    if not call.agent_notes:
                        call.agent_notes = post_mortem
                        ai_filled_wrapup = True
                        logger.info(
                            f"post_prompt: AI post_mortem auto-filled into agent_notes "
                            f"for call {call.id} ({len(post_mortem)} chars)"
                        )
                    elif (
                        call.wrap_up_source != 'agent'
                        and post_mortem not in call.agent_notes
                    ):
                        # A second AI session (specialist after triage) is
                        # appended with a label rather than dropped; a
                        # human-owned note is never touched.
                        call.agent_notes = (
                            f"{call.agent_notes}\n\n[{app_name or 'AI session'}] {post_mortem}"
                        )
                        ai_filled_wrapup = True
                # Explicit provenance for the "Captured by AI" badge, stamped
                # only when we actually auto-filled this pass and a human hasn't
                # already claimed the wrap-up.
                if ai_filled_wrapup and not call.wrap_up_source:
                    call.wrap_up_source = 'ai'

            # A call can get post-prompts from both the receptionist and
            # a specialist. Keep every session's structured assessment keyed
            # by agent (parsed_summary stays last-write for compatibility).
            if parsed_summary and len(parsed_summary) > 0:
                sessions = merged_context.get('session_summaries') or {}
                # The same agent can produce more than one session on
                # a call (hand-back flows), so uniquify instead of overwriting.
                session_key = app_name or f"session-{len(sessions) + 1}"
                if session_key in sessions:
                    suffix = str(ai_session_id)[:8] if ai_session_id else str(len(sessions) + 1)
                    session_key = f"{session_key}#{suffix}"
                sessions[session_key] = parsed_summary[0]
                merged_context['session_summaries'] = sessions
            call.ai_context = json.dumps(merged_context)

            # Per-call language safety net. The set_caller_language tool
            # writes the language through in real time (/api/calls/<id>/
            # caller-language), and the enqueue path writes it for calls
            # routed to a human queue; this back-fills the rest, where that
            # POST failed or the tool never fired. The tool-written
            # global_data value wins over the post-prompt LLM's assessment,
            # and both go through normalize_language (model output is
            # unverified input).
            from app.services.call_language import normalize_language
            back_filled_language = None
            if not call.caller_language:
                learned_language = (
                    normalize_language(merged_context.get('caller_language'))
                    or normalize_language(ai_assessment.get('caller_language'))
                )
                if learned_language:
                    call.caller_language = learned_language
                    back_filled_language = learned_language
                    logger.info(
                        f"post_prompt: seeded caller_language={learned_language} "
                        f"for call {call.id}"
                    )

            # Prose summary: first writer keeps the field; later AI sessions
            # append a labeled section instead of being dropped.
            if raw_summary:
                if not call.summary:
                    call.summary = raw_summary
                elif raw_summary.strip() and raw_summary.strip() not in call.summary:
                    call.summary = (
                        f"{call.summary}\n\n[{app_name or 'AI session'}]\n{raw_summary}"
                    )

            # Lift learned identity to the Contact so AI-only calls update
            # durable memory too, with the same no-clobber rules as the
            # queue-route writer (shared helper). Deliberately never writes
            # Contact.notes.
            if call.contact_id:
                try:
                    from app.models import Contact
                    from app.services.contact_enrichment import (
                        apply_learned_contact_fields,
                    )
                    # Lock the contact row too: enrichment is a
                    # read-check-write (no-clobber) sequence.
                    contact = (
                        db.session.query(Contact)
                        .filter_by(id=call.contact_id)
                        .with_for_update()
                        .first()
                    )
                    # Refuse cross-workspace enrichment through a
                    # mis-bound contact_id.
                    if contact is not None and contact.workspace_id != call.workspace_id:
                        logger.warning(
                            "post_prompt: call %s bound to foreign-workspace "
                            "contact %s: skipping enrichment", call.id, contact.id,
                        )
                        contact = None
                    if contact is not None and apply_learned_contact_fields(
                        contact,
                        {
                            'customer_name': (
                                ai_assessment.get('customer_name')
                                or merged_context.get('customer_name')
                            ),
                            'company': (
                                ai_assessment.get('company')
                                or merged_context.get('company')
                            ),
                            'caller_language': (
                                call.caller_language
                                # Normalized: raw model output ('Spanish',
                                # 'null') must not become the contact's
                                # durable preferred_language.
                                or normalize_language(
                                    merged_context.get('caller_language')
                                )
                            ),
                        },
                    ):
                        logger.info(
                            f"post_prompt: contact {contact.id} enriched from AI summary"
                        )
                    # Digest/index regeneration happens at the end of the
                    # handler: at this point the outcome routing below may
                    # not have made the call terminal yet, and the AI-only
                    # self-ended path would be skipped.
                except Exception as e:
                    logger.warning(
                        f"post_prompt: contact enrichment failed (non-fatal): {e}"
                    )

            # The call is deliberately left in the queue zset here.
            # /post-prompt is an AI-session-ended hook, not a call-end hook:
            # a caller handed to a human is still on the line, and
            # push-dispatch reads the zset to find candidates when an agent
            # goes Available. Removing it would leave a 'waiting' call that
            # only manual Take (which looks up by Call.id) could reach.

            # post_prompt fires when the AI conversation ends, not necessarily
            # when the phone call ends, and for inbound SWML calls no
            # call-status webhook ever comes (see call_watchdog docstring). A
            # caller who hangs up on the AI is reported by the ai verb's
            # hangup_hook instead (/api/internal/caller-hung-up closes the
            # call; it takes the same row lock as this handler, so the two
            # serialize). Route on the session outcome, corroborated by hard
            # state:
            #   - handed to another AI agent: leave status alone; that
            #     session posts its own post_prompt when it ends
            #   - handed to a human queue: leave status alone; /route sets
            #     'waiting' so push-dispatch and manual Take can pick it up
            #   - this session's tool log shows a transfer: leave status to
            #     the receiving side, whatever the model's outcome says
            #   - anything else (abandoned/resolved/hangup) with no assigned
            #     agent and no live conference: the call is over, so close
            #     it now instead of letting it haunt the dashboard as a
            #     phantom queue entry until the watchdog cap.
            outcome = ''
            if ai_assessment:
                outcome = str(ai_assessment.get('outcome') or '').lower()

            if call.status in ('answered', 'ai_active', 'waiting'):
                if 'transferred_to_ai' in outcome:
                    logger.info(
                        f"Call {call_id} AI session ended via AI->AI handoff: "
                        f"status untouched ({call.status})"
                    )
                elif 'human' in outcome:
                    # The outcome field is model output, so it never drives
                    # call state. When a human transfer really happened,
                    # /route (concurrent with this post-prompt) sets
                    # status='waiting', queue_id and conference_name itself.
                    # The model can also mislabel an AI-specialist handoff
                    # as "transferred_to_human"; writing 'waiting' here would
                    # then park a never-queued call in a phantom 'waiting',
                    # which the next session's close would classify
                    # 'abandoned_in_queue'. Leave status to hard state;
                    # record the claim in the log only.
                    logger.info(
                        f"Call {call_id} AI session ended, model reports "
                        f"human handoff: leaving status to hard state "
                        f"({call.status}); /route owns the 'waiting' flip"
                    )
                elif _session_handed_call_on(data):
                    # Hard state beats the model's label: this session's own
                    # tool log shows it returned a transfer, so the caller is
                    # with the next AI agent or on the way to /route, whichever
                    # owns the status from here. Closing now would hang up on
                    # a live caller (see _session_handed_call_on).
                    logger.warning(
                        f"Call {call_id} AI session ended by handing the caller on "
                        f"(tool log shows a transfer; model outcome={outcome!r}): "
                        f"status left to the receiving side ({call.status})"
                    )
                elif not call.assigned_agent_id and not call.conference_name:
                    call.update_status('ended')
                    # Its legs too. The hangup hook closes them when it gets
                    # here first; when this does, the hook finds the call
                    # already ended and leaves it, so without this the AI's
                    # leg would stay open on a finished call.
                    from app.models import CallLeg
                    CallLeg.end_all_open(call.id, reason='hangup')
                    logger.info(
                        f"Call {call_id} AI session ended (outcome={outcome!r}, "
                        f"no agent/conference): call closed"
                    )

            db.session.commit()
            logger.info(f"Updated call {call.id} with post_prompt data (status: {call.status})")

            # If the language back-fill just learned the language of a call
            # that is still live (AI-to-AI transfer chains: the triage session's
            # post-prompt lands while the specialist is mid-conversation),
            # restart transcription now so the rest of the call transcribes
            # in the right language instead of staying garbled en-US.
            # Post-outcome-routing status guard: a call this handler just
            # closed, or parked 'waiting' for a human, is not restarted.
            if back_filled_language and call.status in ('answered', 'ai_active'):
                try:
                    from app.services.call_language import (
                        restart_ai_leg_transcription,
                    )
                    from app.utils.url_utils import get_base_url
                    restart_ai_leg_transcription(call, base_url=get_base_url())
                except Exception as e:
                    logger.warning(
                        f"post_prompt: transcription language restart failed "
                        f"(non-fatal) for call {call.id}: {e}"
                    )

            # Memory finalization runs after the outcome routing above: an
            # AI-only call this handler itself just closed (the path
            # that never gets a separate call-status webhook) is terminal by
            # now, so its digest/index/stats land. Idempotent with the
            # call-status finalizer in either arrival order.
            from app.services.contact_enrichment import finalize_call_memory
            finalize_call_memory(call)

            # Log the webhook event
            WebhookEvent.log_event(
                event_type="post_prompt_received",
                payload=data,
                call_id=call.id
            )

            # Event Stream `ai_tool_call` backfill. The platform lists every
            # tool the model invoked this session, with parsed arguments, in
            # swaig_log, and post_prompt fires at the end of every AI session,
            # so this is the source that needs no flags on either deployment
            # shape.
            #
            # Order matters: this runs before the emit_call_update below. On
            # a call this handler just closed (AI-only, no separate
            # call-status webhook), that update carries a terminal status,
            # and the desktop drops terminal calls from activeCalls, which
            # unmounts the panel these events render in. Emitted after, they
            # arrive at a dead component. Each one is also persisted (see
            # _emit_swaig_tool_call) so Call Detail can show them once the
            # live panel is gone either way.
            swaig_log = data.get('swaig_log')
            if isinstance(swaig_log, list):
                emitted = sum(
                    1 for entry in swaig_log
                    if _emit_swaig_tool_call(entry, source='post_prompt',
                                             call=call)
                )
                if emitted:
                    logger.info(
                        f"post_prompt: emitted {emitted} ai_tool_call "
                        f"event(s) for call {call.id}"
                    )

            # Emit call_update so frontend sees the status change
            from app.services.callcenter_socketio import emit_call_update
            emit_call_update(call)

            # Only emit call_ended if the call is actually ended/completed
            # If status is 'waiting', the call is still active and should stay in the queue
            if call.status in ('ended', 'completed'):
                from app.services.ws_rooms import workspace_room
                call_ended_data = {
                    'callId': call.id,
                    'call_sid': call_id,
                    'reset_ui': True
                }
                socketio.emit('call_ended', call_ended_data,
                              room=workspace_room(call.workspace_id))

            # Also emit to call room
            socketio.emit('post_prompt_received', {
                'call_id': call.id,
                'call_sid': call_id,
                'ai_context': merged_context,
                'summary': call.summary
            }, room=call_id)

        else:
            logger.warning(f"Call not found for post_prompt: {call_id}")
            # Log anyway for debugging
            WebhookEvent.log_event(
                event_type="post_prompt_orphaned",
                payload=data,
                call_id=None
            )

        return jsonify({'status': 'ok'}), 200

    except Exception as e:
        logger.error(f"Error processing post_prompt webhook: {str(e)}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        return safe_error('Error processing post_prompt webhook', e, 500)


@webhooks_bp.route('/debug-events', methods=['POST'])
@require_webhook_auth
def debug_events():
    """Capture SWAIG debug webhook events to file for offline diagnosis.

    The agents only point SignalWire at this endpoint when
    DEBUG_WEBHOOK_ENABLED=true (see ai-agents/main_agent.py:capture_base_url).
    At debug_webhook_level=2 the platform POSTs many events per call (LLM
    request/response, step/context changes, fillers, conversation_add), so we
    deliberately keep this light: stream each event to
    captures/debug-events.jsonl and skip DB work on all of them except the
    handful of ``swaig_call`` (tool invocation) events, which additionally
    emit an ``ai_tool_call`` to the live Event Stream. Inspect the file after a
    test call to see exactly what the agent did, turn by turn: a burst of
    step_change/filler events, for example, is the "skips to the final step
    and spams fillers" symptom, and the llm_request/llm_response pair shows
    why the model jumped.
    """
    try:
        data = request.get_json(silent=True)
        if data is None:
            data = request.form.to_dict() if request.form else {}
        # The event name is the payload's own non-`call_info` key
        # (`swaig_call`, `llm_response`, `conversation_add`, ...); there is no
        # 'label' or 'action' field.
        call_info = data.get('call_info') or {}
        event_type = next((k for k in data if k != 'call_info'), 'unknown')
        call_id = data.get('call_id') or call_info.get('call_id')
        # Stream only: the "latest single event" isn't useful; the sequence is.
        capture_webhook_payload('debug-events', data, latest=False)
        logger.info(f"DEBUG EVENT [{event_type}] call={call_id}")

        # A `swaig_call` is a tool invocation: surface it on the live Event
        # Stream. Only ~6 of ~290 events per call are swaig_calls, so the one
        # sid lookup each costs does not reintroduce the per-event DB work
        # this handler deliberately avoids.
        if isinstance(data.get('swaig_call'), dict):
            _emit_swaig_tool_call(data['swaig_call'], source='debug_events')
        return jsonify({'status': 'ok'}), 200
    except Exception as e:
        logger.error(f"Error processing debug webhook: {e}")
        return safe_error('Error processing debug webhook', e, 500)


@webhooks_bp.route('/recording', methods=['POST'])
@require_webhook_auth
def recording():
    """Handle recording webhook from SignalWire."""
    try:
        data = request.form.to_dict() if request.form else request.get_json()

        # Log the complete JSON received
        logger.info("="*50)
        logger.info("WEBHOOK: /api/webhooks/recording")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("="*50)

        # Extract from nested params if present (SWML format)
        if 'params' in data:
            params = data['params']
            call_id = params.get('call_id')
            recording_url = params.get('url')
            recording_sid = params.get('recording_id')
        else:
            # Flat cXML / Twilio-style format
            call_id = data.get('CallSid') or data.get('call_sid') or data.get('call_id')
            recording_url = data.get('RecordingUrl') or data.get('recording_url')
            recording_sid = data.get('RecordingSid') or data.get('recording_sid')

        logger.info(f"Extracted - Call ID: {call_id}, Recording URL: {recording_url}")

        # Look up the Call row so we can persist the URL and log the event
        # against the right DB id:
        #   1. recording_url has to land on the Call row, or the call-detail
        #      tab opened moments after hangup gets recordingUrl=null from
        #      the ``interactions`` API and shows no player until a refresh.
        #      The other writer (the transcription webhook's
        #      swml_vars.record_call_url) doesn't always fire on conference /
        #      human-handled calls.
        #   2. ``WebhookEvent.log_event(call_id=...)`` takes the ``calls.id``
        #      foreign key, not the raw SignalWire call_sid.
        call = Call.find_by_sid(call_id) if call_id else None
        WebhookEvent.log_event(
            event_type="recording_completed",
            payload=data,
            call_id=call.id if call else None,
        )

        # Persist recording_url to the Call row (idempotent: written only
        # when we got one and the column is empty).
        if call and recording_url and not call.recording_url:
            call.recording_url = recording_url
            db.session.commit()
            logger.info(
                f"Updated call {call.id} (sid={call_id}) with recording URL: {recording_url}"
            )

        # Emit two events so any UI surface can update without a refresh:
        #   1. ``recording``: the call's transcription/recording room
        #      (LiveCallTab subscribes here while the call is live).
        #   2. ``call_update``: broadcast on Call.to_dict() so the
        #      contact-detail tab (which renders ``interaction.recordingUrl``
        #      from the interactions list) picks up the new URL on the
        #      next render of the call-detail panel.
        if recording_url:
            socketio.emit('recording', {
                'call_sid': call_id,  # Frontend expects call_sid
                'recording_url': recording_url,
                'recording_sid': recording_sid
            }, room=call_id)
            if call:
                # Lazy import to mirror the other call sites in this file
                # (avoids a top-level import cycle through the socketio
                # service).
                from app.services.callcenter_socketio import emit_call_update
                emit_call_update(call)

        return '', 200

    except Exception as e:
        logger.error(f"Error processing recording webhook: {str(e)}")
        return '', 500


@webhooks_bp.route('/record-status', methods=['POST'])
@require_webhook_auth
def record_status():
    """``calling.record`` status for the agent's Record button
    (call_control.start_recording; control_ids ``rec-...``).

    ``calling.record`` answers 200 whether or not it ran; this webhook is
    the proof. ``recording`` confirms it started, ``finished`` carries the
    file's URL (kept on the call when it has none yet: in demo mode there is
    no whole-call recording), and anything else (``no_input``, ``error``)
    means it didn't record.
    """
    from app.services.callcenter_socketio import emit_call_event, emit_call_update

    data = request.get_json(silent=True) or {}
    params = data.get('params') if isinstance(data.get('params'), dict) else {}
    control_id = params.get('control_id') or ''
    state = params.get('state') or ''
    if not control_id.startswith('rec-') or not state:
        return '', 200
    call = Call.find_by_sid(params.get('call_id') or '')
    try:
        WebhookEvent.log_event('record_status', data, call_id=call.id if call else None)
    except Exception as e:
        db.session.rollback()
        logger.warning(f"record-status: log failed for {control_id}: {e}")
    if call is None:
        return '', 200

    record = params.get('record') if isinstance(params.get('record'), dict) else {}
    url = params.get('url') or record.get('url') or (record.get('audio') or {}).get('url')
    # Is this the call's current recording? A late webhook for an earlier
    # one (stopped, then a new one started) must not touch the button.
    from app.services.coach import _RELEASE_LOCK_LUA
    from app.services.redis_service import get_redis_client
    redis_client = get_redis_client()
    current = False
    try:
        if redis_client is not None:
            if state == 'recording':
                current = redis_client.get(f'recording:{call.id}') == control_id
            else:
                # Over (stopped, the call ended, or it failed): its state goes
                # with it, checked and cleared in one step.
                current = bool(redis_client.eval(_RELEASE_LOCK_LUA, 1, f'recording:{call.id}', control_id))
    except Exception as e:
        logger.warning(f"record-status: could not check the state for call {call.id}: {e}")
    if current:
        # The Record button follows recording_status (ContactDetailView), so
        # a recording that fails or ends on its own frees it for another try.
        socketio.emit('recording_status', {
            'call_sid': call.signalwire_call_sid,
            'status': {'recording': 'recording', 'finished': 'completed'}.get(state, 'failed'),
        }, room=call.signalwire_call_sid)
    if state == 'recording':
        emit_call_event(call.id, 'record', {'action': 'recording'}, call.signalwire_call_sid)
    elif state == 'finished':
        if url:
            # Every clip is kept in recording_clips; recording_url holds one
            # recording (the whole call's, when that's on). Under the row
            # lock: two clips' callbacks at once would each read the list,
            # and the later write would drop the other's clip.
            call = Call.query.filter_by(id=call.id).with_for_update().populate_existing().one()
            clips = list(call.recording_clips or [])
            if url not in [c.get('url') for c in clips if isinstance(c, dict)]:
                call.recording_clips = clips + [{'url': url, 'at': datetime.utcnow().isoformat()}]
            if not call.recording_url:
                call.recording_url = url
            try:
                db.session.commit()
                emit_call_update(call)
            except Exception as e:
                db.session.rollback()
                logger.warning(f"record-status: could not keep the URL for call {call.id}: {e}")
        emit_call_event(call.id, 'record', {'action': 'saved', 'url': url}, call.signalwire_call_sid)
    else:
        emit_call_event(call.id, 'record', {'action': 'error', 'state': state}, call.signalwire_call_sid)
    return '', 200


@webhooks_bp.route('/recording-status', methods=['POST'])
@require_webhook_auth
def recording_status():
    """Handle recording status webhook from SignalWire."""
    try:
        data = request.form.to_dict() if request.form else request.get_json()

        # Log the complete JSON received
        logger.info("="*50)
        logger.info("WEBHOOK: /api/webhooks/recording-status")
        logger.info("Payload shape: %s", request_summary(request, data))
        logger.info("="*50)

        call_sid = data.get('CallSid') or data.get('call_sid')
        status = data.get('RecordingStatus') or data.get('status')

        logger.info(f"Extracted - Call SID: {call_sid}, Status: {status}")

        # WebhookEvent.call_id is our numeric call id, not SignalWire's.
        call = Call.query.filter_by(signalwire_call_sid=call_sid).first() if call_sid else None
        WebhookEvent.log_event(
            event_type=f"recording_{status}",
            payload=data,
            call_id=call.id if call else None
        )

        # Emit recording status via WebSocket
        socketio.emit('recording_status', {
            'call_sid': call_sid,
            'status': status
        }, room=call_sid)

        return '', 200

    except Exception as e:
        logger.error(f"Error processing recording status webhook: {str(e)}")
        return '', 500


@webhooks_bp.route('/sms-inbound', methods=['POST'])
@require_webhook_auth
def sms_inbound():
    """Inbound SMS webhook: hosted-mode phone verification via texted code.

    Point the demo number's "message received" webhook at this route (sign it
    with the WEBHOOK_AUTH creds like every other webhook URL). The visitor's
    dashboard shows a 6-digit code and tells them to text it to the demo
    number; when the MO message lands here we match the code and bind the
    sender's number to their demo persona (services/demo_verify).

    This direction needs no messaging campaign: 10DLC/A2P registration gates
    outbound application messages, and we never reply. The sender number on an
    inbound SMS is also a stronger possession proof than voice caller-ID.

    Accepts both webhook shapes: Compatibility form fields (From/To/Body) and
    JSON (from_number/body). Always answers 200 with an empty LaML <Response/>
    so the platform never retries or errors; outcomes are visible to the
    visitor via the demo_phone_verified socket push and the verify/status
    endpoint, not to the texter.
    """
    _laml_ok = ('<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
                200, {'Content-Type': 'application/xml'})

    try:
        # Pairing codes are a hosted-mode feature; the extension consumes
        # the message (parse, cap, bind, notify). Without it: acknowledge
        # and drop, so the platform never retries.
        from app.hosted import hooks
        hooks.handle_sms_inbound(request)
        return _laml_ok

    except Exception as e:
        logger.error(f"Error processing inbound SMS webhook: {str(e)}")
        # Still 200: never make the platform retry a verification text.
        return _laml_ok



from flask import Blueprint, request, jsonify, Response, make_response
from app import db, redis_client
from app.utils.errors import safe_error
from app.models import Conference, ConferenceParticipant, Call, CallLeg, User
from app.models.user import SUPERVISORY_ROLES
from app.services.callcenter_socketio import emit_call_update
from app.utils.decorators import require_auth
from app.utils.request_logging import mask_phone, payload_keys, request_summary
from app.utils.url_utils import get_base_url, signed_webhook_url
from app.utils.webhook_auth import require_webhook_auth
import logging
import json
import os
import re
import uuid
from datetime import datetime
from urllib.parse import urlparse, parse_qs

logger = logging.getLogger(__name__)

conferences_bp = Blueprint('conferences', __name__)

# Join types /prepare-join is allowed to mint. The block comment in
# prepare_conference_join explains why the observer/takeover shapes are excluded.
_PREPARE_JOIN_TYPES = ('backup', 'escalation')


# ============================================================================
# Helpers
# ============================================================================

def _maybe_start_live_translate(call, participant_call_sid):
    """Start live_translate on the customer leg if the call is flagged for it.

    Called when the customer joins the interaction conference. Reads
    `call.needs_translation` (set during queue routing) and the agent's first
    language to pick the target. Failure is logged but never raised:
    translation is best-effort, and the call should still connect.
    """
    if not call or not call.needs_translation or not call.caller_language:
        return

    # Target language from the assigned agent's profile.
    agent = User.query.get(call.assigned_agent_id) if call.assigned_agent_id else None
    if not agent:
        logger.warning(f"Call {call.id} flagged needs_translation but no assigned agent")
        return

    agent_langs = agent.languages or ['en-US']
    to_lang = agent_langs[0]
    from_lang = call.caller_language

    if from_lang == to_lang:
        # Routing flagged it but the languages match: nothing to translate.
        return

    try:
        from app.services.signalwire_api import SignalWireAPI
        from app.utils.url_utils import signed_webhook_url, get_base_url
        sw_api = SignalWireAPI()
        from app.services.call_language import derive_call_language
        sw_api.translate_in_place_of_transcription(
            participant_call_sid, from_lang, to_lang,
            signed_webhook_url(f"{get_base_url()}/api/webhooks/transcription"),
            restore_lang=derive_call_language(call),
        )
        logger.info(
            f"Started live_translate on call {call.id} (sid={participant_call_sid}): "
            f"{from_lang} <-> {to_lang}"
        )
        # Making way for it can take many seconds, and the call may have
        # changed hands meanwhile (returned to the queue, transferred), in
        # which case the hand-off found nothing running to clean up. Left on,
        # this would translate into the departed agent's language and, marked
        # active, keep the next agent's from starting.
        db.session.refresh(call)
        if (call.assigned_agent_id != agent.id or call.ended_at is not None
                or not call.needs_translation):
            logger.info(f"call {call.id} changed hands while its translation started; stopping it")
            try:
                sw_api.stop_live_translate(participant_call_sid)
            finally:
                sw_api.resume_transcription(
                    participant_call_sid,
                    signed_webhook_url(f"{get_base_url()}/api/webhooks/transcription"),
                    derive_call_language(call))
            return
        # The agent's half, on the agent's own line, if they are in already.
        _translate_agents_in_conference(call)
        # Mark it active the same way the manual agent button does, so
        # /translate/status answers truthfully whichever path started it.
        # "Translation is needed" (needs_translation) and "audio is being
        # translated now" are different claims, and by this point the caller
        # has already been told the second one.
        try:
            from app.services.redis_service import get_redis_client
            redis_client = get_redis_client()
            if redis_client:
                # Same key and payload shape as the manual start in
                # call_control.start_translate. /translate/status reads
                # from_lang/to_lang, so any other shape reports translation
                # active with both languages null.
                from app.api.call_control import TRANSLATE_STATE_TTL_SECONDS
                redis_client.setex(
                    f'translate:{call.id}', TRANSLATE_STATE_TTL_SECONDS,
                    json.dumps({'from_lang': from_lang, 'to_lang': to_lang}),
                )
        except Exception as mark_err:
            logger.warning(
                f"live_translate started on call {call.id} but marking it "
                f"active failed: {mark_err}"
            )
    except Exception as e:
        # The caller was already promised translation on the connecting
        # greeting, and the agent's badge says the same. Neither can be
        # un-told, so make the failure loud and visible rather than leaving
        # both sides quietly assured of something that is not happening.
        logger.error(f"Failed to start live_translate for call {call.id}: {e}")
        try:
            from app.services.callcenter_socketio import emit_call_event
            emit_call_event(call.id, 'translate', {
                'active': False,
                # Not str(e): CallEventStream JSON.stringifies unknown
                # event data straight onto the agent's screen.
                'error': 'live translation could not be started',
                'from_lang': from_lang,
                'to_lang': to_lang,
                'message': (
                    'Translation could not be started: the caller was told '
                    'this call would be translated. Speak slowly or request a '
                    'transfer to an agent who speaks their language.'
                ),
            }, call.signalwire_call_sid)
        except Exception as emit_err:
            logger.warning(
                f"live_translate failure on call {call.id} could not be "
                f"surfaced to the agent: {emit_err}"
            )


def start_translation_in_background(call, caller_leg_sid):
    """Start the caller's half of a translated call without making anyone
    wait for it. Stopping the leg's transcription first can take longer
    than ten seconds (SignalWireAPI.translate_in_place_of_transcription),
    and done inside the conference's join event it would hold that event,
    and the agent's own join behind it, for as long.

    Called when the caller is sent the document that joins them to their
    agent (the translation notice plays for about as long as the stop
    takes) and again when they join, in case the first did not start it.
    One at a time per call."""
    if not call or not caller_leg_sid or not call.needs_translation or not call.caller_language:
        return False
    try:
        if redis_client and (redis_client.get(f'translate:{call.id}')
                             or not redis_client.set(f'translate_starting:{call.id}', '1', nx=True, ex=90)):
            return False
    except Exception:
        pass
    from flask import current_app
    from app import socketio
    socketio.start_background_task(
        _start_translation_task, current_app._get_current_object(), call.id, caller_leg_sid)
    return True


def _start_translation_task(app, call_id, caller_leg_sid):
    with app.app_context():
        from app.tenancy import workspace_context
        try:
            with workspace_context(None):
                call = db.session.get(Call, call_id)
                if call is not None and call.ended_at is None:
                    _maybe_start_live_translate(call, caller_leg_sid)
        except Exception as e:
            logger.error(f"call {call_id}: translation did not start: {e}")
        finally:
            try:
                # Free for the next attempt (the caller's join) if this one
                # left nothing running.
                redis_client.delete(f'translate_starting:{call_id}')
            except Exception:
                pass
            db.session.remove()


def _translation_legs_key(call) -> str:
    return f'translate_legs:{call.id}'


def _translate_agent_leg(call, leg_sid, speaker=None, speaks=None):
    """Translate an agent's own line on a call flagged for translation: they
    are heard by the caller in the caller's language. The caller's half runs
    on the caller's leg (_maybe_start_live_translate); see
    SignalWireAPI.translate_speaker for why each side has its own.

    Its utterances are sent to the transcription webhook marked with the
    call they belong to (``for_call``): the leg's own id is not the call's.
    Once per leg. Best-effort, like the caller's half."""
    if not call or not leg_sid or not call.needs_translation or not call.caller_language:
        return False
    speaker = speaker or (User.query.get(call.assigned_agent_id) if call.assigned_agent_id else None)
    # ``speaks``: the language chosen when translation is started by hand,
    # which need not be the first on the agent's profile.
    speaks = speaks or ((speaker.languages if speaker is not None else None) or ['en-US'])[0]
    if speaks == call.caller_language:
        return False
    try:
        if redis_client and not redis_client.sadd(_translation_legs_key(call), leg_sid):
            return False   # already translating this leg
        from app.api.call_control import TRANSLATE_STATE_TTL_SECONDS
        if redis_client:
            redis_client.expire(_translation_legs_key(call), TRANSLATE_STATE_TTL_SECONDS)
        from app.services.signalwire_api import SignalWireAPI
        from app.utils.url_utils import signed_webhook_url, get_base_url
        SignalWireAPI().translate_speaker(
            leg_sid, speaks=speaks, heard_as=call.caller_language,
            webhook=signed_webhook_url(
                f"{get_base_url()}/api/webhooks/transcription?for_call={call.signalwire_call_sid}"),
        )
        logger.info(f"Translating agent leg {leg_sid} on call {call.id}: {speaks} -> {call.caller_language}")
        return True
    except Exception as e:
        logger.error(f"Failed to translate agent leg {leg_sid} on call {call.id}: {e}")
        try:
            if redis_client:
                redis_client.srem(_translation_legs_key(call), leg_sid)
        except Exception:
            pass
        # Half a translation: the agent understands the caller and the
        # caller hears the agent untranslated. Said on the agent's screen.
        try:
            from app.services.callcenter_socketio import emit_call_event
            emit_call_event(call.id, 'translate', {
                'active': False,
                'error': 'the agent side of live translation could not be started',
                'message': (
                    'Only half of the translation is running: you hear the caller '
                    'translated, but the caller hears you untranslated. Stop and '
                    'start translation again, or transfer to an agent who speaks '
                    'their language.'
                ),
            }, call.signalwire_call_sid)
        except Exception as emit_err:
            logger.warning(f"call {call.id}: agent-leg translation failure not surfaced: {emit_err}")
        return False


def _translate_agents_in_conference(call, speaks=None):
    """The agent-side lines already in the call's conference: the caller's
    half was just started (or started by hand) after they had joined."""
    try:
        conference = Conference.get_by_name(call.conference_name) if call.conference_name else None
        if conference is None:
            return
        for member in conference.participants.filter_by(status='active'):
            if member.participant_type in ('agent', 'backup') and member.call_sid:
                speaker = None
                if str(member.participant_id or '').isdigit():
                    speaker = db.session.get(User, int(member.participant_id))
                _translate_agent_leg(call, member.call_sid, speaker, speaks=speaks)
    except Exception as e:
        logger.warning(f"call {call.id}: agent lines not checked for translation: {e}")


def _agent_whisper_on(call_db_id, agent_id) -> bool:
    """Settings > Call Handling > Agent Whisper for the call's workspace (the
    agent's when the call is unknown). On when it cannot be read, which is
    also the default."""
    from app.services.call_handling_settings import get_settings
    try:
        workspace_id = None
        if call_db_id:
            call = db.session.get(Call, int(call_db_id))
            workspace_id = call.workspace_id if call else None
        if workspace_id is None and agent_id:
            agent = db.session.get(User, int(agent_id))
            workspace_id = agent.workspace_id if agent else None
        return get_settings(workspace_id).get('agent_whisper', True) is not False
    except Exception as e:
        logger.warning(f"Agent whisper setting unreadable, reading it as on: {e}")
        return True


def build_whisper_text(context: dict) -> str:
    """Build a natural-language TTS whisper from AI-collected context.

    This is played to the agent before they join the conference,
    giving them a summary of what the AI gathered from the caller.
    Only includes fields that are present and non-empty.
    """
    if not context:
        return ""

    parts = []

    # Direct-inbound calls (phone number set to human_direct mode) skip the AI
    # entirely, so no name, issue or priority was collected. Tell the agent so
    # they don't expect the usual pre-collected context on screen.
    if context.get('source') == 'direct_inbound':
        queue = context.get('queue')
        if queue:
            parts.append(f"Direct line for {queue}, no AI screening")
        else:
            parts.append("Direct line, no AI screening")

    # Caller identity
    name = context.get('customer_name') or context.get('caller_name')
    company = context.get('company')
    if name and company:
        parts.append(f"Call from {name} at {company}")
    elif name:
        parts.append(f"Call from {name}")
    elif company:
        parts.append(f"Call from {company}")

    # Department / queue
    dept = context.get('department') or context.get('queue')
    if dept:
        parts.append(f"for {dept}")

    # Issue / reason
    issue = context.get('issue_description') or context.get('issue') or context.get('reason')
    if issue:
        parts.append(f"regarding {issue}")

    # Urgency, when the AI judged it ('medium' is its "nothing stood out").
    # A bare priority number ("Priority: 5") tells the agent nothing.
    urgency = str(context.get('urgency') or '').strip().lower()
    if urgency in ('high', 'low'):
        reason = str(context.get('urgency_reason') or '').strip()
        parts.append(f"{urgency.capitalize()} urgency" + (f": {reason}" if reason else ''))

    # Account number
    account = context.get('account_number')
    if account:
        parts.append(f"Account: {account}")

    # The AI summary is always spoken when present, even alongside a reason:
    # escalations carry the specialist's work_summary here and nearly always
    # have a reason too. Bounded so the whisper stays a briefing.
    summary = context.get('ai_summary')
    if summary:
        summary = str(summary)
        if len(summary) > 300:
            summary = summary[:297] + '...'
        parts.append(summary)

    if not parts:
        return ""

    return ". ".join(parts) + "."


# ============================================================================
# API Endpoints (require auth)
# ============================================================================

@conferences_bp.route('/prepare-join', methods=['POST'])
@require_auth
def prepare_conference_join():
    """Prepare a conference join by storing params in Redis.

    The frontend calls this before dialing the conference resource. It stores
    the requesting user's id and the conference_name in Redis under a unique
    token and returns the token. The frontend puts only the token in the dial
    address, and the webhook looks up the rest in Redis, so nothing that
    decides the join is taken from the dialled address.

    Request body:
    {
        "agent_id": 4,                       // Ignored: the join is always for the requesting user
        "conference_name": "interaction-xxx",
        "call_id": "123"                     // Optional: database call ID
    }

    Response:
    {
        "token": "abc123...",
        "dial_address": "/public/agent-conference-swml?token=abc123..."
    }
    """
    data = request.get_json() or {}

    # The join is always for the requesting user. Trusting a body-supplied
    # agent_id would let any authenticated user mint a conference-join token
    # naming someone else, including a whisper token whose `coach` target is
    # another agent's leg. The frontend sends `user.id` here anyway.
    body_agent_id = data.get('agent_id')
    agent_id = request.current_user.id
    if body_agent_id is not None and str(body_agent_id) != str(agent_id):
        logger.warning(
            "prepare-join: ignoring body agent_id=%s; minting for caller %s",
            body_agent_id, agent_id,
        )

    conference_name = data.get('conference_name')
    call_id = data.get('call_id')

    if not conference_name:
        return jsonify({'error': 'conference_name is required'}), 400

    # Optional fields for multi-agent conference modes.
    #
    # This endpoint is @require_auth only: it's the "I was assigned this call,
    # let me in" path an ordinary agent uses. So it may only mint the
    # assignment-driven join types, whose authorization happened when the
    # assignment was created (/request-backup, and /escalate, which gates
    # `whisper` on can_whisper). The observer shapes (monitor / whisper /
    # barge) and takeover are minted only by their own permission-gated
    # endpoints (call_control._mint_observer_join, /monitor/start,
    # /calls/<sid>/takeover). Accepting them here would hand any logged-in
    # agent silent-listen and coach-audio into any conference whose name they
    # know.
    join_type = data.get('type')              # 'backup', 'escalation', or None (normal)
    if join_type is not None and join_type not in _PREPARE_JOIN_TYPES:
        return jsonify({
            'error': f'type must be one of {list(_PREPARE_JOIN_TYPES)} (or omitted)',
        }), 400
    context = data.get('context')             # AI-collected context for whisper

    # The call is the one in the conference being joined, and a call_id sent
    # with it must name that same call. Looking the call up by call_id would
    # let a join pass the checks on one call and get a token for another's
    # conference. Outbound conferences ('outbound-...') are new and have no
    # call yet.
    call = (Call.query.filter_by(conference_name=conference_name)
            .order_by(Call.id.desc()).first())
    if call_id not in (None, '') and (call is None or str(call.id) != str(call_id)):
        return jsonify({'error': 'That call is no longer waiting for you.', 'code': 'offer_gone'}), 409
    # An offer is only good while it stands (app/services/call_offers.py).
    # Otherwise a banner left up in another tab, or clicked after the caller
    # hung up, would put the agent alone in the ended call's conference with
    # the wait music.
    if call is not None and (call.ended_at is not None or call.status in Call.TERMINAL_STATUSES):
        return jsonify({'error': 'That call has ended.', 'code': 'offer_gone'}), 409
    if call is not None and call.end_reason:
        # Being released at the hold cap: told they'll be called back, and
        # about to be hung up (queue_dispatch._claim_release).
        return jsonify({'error': 'That caller is being let go with a callback.', 'code': 'offer_gone'}), 409

    from app.services import call_offers
    whisper_mode, agent_call_sid = False, None
    bring_caller_in = False
    if join_type is not None:
        ring = call_offers.standing_ring(call, agent_id, join_type) if call is not None else None
        shape = call_offers.join_shape(ring.id) if ring is not None and join_type == 'escalation' else None
        if ring is None or (join_type == 'escalation' and shape is None):
            # Not rung, or the ring was turned down or ran out. An escalation
            # whose whisper can't be read is refused too: as a full
            # participant, the caller would hear a supervisor promised a whisper.
            return jsonify({'error': 'That request to join has ended.', 'code': 'offer_gone'}), 409
        if shape:
            whisper_mode, agent_call_sid = shape['whisper_mode'], shape.get('agent_call_sid')
        call_offers.mark_answering(call, agent_id)
    elif conference_name.startswith('interaction-'):
        if call is None or call.assigned_agent_id != agent_id:
            return jsonify({
                'error': 'That call is no longer waiting for you.', 'code': 'offer_gone',
            }), 409
        if not call_offers.claim_answer(call, agent_id, data.get('client_id')):
            return jsonify({
                'error': 'You answered this call in another tab.', 'code': 'offer_gone',
            }), 409
        call_offers.mark_answering(call, agent_id)
        # The caller holds until an agent answers (queue_dispatch hold cycle).
        # A hold caller who stopped fetching it has hung up: say so instead of
        # joining the agent to nobody.
        from app.services import caller_presence
        if caller_presence.silent_in_hold(call):
            caller_presence.caller_gone(call, 'stopped holding before the agent answered')
            return jsonify({'error': 'The caller hung up.', 'code': 'offer_gone'}), 409
        # This is the Answer. The caller is brought in below, once the
        # agent's way in has been stored: if the caller moved first, a failure
        # storing it would leave them in the conference with nobody able to
        # join.
        bring_caller_in = True
    elif not conference_name.startswith(f'outbound-{agent_id}-') or (
            call is not None and call.user_id != agent_id):
        # The page names its own outbound conference 'outbound-<user>-<ms>'
        # (CallFabricContext); any other name is someone else's room.
        return jsonify({'error': 'You can only join your own calls.'}), 403
    elif call is None and _call_held_elsewhere(agent_id, conference_name) is not None:
        # A new outbound call while on another (another tab's): refused here,
        # before their line joins a second conference.
        return jsonify({'error': ON_A_CALL, 'code': 'on_a_call'}), 409

    if call is not None and join_type is None and call.ai_context:
        try:
            stored = json.loads(call.ai_context) if isinstance(call.ai_context, str) else call.ai_context
        except (TypeError, ValueError):
            stored = None
        if isinstance(stored, dict) and stored:
            # The whisper reads what the page sent, and a call taken from the
            # Queue list sends none, so fall back to what the call has stored.
            if not context:
                context = stored
            # Why they called, in English for the agent. The reason the AI
            # passes on the transfer is in the language of the call, even
            # when the tool asks for English, so a Spanish caller's would be
            # read to an English-speaking agent in Spanish. Use the transfer's
            # own English reason when the model gave one, else the
            # end-of-triage summary's (written in English).
            passed_on = stored.get('global_data') if isinstance(stored.get('global_data'), dict) else {}
            summary = stored.get('parsed_summary')
            english = (stored.get('reason_english') or passed_on.get('reason_english')
                       or (summary.get('reason') if isinstance(summary, dict) else None))
            if isinstance(english, str) and english.strip() and isinstance(context, dict):
                context = {**context, 'reason': english.strip(), 'issue_description': english.strip()}

    token = str(uuid.uuid4())

    # 5-minute TTL; the token is normally used within seconds.
    redis_key = f"conference_join:{token}"
    token_data = {
        'agent_id': agent_id,
        'conf': conference_name,
        'call_id': call_id,
    }
    # Include optional mode fields if provided
    if join_type:
        token_data['type'] = join_type
    if context:
        token_data['context'] = context
    if whisper_mode:
        token_data['whisper_mode'] = True
        if agent_call_sid:
            token_data['agent_call_sid'] = agent_call_sid

    redis_data = json.dumps(token_data)
    redis_client.setex(redis_key, 300, redis_data)  # 5 minute TTL

    if bring_caller_in:
        from app.services.queue_dispatch import bring_caller_to_agent
        bring_caller_to_agent(call, get_base_url())

    logger.info(f"Prepared conference join: token={token}, agent={agent_id}, conf={conference_name}")

    # Build the dial address with just the token
    resource_address = os.getenv('AGENT_CONFERENCE_RESOURCE', '/public/agent-conference-swml')
    dial_address = f"{resource_address}?token={token}"

    response = {
        'token': token,
        'dial_address': dial_address,
        'conference_name': conference_name,
    }
    if join_type is None and call is not None:
        # The answering page's credential for telling us, as it unloads, that
        # its leg is gone (agent_left_conference).
        from app.utils.url_utils import agent_leave_token
        leave_token = agent_leave_token(call.id, agent_id, data.get('client_id'))
        if leave_token:
            response['leave_token'] = leave_token
    return jsonify(response)


# ============================================================================
# CXML/SWML Webhook Endpoints (called by SignalWire, no auth required)
# ============================================================================

# Params that grant a privileged conference member shape and must therefore
# never be honoured from an untrusted source.
#
# agent-conference is an unauthenticated webhook (SignalWire calls it) that
# scrapes params out of about ten request locations, including the raw query
# string of the dialled address. Every privileged mode is minted server-side
# into a `conference_join:<token>` Redis entry by an endpoint that has
# already run the authorization:
#
#   monitor:    /monitor/start        (can_listen_human_calls / _ai_calls)
#   whisper:    /observe/whisper      (can_whisper)
#   barge:      /observe/barge        (can_barge)
#   escalation: /escalate             (can_whisper, when whisper_mode)
#   backup:     /request-backup
#   takeover:   /calls/<sid>/takeover
#
# Without this stripping, a caller who could dial the public SWML resource
# with their own query string could ask for `type=whisper&agent_call_sid=...`
# (coach-audio into a live call) or `type=takeover&call_sid=...` (kill the AI
# leg and bridge themselves to the customer) and skip those gates entirely.
# `context` is here too: it's AI-collected caller PII played as pre-join TTS.
#
# Raw `conf`/`agent_id` params are not listed because they can't decide
# anything: every join needs a valid token, and the token's own `conf` and
# `agent_id` replace whatever the request carried.
_TOKEN_ONLY_JOIN_PARAMS = (
    'type',
    'whisper_mode',
    'agent_call_sid',
    'context',
    'call_sid',
    'call_id',
    'leg_id',
    'user_id',
    'muted',
    'beep',
)


def _leaving_agent_id(call, data):
    """Who is telling us their page is going: the agent a valid leave token
    names (minted at prepare-join or takeover for this call and this page),
    else the bearer of a valid access token. None: neither."""
    from app.utils.jwt_utils import verify_token
    from app.utils.url_utils import verify_agent_leave_token
    try:
        claimed = int(data.get('agent_id'))
    except (TypeError, ValueError):
        claimed = None
    if (call is not None and claimed is not None and verify_agent_leave_token(
            call.id, claimed, data.get('client_id'), data.get('leave_token'))):
        return claimed
    header = request.headers.get('Authorization') or ''
    if header.startswith('Bearer '):
        user_id = verify_token(header[len('Bearer '):].strip())
        user = User.find_by_id(user_id) if user_id else None
        if user is not None and user.is_active:
            return user.id
    return None


@conferences_bp.route('/<conference_name>/agent-left', methods=['POST'])
def agent_left_conference(conference_name):
    """The agent's page is going away mid-call (a reload, the tab closed):
    sent by the page as it unloads. Its WebRTC leg can't outlive the page,
    but nothing tells SignalWire so, and the leg stays up about 60 s until
    its media times out while the caller waits in silence. Ending it now ends
    the conference (the agent's member has end_on_exit), and the caller's
    after-conference fetch puts them back at the front of the queue with the
    apology, as for any dropped agent line.

    Only the agent handling the call, and only from the page that answered it
    (another tab of theirs closing changes nothing). Body: ``{client_id,
    agent_id, leave_token}``; the leave token stands in for the access token,
    which may have expired during the call (an unloading page can't refresh
    it). A valid access token works too.
    """
    data = request.get_json(silent=True) or {}
    call = Call.query.filter_by(conference_name=conference_name).first()
    agent_id = _leaving_agent_id(call, data)
    if agent_id is None:
        return jsonify({'error': 'Not authorized'}), 401
    if (call is None or call.ended_at is not None or call.status in Call.TERMINAL_STATUSES
            or call.status != 'active' or call.assigned_agent_id != agent_id):
        return jsonify({'ended': False, 'reason': 'not_your_live_call'}), 200
    from app.services.call_offers import answered_on_page
    if answered_on_page(call, agent_id, data.get('client_id')) is False:
        return jsonify({'ended': False, 'reason': 'another_tab'}), 200
    leg = (CallLeg.query
           .filter(CallLeg.call_id == call.id, CallLeg.user_id == agent_id,
                   CallLeg.leg_type == 'human_agent', CallLeg.ended_at.is_(None),
                   CallLeg.signalwire_sid.isnot(None))
           .order_by(CallLeg.leg_number.desc()).first())
    if leg is None:
        return jsonify({'ended': False, 'reason': 'no_leg'}), 200
    try:
        from app.services.signalwire_api import get_signalwire_api
        get_signalwire_api().end_call(leg.signalwire_sid)
    except Exception as e:
        logger.warning(f"agent-left: could not end agent {agent_id}'s leg on call {call.id}: {e}")
        return jsonify({'ended': False, 'reason': 'end_failed'}), 200
    logger.warning(f"agent-left: agent {agent_id}'s page went away mid-call {call.id}; their leg is ended")
    return jsonify({'ended': True}), 200


@conferences_bp.route('/agent-conference', methods=['POST', 'GET'])
def agent_conference_webhook():
    """SWML webhook endpoint for agent conference join.

    SignalWire fetches this when an agent's browser dials the SWML resource
    (AGENT_CONFERENCE_RESOURCE, README step 5) with ``?token=<join token>``.
    The token, minted by prepare-join, the observer endpoints or a takeover,
    names who is joining, which conference, and how (answer, monitor,
    whisper, barge). A fetch without a valid token is refused.
    """
    logger.info("Agent conference webhook called: %s", request_summary(request))

    json_data = {}
    if request.is_json:
        json_data = request.get_json() or {}
        logger.debug("Agent conference JSON fields: %s", payload_keys(json_data))

    # Parse query params from multiple sources
    parsed_params = {}

    # Source 1: URL query params (request.args)
    # Source 2: Form data 'To' or 'Called' field (may contain query string)
    to_param = request.form.get('To', '') or request.form.get('Called', '') or request.form.get('to', '') or request.form.get('called', '')

    if '?' in to_param:
        query_string = to_param.split('?', 1)[1]
        parsed_params = {k: v[0] for k, v in parse_qs(query_string).items()}
        logger.debug("Parsed parameter fields from To: %s", payload_keys(parsed_params))

    # Source 3: JSON body 'call' object (SignalWire Call Fabric format)
    if 'call' in json_data:
        call_data = json_data.get('call', {})
        logger.debug("Agent conference call fields: %s", payload_keys(call_data))
        # Check for user_variables or params in call data
        if 'user_variables' in call_data:
            parsed_params.update(call_data['user_variables'])
        if 'params' in call_data:
            parsed_params.update(call_data['params'])
        # Check for 'to' or 'destination' in call data (might have query params)
        json_to = call_data.get('to', '') or call_data.get('destination', '')
        if '?' in json_to:
            query_string = json_to.split('?', 1)[1]
            parsed_params.update({k: v[0] for k, v in parse_qs(query_string).items()})
            logger.debug(
                "Parsed parameter fields from JSON To: %s",
                payload_keys(parsed_params),
            )

    # Also check top-level JSON for 'to', 'To', 'destination'
    json_to_toplevel = json_data.get('to', '') or json_data.get('To', '') or json_data.get('destination', '') or json_data.get('Destination', '')
    if json_to_toplevel and '?' in json_to_toplevel:
        query_string = json_to_toplevel.split('?', 1)[1]
        parsed_params.update({k: v[0] for k, v in parse_qs(query_string).items()})
        logger.debug(
            "Parsed parameter fields from top-level To: %s",
            payload_keys(parsed_params),
        )

    # Source 4: JSON body 'vars' or 'variables' (another common format)
    if 'vars' in json_data:
        parsed_params.update(json_data['vars'])
    if 'variables' in json_data:
        parsed_params.update(json_data['variables'])

    # Source 5: Direct JSON body params
    if 'agent_id' in json_data:
        parsed_params['agent_id'] = json_data['agent_id']
    if 'conf' in json_data:
        parsed_params['conf'] = json_data['conf']

    # Source 6: SignalWire call_params format
    if 'call_params' in json_data:
        parsed_params.update(json_data['call_params'])

    # Source 7: Check headers for SignalWire specific info
    sw_user_vars = request.headers.get('X-SignalWire-User-Variables', '')
    if sw_user_vars:
        try:
            parsed_params.update(json.loads(sw_user_vars))
        except (ValueError, TypeError) as exc:
            logger.debug("X-SignalWire-User-Variables header was not valid JSON: %s", exc)

    # Source 8: Form data direct fields (for url-encoded forms)
    if request.form.get('agent_id'):
        parsed_params['agent_id'] = request.form.get('agent_id')
    if request.form.get('conf'):
        parsed_params['conf'] = request.form.get('conf')
    if request.form.get('conference_name'):
        parsed_params['conf'] = request.form.get('conference_name')

    # Source 9: Check for nested structures common in SignalWire webhooks
    for key in ['swml_vars', 'swml_params', 'dial_params', 'destination_params']:
        if key in json_data and isinstance(json_data[key], dict):
            parsed_params.update(json_data[key])

    logger.debug("Agent conference parsed parameter fields: %s", payload_keys(parsed_params))

    # Everything gathered above came from an unauthenticated request. Drop the
    # privileged join fields before the token merge below, so the only way to
    # get a monitor/whisper/barge/escalation/backup/takeover shape is a Redis
    # token minted by the permission-gated endpoint for that mode. See
    # _TOKEN_ONLY_JOIN_PARAMS.
    untrusted_privileged = [k for k in _TOKEN_ONLY_JOIN_PARAMS if k in parsed_params]
    if untrusted_privileged:
        logger.warning(
            "Agent conference: ignoring untrusted privileged join params %s "
            "(no join token supplies them): %s",
            untrusted_privileged, request_summary(request),
        )
        for key in untrusted_privileged:
            parsed_params.pop(key, None)

    # Source 10: the join token's Redis entry, written by prepare-join, the
    # observer endpoints or a takeover.
    join_token = request.args.get('token') or parsed_params.get('token') or request.form.get('token')
    # Who a minted token says is joining. Every join needs one: see below.
    token_agent_id = None
    if join_token:
        logger.info(f"Looking up join_token in Redis: {join_token}")
        redis_key = f"conference_join:{join_token}"
        redis_data = redis_client.get(redis_key)
        if redis_data:
            try:
                token_params = json.loads(redis_data)
                logger.debug(
                    "Found Redis join-token parameter fields: %s",
                    payload_keys(token_params),
                )
                parsed_params.update(token_params)
                token_agent_id = token_params.get('agent_id')
                # Do not delete the token here. SignalWire fetches this
                # SWML URL more than once per dial (the PSTN-leg node and
                # the WebRTC-leg node both request it), and every fetch has
                # to resolve to the same join_conference SWML. A single-use
                # token makes the second fetch get the refusal below and
                # hang up, dropping the call about 10 s after the agent
                # accepted. The 5-minute TTL on the Redis entry handles
                # cleanup, and returning the same SWML twice for one
                # call_id is a no-op on SignalWire's side.
            except json.JSONDecodeError:
                logger.error(f"Failed to parse Redis data for token {join_token}")

    # Every join is minted by an endpoint that checked who may make it
    # (prepare-join, the observer endpoints, takeover), so a fetch without a
    # valid token is refused. A bare ``?conf=&agent_id=`` or ``?agent_id=``
    # is anyone's to send from a Call Fabric client: honoured, it would let a
    # subscriber join any call as its handling agent, and their leaving
    # would hang the caller up.
    if token_agent_id is None:
        logger.warning("Agent conference: refused a join with no valid token: %s",
                       request_summary(request))
        return jsonify({
            "version": "1.0.0",
            "sections": {"main": [
                {"play": {"url": "say:This join has expired. Please try again."}},
                "hangup",
            ]},
        })

    # A takeover token (app/services/call_takeover) names the call's
    # interaction conference, so it joins like an agent's Answer below; the
    # join, when the conference reports it, is what hands the call over.

    # parsed_params first, so the join token's conference wins. The query
    # string is attacker-controlled, and reading it first would let a valid
    # token minted for one conference (a monitor token for your own call,
    # say) be re-pointed at another with `?token=<valid>&conf=<other>`.
    conference_name = parsed_params.get('conf') or request.args.get('conf')

    # Token first, for the same reason.
    agent_id = parsed_params.get('agent_id') or request.args.get('agent_id') or request.form.get('agent_id')

    if not agent_id:
        logger.error("No agent_id provided - all sources checked")
        error_swml = {
            "version": "1.0.0",
            "sections": {
                "main": [
                    {"play": {"url": "say:Agent ID required. Please try again."}},
                    "hangup"
                ]
            }
        }
        response = make_response(json.dumps(error_swml))
        response.headers['Content-Type'] = 'application/json'
        return response

    try:
        agent_id = int(agent_id)
    except ValueError:
        logger.error(f"Invalid agent_id: {agent_id}")
        return jsonify({
            "version": "1.0.0",
            "sections": {"main": ["hangup"]}
        })

    base_url = get_base_url()

    if conference_name:
        join_type = parsed_params.get('type')  # monitor, backup, escalation, or None
        context = parsed_params.get('context')  # AI-collected context for whisper
        whisper_mode = parsed_params.get('whisper_mode')
        agent_call_sid = parsed_params.get('agent_call_sid')

        logger.info(f"Per-interaction mode: Agent {agent_id} joining conference {conference_name} (type={join_type})")
        agent_leg_sid = (json_data.get('call') or {}).get('call_id') if isinstance(json_data, dict) else None
        if agent_leg_sid and conference_name.startswith('interaction-'):
            _remember_member(agent_leg_sid, agent_id, join_type, parsed_params.get('call_id'))
        status_callback = signed_webhook_url(f"{base_url}/api/conferences/{conference_name}/status")

        join_params = {
            "name": conference_name,
            "status_callback": status_callback,
            "status_callback_event": "start end join leave",
            # Silence while this line is alone in the conference. Left out,
            # SignalWire plays its own hold music: an agent accepting a
            # queued call joins a moment before the caller does and would
            # hear a beat of it at the start of every call.
            "wait_url": "",
        }

        # A whisper needs the agent's leg to coach. Without it, the chain
        # below would fall through: an escalation whisper would become a full
        # participant, and an observer whisper a normal agent join (heard by
        # the caller, and ending the call when they left), while the
        # supervisor believed only the agent could hear them. Fail closed.
        wants_coach = join_type == 'whisper' or (join_type == 'escalation' and whisper_mode)
        if wants_coach and not agent_call_sid:
            logger.warning(f"Whisper join for {agent_id} into {conference_name} refused: no agent leg to coach")
            return jsonify({
                "version": "1.0.0",
                "sections": {"main": [
                    "answer",
                    {"play": {"url": "say:Whisper isn't available on this call, so you weren't connected."}},
                    "hangup",
                ]},
            })

        if join_type == 'monitor':
            # Silent listen-only join: no beep, no effect on the conference lifecycle.
            join_params["muted"] = True
            join_params["beep"] = "false"
            join_params["start_on_enter"] = False
            join_params["end_on_exit"] = False
            logger.info(f"Monitor mode: silent join for agent {agent_id}")

        elif join_type == 'escalation' and whisper_mode and agent_call_sid:
            # Supervisor coach mode: hears everything, speaks only to the agent.
            join_params["coach"] = agent_call_sid
            join_params["beep"] = "false"
            join_params["start_on_enter"] = False
            join_params["end_on_exit"] = False
            logger.info(f"Escalation whisper/coach mode: supervisor {agent_id} coaching agent SID {agent_call_sid}")

        elif join_type == 'whisper' and agent_call_sid:
            # Supervisor-initiated whisper (observer surface): the same coach
            # shape as an escalation whisper, but started by the supervisor
            # on a call they're not on (call_control observe/whisper).
            join_params["coach"] = agent_call_sid
            join_params["beep"] = "false"
            join_params["start_on_enter"] = False
            join_params["end_on_exit"] = False
            logger.info(f"Observer whisper mode: supervisor {agent_id} coaching agent SID {agent_call_sid}")

        elif join_type == 'barge':
            # Supervisor-initiated barge (observer surface): a full
            # participant with silent entry, whose leaving never ends the call.
            join_params["beep"] = "false"
            join_params["start_on_enter"] = False
            join_params["end_on_exit"] = False
            logger.info(f"Observer barge mode: supervisor {agent_id} joining as full participant")

        elif join_type in ('backup', 'escalation'):
            # Backup agent or supervisor (non-whisper): full participant, silent entry.
            join_params["beep"] = "false"
            join_params["end_on_exit"] = False
            logger.info(f"{join_type.capitalize()} mode: agent {agent_id} joining as full participant")

        else:
            # The handling agent (an Answer or a takeover): their leaving ends
            # the conference.
            join_params["end_on_exit"] = True
            join_params["beep"] = "onEnter"

        # A second takeover line for the call (another tab of the same
        # supervisor) is turned away before it enters (call_takeover.admit_join).
        if join_type == 'takeover':
            from app.services import call_takeover
            if not call_takeover.admit_join(parsed_params.get('call_id'), join_token):
                logger.warning(f"Takeover join for {agent_id} into {conference_name} refused: another line is joining")
                return jsonify({
                    "version": "1.0.0",
                    "sections": {"main": [
                        "answer",
                        {"play": {"url": "say:This call is already being taken over from another window."}},
                        "hangup",
                    ]},
                })

        # Their own line hears this call now, so a Listen of theirs, on any
        # call, would play over it. A silent monitor join is a listen itself,
        # and only a minted token's join speaks for the agent it names.
        if join_type != 'monitor' and str(token_agent_id) == str(agent_id):
            try:
                from app.services import call_listen
                call_listen.stop_for_join(agent_id)
            except Exception as e:
                logger.warning(f"Agent {agent_id} joining {conference_name}: could not stop their Listen: {e}")

        swml_main = ["answer"]

        # Pre-join TTS whisper: play AI-collected context summary before joining.
        # The caller waits while it plays, so a workspace can turn it off
        # (Settings > Call Handling); the same details are on the agent's screen.
        if context and isinstance(context, dict) and _agent_whisper_on(parsed_params.get('call_id'), agent_id):
            whisper_text = build_whisper_text(context)
            if whisper_text:
                logger.info(f"Adding pre-join whisper: {whisper_text[:100]}...")
                swml_main.append({
                    "play": {
                        "url": f"say:{whisper_text}",
                        "say_voice": "en-US-Neural2-F"
                    }
                })

        swml_main.append({"join_conference": join_params})

        swml = {
            "version": "1.0.0",
            "sections": {
                "main": swml_main
            }
        }
        logger.debug("Returning agent conference SWML")
        return jsonify(swml)

    # Every join token names its conference; one that doesn't is not ours.
    logger.warning("Agent conference: join token for agent %s names no conference", agent_id)
    return jsonify({
        "version": "1.0.0",
        "sections": {"main": [
            {"play": {"url": "say:This join has expired. Please try again."}},
            "hangup",
        ]},
    })



_RELAY_CONFERENCE_EVENTS = {
    'participant-join': 'join', 'participant-leave': 'leave',
    'conference-start': 'start', 'conference-end': 'end',
}
_MEMBER_TTL_SECONDS = 4 * 60 * 60


def _remember_member(leg_sid, agent_id, join_type, call_db_id):
    """An agent's join document was served for ``leg_sid``: remember whose
    leg it is, so its join event can be attributed (the event names only the
    leg)."""
    try:
        redis_client.set(f"conf_member:{leg_sid}", json.dumps({
            'agent_id': agent_id, 'type': join_type, 'call_db_id': call_db_id,
        }), ex=_MEMBER_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"conference: could not remember member {leg_sid}: {e}")


def member_left_key(leg_sid):
    return f"member_left:{leg_sid}"


def _note_member_left(leg_sid):
    """A remembered member's leg (an agent's) left an interaction conference:
    when, for whatever needs to know that line is gone (a transfer's hand-back,
    call_transfer._hangup_check)."""
    import time
    try:
        if redis_client.get(f"conf_member:{leg_sid}"):
            redis_client.set(member_left_key(leg_sid), str(time.time()), ex=_MEMBER_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"conference: could not note that member {leg_sid} left: {e}")


def _member(leg_sid):
    """What _remember_member recorded for this leg, or None."""
    try:
        raw = redis_client.get(f"conf_member:{leg_sid}")
        member = json.loads(raw) if raw else None
    except Exception:
        return None
    return member if isinstance(member, dict) else None


# Maps a member's join type to what they are on the call. The agent who answered
# (or took the call over) is its agent; anything else that isn't a backup is
# a supervisor in some shape (escalation, whisper, barge, silent listen).
_MEMBER_PARTICIPANT_TYPES = {None: 'agent', 'takeover': 'agent', 'backup': 'backup'}

# Rings into a live call (call_control request_backup / escalate) open a
# 'connecting' CallLeg of this type for the person rung; their join and leave
# are its start and end.
_RING_LEG_TYPES = {'backup': 'backup', 'escalation': 'supervisor'}


def _open_ring_leg(member, leg_sid, conference_name):
    """A backup agent's or supervisor's line joined: the leg their ring
    opened is now live, with its SignalWire id. Nothing else marks it, so
    without this it would say 'connecting' for the rest of the call."""
    try:
        call = Call.query.get(int(member['call_db_id'])) if member.get('call_db_id') else None
        if call is None:
            call = Call.query.filter_by(conference_name=conference_name).first()
        if call is None:
            return
        agent_id = int(member['agent_id'])
        leg_type = _RING_LEG_TYPES[member['type']]
        if CallLeg.query.filter_by(call_id=call.id, signalwire_sid=leg_sid).first() is not None:
            return  # this join was recorded already (a repeated event)
        leg = (CallLeg.query.filter_by(call_id=call.id, user_id=agent_id, leg_type=leg_type,
                                       status='connecting')
               .order_by(CallLeg.id.desc()).first())
        if leg is None:
            number = (db.session.query(db.func.max(CallLeg.leg_number)).filter_by(call_id=call.id).scalar() or 0) + 1
            leg = CallLeg(call_id=call.id, leg_type=leg_type, leg_number=number, user_id=agent_id,
                          conference_name=conference_name)
            db.session.add(leg)
        leg.signalwire_sid = leg_sid
        leg.status = 'active'
        leg.started_at = datetime.utcnow()
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"conference: could not record the {member.get('type')} leg {leg_sid} in {conference_name}: {e}")


def _close_ring_leg(leg_sid):
    """A backup agent's or supervisor's line left: their leg is over. (The
    handling agent's own leg is not closed here: a transfer keeps it open
    until the offer goes out, call_transfer.)"""
    try:
        legs = (CallLeg.query.filter(CallLeg.signalwire_sid == leg_sid, CallLeg.ended_at.is_(None),
                                     CallLeg.leg_type.in_(tuple(_RING_LEG_TYPES.values()))).all())
        for leg in legs:
            leg.end_leg(reason='left')
        if legs:
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"conference: could not close the leg of {leg_sid}: {e}")


def _conference_instance_key(conference_name):
    return f"conference_instance:{conference_name}"


def _conference_ended_runs_key(conference_name):
    return f"conference_ended_runs:{conference_name}"


def _current_run(conference_name):
    """The run of the conference last seen starting: ``{id, at}``, or None.
    A bare id (an older stored format) is that run, start time unknown."""
    try:
        raw = redis_client.get(_conference_instance_key(conference_name))
    except Exception:
        return None
    if not raw:
        return None
    try:
        run = json.loads(raw)
    except ValueError:
        run = None
    if not isinstance(run, dict):
        return {'id': str(raw), 'at': 0}
    return run if run.get('id') else None


# What _follow_interaction_conference made of an event.
CONFERENCE_EVENT_STALE = 'stale'   # of another run: nothing else may act on it
CONFERENCE_EVENT_ENDED = 'ended'   # the conference's end: handled


def _follow_interaction_conference(conference_name, event_type, instance_id, at=None):
    """Keep an interaction conference's row in step with SignalWire's own
    conference: open while it runs, ended when it ends.

    Otherwise only the reaper (and the cXML call-status path) ends these
    rows, and every call an agent hangs up leaves its conference 'active'
    for good. The name is the call's, reused when a returned or transferred
    caller is brought to the next agent. ``instance_id`` (SignalWire's id for one run
    of the conference) and ``at`` (the event's own timestamp) keep a late or
    repeated event of an earlier run from touching the current one: a join
    of a run that has ended, and a join or leave of a run older than the
    current one, are stale (the caller then drops them, before any member or
    participant bookkeeping), and an end only closes the current run.
    Returns CONFERENCE_EVENT_STALE, CONFERENCE_EVENT_ENDED, or None.
    """
    key, ended_key = _conference_instance_key(conference_name), _conference_ended_runs_key(conference_name)
    current = _current_run(conference_name)
    if instance_id and event_type in ('start', 'join', 'leave'):
        try:
            run_over = bool(redis_client.sismember(ended_key, instance_id))
        except Exception:
            run_over = False
        other_run = bool(current) and current['id'] != instance_id
        older = other_run and at is not None and at < float(current.get('at') or 0)
        if (event_type != 'leave' and run_over) or (other_run and (run_over or older)):
            logger.info(f"conference: ignoring a {event_type} of an earlier run of {conference_name}")
            return CONFERENCE_EVENT_STALE
    if event_type in ('start', 'join'):
        conference = Conference.get_by_name(conference_name)
        if instance_id and (not current or current['id'] != instance_id):
            if current and conference is not None:
                # A new run: whoever is still listed is the last run's (its
                # leaves and end, if they come after this, are stale).
                _everyone_left(conference, conference_name)
            try:
                redis_client.set(key, json.dumps({'id': instance_id, 'at': at or 0}),
                                 ex=_MEMBER_TTL_SECONDS)
            except Exception as e:
                logger.warning(f"conference: could not note the run of {conference_name}: {e}")
        if conference is not None and conference.status != 'active':
            conference.status = 'active'
            conference.ended_at = None
            db.session.commit()
        return None
    if event_type != 'end':
        return None
    if instance_id:
        try:
            redis_client.sadd(ended_key, instance_id)
            redis_client.expire(ended_key, _MEMBER_TTL_SECONDS)
        except Exception as e:
            logger.warning(f"conference: could not note the end of a run of {conference_name}: {e}")
        if current and current['id'] != instance_id:
            logger.info(f"conference: ignoring the end of an earlier run of {conference_name}")
            return CONFERENCE_EVENT_ENDED
    conference = Conference.get_active_by_name(conference_name)
    if conference is not None:
        conference.status = 'ended'
        conference.ended_at = datetime.utcnow()
        _everyone_left(conference, conference_name)
    return CONFERENCE_EVENT_ENDED


def _everyone_left(conference, conference_name):
    """Mark everyone still in ``conference`` as left (it ended, or a new
    run of it began), and commit. Their own leave events, if they come after
    this, find nothing to do and say nothing, so say it here: the call's
    page lists who is on the call from these."""
    present = conference.participants.filter_by(status='active').all()
    for participant in present:
        participant.leave()
    db.session.commit()
    from app import socketio
    for participant in present:
        socketio.emit('conference_participant_left', {
            'conference_name': conference_name,
            'conference_id': conference.id,
            'participant': participant.to_dict(),
            'participant_count': 0,
        }, room=f'conference:{conference_name}')


def _track_interaction_member(conference_name, event_type, leg_sid):
    """Who joined or left an interaction conference, from its own events.

    - The caller (their leg is the call's sid): a leave starts the hangup
      check (app/services/caller_presence): moved on, or gone.
    - The handling agent (recorded by _remember_member when their join
      document was served): their join records the agent's leg, with its
      SignalWire id, as the call's human_agent CallLeg. That id is what a
      whisper coaches, and without it whisper and escalation can't coach.
      The join is also the call going active: the agent is actually in it.
    - A backup agent or supervisor rung into the call: their join and leave
      open and close the leg the ring created.
    """
    from app.services import caller_presence
    call = Call.find_by_sid(leg_sid)
    if call is not None:
        if event_type == 'leave' and call.ended_at is None and call.status not in Call.TERMINAL_STATUSES:
            caller_presence.caller_left_conference(call)
        return
    if event_type == 'leave':
        member = _member(leg_sid)
        _note_member_left(leg_sid)
        _close_ring_leg(leg_sid)
        # Anyone's line but the handling agent's own and a takeover's: a
        # Busy that was only for it ends with it (agent_presence.leg_left).
        if isinstance(member, dict) and member.get('agent_id') is not None \
                and member.get('type') not in (None, 'takeover'):
            from app.services.agent_presence import leg_left
            leg_left(member['agent_id'], leg_sid)
        return
    if event_type != 'join':
        return
    member = _member(leg_sid)
    if member is not None and member.get('type') in _RING_LEG_TYPES:
        _open_ring_leg(member, leg_sid, conference_name)
        return
    if isinstance(member, dict) and member.get('type') == 'takeover':
        # A supervisor's line is in: the takeover happens now, not before.
        try:
            call = Call.query.get(int(member['call_db_id'])) if member.get('call_db_id') else None
            if call is not None:
                from app.services import call_takeover
                call_takeover.commit(call, int(member['agent_id']), leg_sid, conference_name, get_base_url())
        except Exception as e:
            db.session.rollback()
            logger.warning(f"conference: takeover by leg {leg_sid} in {conference_name} failed: {e}")
        return
    if not isinstance(member, dict) or member.get('type'):
        return  # not an agent's own join (backup, supervisor, monitor ...)
    try:
        call = None
        if member.get('call_db_id'):
            call = Call.query.get(int(member['call_db_id']))
        if call is None:
            call = Call.query.filter_by(conference_name=conference_name).first()
        if call is None:
            return
        agent_id = int(member['agent_id'])
        if CallLeg.query.filter(CallLeg.call_id == call.id, CallLeg.signalwire_sid == leg_sid,
                                CallLeg.ended_at.isnot(None)).first() is not None:
            return  # a repeated join of a line that has since left
        leg = (CallLeg.query.filter_by(call_id=call.id, user_id=agent_id, leg_type='human_agent', ended_at=None)
               .order_by(CallLeg.leg_number.desc()).first())
        if leg is None:
            number = (db.session.query(db.func.max(CallLeg.leg_number)).filter_by(call_id=call.id).scalar() or 0) + 1
            leg = CallLeg(call_id=call.id, leg_type='human_agent', leg_number=number, user_id=agent_id,
                          conference_name=conference_name, started_at=datetime.utcnow())
            db.session.add(leg)
        leg.signalwire_sid = leg_sid
        leg.status = 'active'
        # Their leg is in the conference: the call is active, whatever the
        # browser has managed to report (it marks it too, once its dial
        # answers; two writers are idempotent). Under the row lock, so an
        # offer expiring at this moment (requeue_declined_offer's conditional
        # UPDATE) either lands first and is seen here, or waits and finds the
        # call no longer 'assigned'.
        call = (Call.query.filter_by(id=call.id).with_for_update()
                .populate_existing().one())
        went_active = call.status == 'assigned' and call.assigned_agent_id == agent_id
        if went_active:
            call.handler_type = 'human'
            if not call.answered_at:
                call.answered_at = datetime.utcnow()
            call.update_status('active')
        db.session.commit()
        if went_active:
            emit_call_update(call)
            from app.services.call_offers import withdraw
            withdraw(agent_id, call.id, 'answered')
    except Exception as e:
        db.session.rollback()
        logger.warning(f"conference: could not record agent leg {leg_sid} in {conference_name}: {e}")


# An interaction conference's events, one at a time: the first events of a
# new run arrive together (the caller's and the agent's joins), and each
# reads which run is current, retires the last run's participants and
# records its own; two at once could retire the participant the other just
# recorded. Held only as long as one event takes; past the wait it goes
# ahead without it.
_CONFERENCE_LOCK_TTL_SECONDS = 30
_CONFERENCE_LOCK_WAIT_SECONDS = 10


@conferences_bp.route('/<conference_name>/status', methods=['POST'])
@require_webhook_auth
def conference_status_callback(conference_name):
    """Handle SignalWire conference status callbacks.

    Events: start, end, join, leave, speak-start, speak-stop

    Interaction conferences are followed run by run
    (_follow_interaction_conference) and their members tracked
    (_track_interaction_member).
    """
    if not conference_name.startswith('interaction-'):
        return _conference_status(conference_name)
    from app.utils.redis_lock import redis_lock
    with redis_lock(redis_client, f"conference_lock:{conference_name}", _CONFERENCE_LOCK_TTL_SECONDS,
                    _CONFERENCE_LOCK_WAIT_SECONDS) as held:
        if not held:
            logger.warning(f"conference: {conference_name} still busy; handling this event without its lock")
        return _conference_status(conference_name)


def _conference_status(conference_name):
    data = request.get_json() if request.is_json else request.form.to_dict()

    logger.info(
        "Conference status callback for %s: %s",
        conference_name,
        request_summary(request, data),
    )

    # A SWML join_conference's status_callback sends SignalWire's
    # relay-format events: event_type 'calling.conference', the event in
    # params.status, the participant's leg in params.call_id. cXML-style
    # top-level fields are read otherwise.
    params = data.get('params') if isinstance(data.get('params'), dict) else {}
    if data.get('event_type') == 'calling.conference' and params:
        event_type = _RELAY_CONFERENCE_EVENTS.get(params.get('status'), params.get('status'))
        participant_call_sid = params.get('call_id')
    else:
        event_type = data.get('event_type', data.get('StatusCallbackEvent'))
        participant_call_sid = data.get('call_id', data.get('CallSid'))

    if conference_name.startswith('interaction-'):
        try:
            at = float(data['timestamp']) if data.get('timestamp') is not None else None
        except (TypeError, ValueError):
            at = None
        try:
            outcome = _follow_interaction_conference(conference_name, event_type, params.get('conference_id'), at)
        except Exception as e:
            db.session.rollback()
            logger.warning(f"conference: could not follow {event_type} of {conference_name}: {e}")
            outcome = None
        if outcome == CONFERENCE_EVENT_STALE:
            if event_type == 'leave' and participant_call_sid and Call.find_by_sid(participant_call_sid) is None:
                # A line's leave still ends that line's own records: they
                # are its alone (the caller's, and the participant rows, are
                # the current run's).
                _note_member_left(participant_call_sid)
                _close_ring_leg(participant_call_sid)
            return jsonify({'status': 'ignored'})
        if participant_call_sid:
            _track_interaction_member(conference_name, event_type, participant_call_sid)
        if outcome == CONFERENCE_EVENT_ENDED:
            return jsonify({'status': 'ok'})


    conference = Conference.get_by_name(conference_name)
    if not conference:
        logger.warning(f"Conference not found: {conference_name}")
        return jsonify({'status': 'conference_not_found'}), 200
    if conference.status != 'active':
        # Its end has been recorded, with everyone in it marked as left; a
        # leave that arrives after the end has nothing left to do.
        return jsonify({'status': 'conference_ended'}), 200

    from app import socketio

    if event_type in ['join', 'participant-join']:
        logger.info(f"Participant {participant_call_sid} joined conference {conference_name}")

        existing = ConferenceParticipant.get_active_by_call_sid(participant_call_sid)
        if not existing:
            participant_type = 'customer'  # Default
            participant_id = participant_call_sid

            if conference.conference_type == 'agent' and conference.owner_user_id:
                # The first participant in an agent conference is usually the agent.
                agent_participant = conference.get_agent_participant()
                if not agent_participant:
                    participant_type = 'agent'
                    participant_id = str(conference.owner_user_id)

            call = Call.find_by_sid(participant_call_sid)
            call_id = call.id if call else None

            # A leg served by agent-conference is whoever it was served to:
            # the answering agent, a backup, a supervisor. Typed 'customer'
            # like any other leg, an agent would not be found as an agent
            # (mute, return and transfer look their participant up), and the
            # call's page would list their line as a second caller.
            member = _member(participant_call_sid) if call is None else None
            if member is not None and member.get('agent_id') is not None:
                participant_type = _MEMBER_PARTICIPANT_TYPES.get(member.get('type'), 'supervisor')
                participant_id = str(member['agent_id'])

            participant = ConferenceParticipant(
                conference_id=conference.id,
                call_id=call_id,
                participant_type=participant_type,
                participant_id=participant_id,
                call_sid=participant_call_sid,
                status='active',
                joined_at=datetime.utcnow()
            )
            db.session.add(participant)
            db.session.commit()

            socketio.emit('conference_participant_joined', {
                'conference_name': conference_name,
                'conference_id': conference.id,
                'participant': participant.to_dict(),
                'participant_count': conference.get_active_participant_count()
            }, room=f'conference:{conference_name}')

            # A customer joining moves their 'connecting' leg to 'active'.
            if participant_type == 'customer' and call:
                # In an interaction conference the caller joins when their
                # agent answers (queue_dispatch.bring_caller_to_agent), before
                # the agent's own line has connected, and the call goes active
                # when that line does. Made active here, an agent whose dial
                # failed would leave the caller alone in the conference with
                # nothing to re-queue them (call_offers acts only on
                # 'assigned'). Its 'connecting' legs are backup rings.
                interaction_caller = conference_name.startswith('interaction-')
                connecting_leg = None if interaction_caller else CallLeg.query.filter_by(
                    call_id=call.id,
                    conference_name=conference_name,
                    status='connecting'
                ).first()

                if connecting_leg:
                    connecting_leg.status = 'active'
                    logger.info(f"Updated call leg {connecting_leg.id} status to 'active'")

                # The customer is now in an agent's conference (not an
                # interaction one), so the call is human-handled whatever
                # state it came from, including 'ai_active' after an AI to
                # human handoff. Left at handler_type 'ai', the contact page
                # would render AI-mode UI with a human on the call.
                NON_TERMINAL_PRE_ACTIVE = {
                    'connecting', 'queued', 'ringing',
                    'ai_active', 'answered', 'waiting', 'assigned',
                    'on_hold',  # rejoin after hold flips back to active
                }
                if call.status in NON_TERMINAL_PRE_ACTIVE and not interaction_caller:
                    prev_status = call.status
                    call.handler_type = 'human'
                    call.assigned_agent_id = call.assigned_agent_id or conference.owner_user_id
                    if not call.answered_at:
                        call.answered_at = datetime.utcnow()
                    call.update_status('active')
                    logger.info(
                        f"Conference join: call {call.id} status "
                        f"{prev_status!r} → 'active', handler_type → 'human'"
                    )

                db.session.commit()

                emit_call_update(call)

                # Start live_translate if routing flagged this call as needing
                # it (the selected agent doesn't speak the caller's language).
                start_translation_in_background(call, participant_call_sid)

            elif participant_type in ('agent', 'backup') and call is None:
                # An agent's line on a translated call: their half of the
                # translation runs on it.
                conference_call = (Call.query.filter_by(conference_name=conference_name)
                                   .order_by(Call.id.desc()).first())
                if conference_call is not None and conference_call.needs_translation:
                    speaker = None
                    if str(participant_id or '').isdigit():
                        speaker = db.session.get(User, int(participant_id))
                    _translate_agent_leg(conference_call, participant_call_sid, speaker)

            # Tell the agent's room when the customer joins. The room name
            # must match what the authenticate handler uses: str(user_id).
            #
            # Only the caller's leg has a Call row; a leg nobody can place is
            # still typed 'customer' above. Announced as a customer, such a
            # line would carry its own leg id as a phone number, and the page
            # would look up a contact with no phone (400) and leave the
            # caller's page for the call list. The payload carries what the
            # page reads for the connected customer, in the call_assignment
            # shape (call_id is the SID).
            is_caller = call is not None or conference.conference_type == 'agent'
            if participant_type == 'customer' and conference.owner_user_id and is_caller:
                # The customer's number: who called in, or who we dialled.
                customer_number = None
                if call:
                    customer_number = (call.destination if call.direction == 'outbound'
                                       else call.from_number)
                socketio.emit('customer_routed_to_conference', {
                    'conference_name': conference_name,
                    'customer_call_sid': participant_call_sid,
                    'call_id': call.signalwire_call_sid if call else participant_call_sid,
                    'call_db_id': call_id,
                    'caller_number': customer_number,
                    'queue_id': call.queue_id if call else None,
                    'conference_id': conference.id,
                    'customer_info': {
                        'phone': customer_number if call else participant_call_sid,
                        'contact_id': call.contact_id if call else None,
                    }
                }, room=str(conference.owner_user_id))

    elif event_type in ['leave', 'participant-leave']:
        logger.info(f"Participant {participant_call_sid} left conference {conference_name}")

        participant = ConferenceParticipant.get_active_by_call_sid(participant_call_sid)
        if participant:
            # Every leave is a real leave: hold keeps everyone in the
            # conference (app/services/call_hold.py).
            participant.leave()

            # If the customer left, end the call leg and update the call
            # status. Not for interaction conferences: there a caller's leave
            # is handled by _track_interaction_member (caller_presence), which
            # tells a hangup from a handoff or an agent's dropped line.
            # Completing on every leave would end the call when the agent's
            # line dropped, so the caller couldn't be put back in the queue.
            if participant.participant_type == 'customer' and not conference_name.startswith('interaction-'):
                call = Call.find_by_sid(participant_call_sid)
                from app.services.call_transfer import transfer_pending
                if call and (
                    (call.status == 'waiting' and call.assigned_agent_id is None)
                    or transfer_pending(call)
                ):
                    # Returned to queue (or transferred to a named agent,
                    # app/services/call_transfer.py, same mechanics). The
                    # agent's exit ends the conference under the caller by
                    # design (the agent's member joins with end_on_exit), and
                    # call_control commits the return before the agent's
                    # browser hangs up. This leave is the handoff working, not
                    # the call ending: the caller's leg is fetching
                    # /api/queues/after-conference to re-enter the hold
                    # cycle. Completing here would tear down a caller just
                    # promised another agent. Instead, verify shortly that
                    # the leg survived; if it never checks in, the delayed
                    # task closes the row (no call-state webhook will, since
                    # SWML-parked legs don't deliver one).
                    from app.services.queue_dispatch import (
                        schedule_return_verify,
                    )
                    schedule_return_verify(
                        participant_call_sid, call.workspace_id,
                    )
                    logger.info(
                        f"Customer {participant_call_sid} left conference "
                        f"{conference_name} while returned-to-queue: "
                        f"scheduled survival verify instead of completing"
                    )
                elif call:
                    active_leg = CallLeg.query.filter_by(
                        call_id=call.id,
                        conference_name=conference_name,
                        status='active'
                    ).first()

                    if active_leg:
                        active_leg.end_leg(reason='customer_left')
                        logger.info(f"Ended call leg {active_leg.id} - customer left conference")

                    if call.status not in ['completed', 'ended']:
                        call.update_status('completed')
                        logger.info(f"Updated call {call.id} status to 'completed'")

                    db.session.commit()

                    # Finalize caller memory on this terminal path too.
                    from app.services.contact_enrichment import (
                        finalize_call_memory,
                    )
                    finalize_call_memory(call)

                    # The frontend drops it from active calls.
                    emit_call_update(call)

            db.session.commit()

            socketio.emit('conference_participant_left', {
                'conference_name': conference_name,
                'conference_id': conference.id,
                'participant': participant.to_dict(),
                'participant_count': conference.get_active_participant_count()
            }, room=f'conference:{conference_name}')

            # If the customer left, tell the agent. The room name must match
            # what the authenticate handler uses: str(user_id).
            if participant.participant_type == 'customer' and conference.owner_user_id:
                socketio.emit('customer_left_conference', {
                    'conference_name': conference_name,
                    'customer_call_sid': participant_call_sid,
                    'participant_id': participant.participant_id
                }, room=str(conference.owner_user_id))

    elif event_type in ['speak-start', 'speak-stop']:
        # Speaking status, for UI indicators.
        is_speaking = event_type == 'speak-start'
        socketio.emit('conference_participant_speaking', {
            'conference_name': conference_name,
            'participant_call_sid': participant_call_sid,
            'is_speaking': is_speaking
        }, room=f'conference:{conference_name}')

    return jsonify({'status': 'ok'})


def _require_conference_control(conference, user):
    """Return an (jsonify, status) abort tuple, or None to allow.

    The conference control routes need only @require_auth, and
    conference_name is derivable (``interaction-<call_sid>``), so without
    this any authenticated user could mute participants or end another
    visitor's conference. Allows only supervisors/admins or an agent who is
    an active participant in this conference.
    """
    role = getattr(user, 'role', '') or ''
    if role in SUPERVISORY_ROLES:
        return None
    part = ConferenceParticipant.query.filter_by(
        conference_id=conference.id,
        participant_type='agent',
        participant_id=str(user.id),
        status='active',
    ).first()
    if part:
        return None
    return jsonify({
        'error': "You are not a participant in this conference",
    }), 403


@conferences_bp.route('/<conference_name>/participants', methods=['GET'])
@require_auth
def get_conference_participants(conference_name):
    """Get list of participants in a conference."""
    conference = Conference.get_active_by_name(conference_name)
    if not conference:
        return jsonify({'error': 'Conference not found'}), 404

    participants = conference.participants.filter_by(status='active').all()

    return jsonify({
        'conference': conference.to_dict(),
        'participants': [p.to_dict() for p in participants]
    })


@conferences_bp.route('/<conference_name>/end', methods=['POST'])
@require_auth
def end_conference(conference_name):
    """End a conference and disconnect all participants."""
    conference = Conference.get_active_by_name(conference_name)
    if not conference:
        return jsonify({'error': 'Conference not found'}), 404

    # Only a participant (or supervisor/admin) may end the conference.
    control_check = _require_conference_control(conference, request.current_user)
    if control_check is not None:
        return control_check

    try:
        from app.services.signalwire_api import SignalWireAPI
        sw_api = SignalWireAPI()
        sw_api.end_conference(conference_name)

        conference.end_conference()
        db.session.commit()

        # To the conference's workspace.
        from app import socketio
        from app.services.ws_rooms import workspace_room
        socketio.emit('conference_ended', {
            'conference_name': conference_name,
            'conference_id': conference.id
        }, room=workspace_room(conference.workspace_id))

        return jsonify({'success': True, 'conference_name': conference_name})

    except Exception as e:
        logger.error(f"Failed to end conference: {str(e)}")
        return safe_error('Failed to end conference', e, 500)


@conferences_bp.route('/<conference_name>/mute/<participant_call_sid>', methods=['POST'])
@require_auth
def mute_participant(conference_name, participant_call_sid):
    """Mute or unmute a participant."""
    data = request.get_json() or {}
    muted = data.get('muted', True)

    # Resolve and authorize the conference before touching a participant.
    conference = Conference.get_active_by_name(conference_name)
    if not conference:
        return jsonify({'error': 'Conference not found'}), 404
    control_check = _require_conference_control(conference, request.current_user)
    if control_check is not None:
        return control_check

    # In this conference: the gate above authorised the requester for it, not
    # for whatever conference the leg is in.
    participant = ConferenceParticipant.get_active_by_call_sid(participant_call_sid)
    if not participant or participant.conference_id != conference.id:
        return jsonify({'error': 'Participant not found'}), 404

    try:
        from app.services.signalwire_api import SignalWireAPI
        sw_api = SignalWireAPI()
        sw_api.mute_participant(conference_name, participant_call_sid, muted)

        participant.mute(muted)
        db.session.commit()

        return jsonify({
            'success': True,
            'participant_call_sid': participant_call_sid,
            'muted': muted
        })

    except Exception as e:
        logger.error(f"Failed to mute participant: {str(e)}")
        return safe_error('Failed to mute participant', e, 500)


@conferences_bp.route('/active', methods=['GET'])
@require_auth
def get_active_conferences():
    """Get all active conferences."""
    conferences = db.session.query(Conference).filter_by(status='active').all()

    return jsonify({
        'conferences': [c.to_dict(include_participants=True) for c in conferences]
    })


# ============================================================================
# Dial-Out Endpoints (for outbound calls that join conference)
# ============================================================================

ON_A_CALL = "You're on a call. End it or hand it on before you place another."


def _call_held_elsewhere(agent_id, conference_name):
    """The live call ``agent_id`` is on in a conference other than
    ``conference_name``, or None. One call at a time, as Take and takeover:
    the page lets an agent who is Busy call out (their Busy may be stale), and
    a second tab doesn't know about the first tab's call, so the server says."""
    from app.services import agent_presence
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client
    rdb = get_redis_client()
    state = QueueService(rdb).get_agent_status(str(agent_id)) if rdb else {}
    holding = agent_presence.call_holding(agent_id, state)
    if holding is not None and holding.conference_name != conference_name:
        return holding
    return None


@conferences_bp.route('/<conference_name>/dial-out', methods=['POST'])
@require_auth
def dial_out_to_conference(conference_name):
    """Initiate an outbound call and connect them to the agent's conference.

    This is used when an agent (already in their conference) wants to call someone.
    The called party, when they answer, is connected into the agent's conference.

    Hosted mode follows the same outbound policy as /api/calls: a visitor
    may only dial their own verified number, under the per-hour cap, so the
    conference dial-out demo works without opening arbitrary PSTN dialing.
    """
    data = request.get_json()
    phone_number = data.get('phone_number')
    contact_id = data.get('contact_id')
    context = data.get('context', {})

    if not phone_number:
        return jsonify({'error': 'phone_number is required'}), 400

    # contact_id is client input: resolve it in the caller's workspace
    # before it is bound to the Call, and drop foreign or unknown ids so the
    # memory writers can't be steered across tenants.
    if contact_id:
        from app.models import Contact
        if Contact.query.get(contact_id) is None:
            logger.warning(
                'conference dial-out: dropping unresolvable contact_id %r',
                contact_id,
            )
            contact_id = None

    current_user_id = request.current_user.id

    from app.utils.demo_config import is_demo_mode
    if is_demo_mode():
        from app.hosted import hooks
        denial = hooks.outbound_denial(request.current_user.workspace_id, phone_number)
        if denial:
            return jsonify(denial[0]), denial[1]

    # The agent's Call Fabric client may have started the conference before
    # this request, with no record of it here yet; create one if so.
    conference = Conference.get_active_by_name(conference_name)
    if not conference:
        conference = Conference(
            conference_name=conference_name,
            conference_type='interaction',
            owner_user_id=current_user_id,
            status='active',
            created_at=datetime.utcnow()
        )
        db.session.add(conference)
        db.session.commit()
        logger.info(f"Created conference record for outbound dial: {conference_name}")

    if conference.owner_user_id != current_user_id:
        return jsonify({'error': 'You do not own this conference'}), 403
    if _call_held_elsewhere(current_user_id, conference_name) is not None:
        return jsonify({'error': ON_A_CALL, 'code': 'on_a_call'}), 409

    try:
        from app.services.signalwire_api import SignalWireAPI
        sw_api = SignalWireAPI()

        base_url = get_base_url()
        # On answer, this webhook returns the SWML that joins the conference.
        answer_url = f"{base_url}/api/conferences/{conference_name}/outbound-answer"
        # Call state events (ringing, answered, ended) go here.
        call_state_url = f"{base_url}/api/conferences/{conference_name}/call-state"

        logger.info(f"Dial-out: {phone_number} -> conference {conference_name}")
        logger.debug("Outbound answer URL prepared: %s", urlparse(answer_url).path)
        logger.info(f"Call State URL: {call_state_url}")

        result = sw_api.create_call(
            to=phone_number,
            swml_url=signed_webhook_url(answer_url),
            status_callback=signed_webhook_url(call_state_url)
        )

        call_sid = result.sid if hasattr(result, 'sid') else result.get('call_id')

        call = Call(
            signalwire_call_sid=call_sid,
            user_id=current_user_id,
            contact_id=contact_id,
            from_number=sw_api.from_number,
            destination=phone_number,
            destination_type='phone',
            direction='outbound',
            handler_type='human',
            status='ringing',
            conference_name=conference_name,
            created_at=datetime.utcnow()
        )
        db.session.add(call)

        if contact_id:
            from app.models import Contact
            contact = Contact.query.get(contact_id)
            if contact:
                contact.last_interaction_at = datetime.utcnow()
                contact.total_calls = (contact.total_calls or 0) + 1

        db.session.commit()

        emit_call_update(call)

        return jsonify({
            'success': True,
            'call_sid': call_sid,
            'call_id': call.id,
            'conference_name': conference_name,
            'phone_number': phone_number
        })

    except Exception as e:
        logger.error(f"Failed to dial out: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Failed to dial out', e, 500)


@conferences_bp.route('/<conference_name>/outbound-answer', methods=['POST', 'GET'])
@require_webhook_auth
def outbound_answer_webhook(conference_name):
    """SWML webhook for when an outbound call is answered.

    Returns SWML with join_conference that adds the answered party to the agent's conference.
    Called by SignalWire with the signed URL dial-out hands it: the document
    carries the signed conference status URL, so it isn't anyone's to fetch.
    """
    logger.info(f"Outbound call answered, joining conference: {conference_name}")
    logger.info("Outbound-answer webhook request: %s", request_summary(request))

    call_sid = request.form.get('CallSid') or request.form.get('call_id')
    from_number = request.form.get('From')
    to_number = request.form.get('To')

    logger.info(
        "Outbound answer call=%s from=%s to=%s",
        call_sid,
        mask_phone(from_number),
        mask_phone(to_number),
    )

    base_url = get_base_url()
    status_callback = signed_webhook_url(f"{base_url}/api/conferences/{conference_name}/status")

    swml = {
        "version": "1.0.0",
        "sections": {
            "main": [
                {
                    "join_conference": {
                        "name": conference_name,
                        "start_on_enter": False,  # Agent should already be there
                        "end_on_exit": True,      # End conference when customer hangs up
                        "beep": "onEnter",        # Beep when customer joins
                        "status_callback": status_callback,
                        "status_callback_event": "join leave"
                    }
                }
            ]
        }
    }

    logger.debug("Returning outbound-answer conference SWML")

    return jsonify(swml)


@conferences_bp.route('/<conference_name>/call-state', methods=['POST'])
@require_webhook_auth
def call_state_webhook(conference_name):
    """Handle call state events for outbound calls.

    Called by SignalWire when call state changes (created, ringing, answered, ended).
    Updates the Call record and emits socket events to update the UI.

    Signed like every other callback, and it moves only the call dialed into
    this conference: an 'ended' here hangs the call up, so a sid alone (every
    workspace member sees them) must not be enough to end someone's call.
    """
    data = request.get_json() if request.is_json else request.form.to_dict()

    logger.info(f"Call state webhook for conference {conference_name}")
    logger.info("Call state request: %s", request_summary(request, data))

    # SignalWire's call-state callback (event_type calling.call.state) carries
    # call_id and call_state under params; top-level / cXML names kept too.
    params = data.get('params') if isinstance(data.get('params'), dict) else {}
    call_sid = params.get('call_id') or data.get('call_id') or data.get('CallSid')
    call_state = params.get('call_state') or data.get('call_state') or data.get('CallStatus')

    if not call_sid:
        logger.warning("No call_id in call state webhook")
        return jsonify({'status': 'no_call_id'}), 200

    call = Call.find_by_sid(call_sid)
    if not call:
        logger.warning(f"Call not found for SID: {call_sid}")
        return jsonify({'status': 'call_not_found'}), 200
    if call.conference_name != conference_name:
        logger.warning(
            "Call state for call %s ignored: it is not the call in conference %s",
            call.id, conference_name,
        )
        return jsonify({'status': 'not_this_conference'}), 200

    # Map SignalWire call states to our statuses
    state_mapping = {
        'created': 'ringing',
        'ringing': 'ringing',
        'answered': 'active',
        'ended': 'ended',
        'failed': 'failed',
        'busy': 'failed',
        'no-answer': 'failed'
    }

    new_status = state_mapping.get(call_state, call_state)
    old_status = call.status

    # Events can arrive out of order. A ringing or answered that lands after
    # the call has ended must not bring it back. The row is locked and read
    # again first, so an end being written by another request is seen.
    call = (db.session.query(Call).filter_by(id=call.id)
            .with_for_update().populate_existing().first()) or call
    old_status = call.status
    if old_status in Call.TERMINAL_STATUSES and new_status not in Call.TERMINAL_STATUSES:
        logger.info(
            "Call state %s for call %s ignored: the call has already ended",
            call_state, call.id)
        return jsonify({'status': 'call_already_ended'}), 200

    if new_status and new_status != old_status:
        if new_status == 'active':
            call.handler_type = 'human'
            call.assigned_agent_id = call.assigned_agent_id or call.user_id
            call.answered_at = call.answered_at or datetime.utcnow()
        call.update_status(new_status)
        logger.info(f"Call {call.id} status: {old_status} -> {new_status}")

        db.session.commit()

        # Dial-out terminal events don't go through /api/webhooks/call-status,
        # so finalize caller memory here (a no-op for non-terminal states).
        from app.services.contact_enrichment import finalize_call_memory
        finalize_call_memory(call)

        emit_call_update(call)

        # call_ended for terminal states, as webhooks.py does.
        if new_status in ['ended', 'failed', 'completed']:
            from app import socketio
            from app.services.ws_rooms import workspace_room
            call_ended_data = {
                'callId': call.id,
                'call_sid': call.signalwire_call_sid,
                'reset_ui': True
            }
            socketio.emit('call_ended', call_ended_data,
                          room=workspace_room(call.workspace_id))

    return jsonify({'status': 'ok'})

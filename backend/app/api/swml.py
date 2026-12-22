from datetime import datetime
import secrets
from flask import request, jsonify
from app import db, redis_client
from app.api import swml_bp
from app.models import Call, CallLeg, WebhookEvent, User, Conference, ConferenceParticipant
from app.models.system_config import SystemConfig
from app.utils.request_logging import mask_phone, request_summary
from app.utils.signalwire_signature import require_signalwire_signature
from app.utils.url_utils import get_base_url, signed_webhook_url
from app.utils.demo_config import is_demo_mode
import base64
import logging
import json

logger = logging.getLogger(__name__)


def _closes_the_call_if_no_answer_is_sent(view):
    """The inbound routes record the call as answered by the AI and then
    build the document that answers it. If building it fails, nothing
    answers and SignalWire gets an error, but the call would sit in Active
    Calls as an AI call until the watchdog reaped it, up to three hours
    later. This closes it as failed and still returns the error to
    SignalWire."""
    import functools

    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        try:
            return view(*args, **kwargs)
        except Exception:
            try:
                db.session.rollback()
                # Only the call this request itself marked answered. Two
                # requests for one call can overlap, and the one that fails
                # must not close the call the other is answering.
                from flask import g
                marked = getattr(g, 'marked_answered_call_id', None)
                call = db.session.get(Call, marked) if marked else None
                if call is not None and call.status == 'ai_active':
                    from app.services.call_watchdog import reap_call
                    reap_call(call, final_status='failed', end_leg=False)
                    logger.error("initial-call: no answer document for call %s; "
                                 "closed as failed", call.id)
            except Exception as cleanup_error:
                logger.error("initial-call: could not close the unanswered call: %s",
                             cleanup_error)
            raise
    return wrapper


@swml_bp.route('/initial-call', methods=['POST'])
@require_signalwire_signature
@_closes_the_call_if_no_answer_is_sent
def initial_call():
    """Return SWML for initial call setup with transcription."""
    # Handle JSON data from SignalWire
    data = request.get_json() if request.is_json else request.form.to_dict()

    logger.info("SWML REQUEST: /api/swml/initial-call call_id=%s",
                data.get('call', {}).get('call_id'))
    logger.debug("Payload shape: %s", request_summary(request, data))

    # Extract call information from the JSON structure
    call_data = data.get('call', {})
    call_id = call_data.get('call_id')
    from_number = call_data.get('from_number')
    to_number = call_data.get('to_number')
    project_id = call_data.get('project_id')
    space_id = call_data.get('space_id')
    call_state = call_data.get('call_state')
    direction = call_data.get('direction')

    logger.info(
        "Extracted call=%s from=%s to=%s state=%s",
        call_id,
        mask_phone(from_number),
        mask_phone(to_number),
        call_state,
    )

    # Hosted demo only: per-caller-ID inbound ratelimit. If this
    # number has hit its hourly cap, return a polite "try later" SWML
    # before we provision any DB rows or kick off the AI agent.
    from app.hosted import hooks
    _reject = hooks.inbound_ratelimit_reject(from_number)
    if _reject is not None:
        logger.info(
            "Inbound call from %s rejected by hosted ratelimit",
            mask_phone(from_number),
        )
        return jsonify(_reject)

    # Store or update call in database
    call = Call.find_by_sid(call_id)

    # Verify-first gate (hosted mode only): a new inbound call is accepted
    # only from a number bound to a live workspace. Anything else gets a
    # polite reject document and no Call or Contact rows (one log line and
    # a Redis counter). Outbound dials (calls.py initiate, callbacks.py
    # dial) also fetch this document, but those routes create the Call row
    # as soon as the dial request returns, before the far end answers and
    # SignalWire fetches this, so they resolve above and skip the gate.
    # The gate does not look at ``direction``: that field is in the
    # request body, and a spoofed ``direction: outbound`` would skip
    # verify-first and mint an unverified Call/Contact row.
    ws_binding = None
    if not call and is_demo_mode():
        ws_binding = hooks.workspace_for_number(from_number)
        if ws_binding is None:
            logger.info(
                "initial-call: rejecting inbound from unverified number (call %s)",
                call_id,
            )
            hooks.note_rejected_inbound(from_number, 'initial-call')
            return jsonify(hooks.unverified_reject_swml())

    if not call:
        owner_user_id = None
        ws_id = None
        if ws_binding is not None:
            # Verified inbound: the call (and its contact) belong to the
            # bound workspace, attributed to the visitor who paired the
            # number. All downstream privacy rides on these two columns.
            ws_id, owner_user_id = ws_binding
            logger.info(
                "initial-call: attributed call %s to workspace %s (user %s)",
                call_id, ws_id, owner_user_id,
            )
        else:
            # Clone-and-own: the synthetic system user satisfies the FK on
            # Call.user_id (nobody logs in as it). Hosted mode never reaches
            # this branch for inbound, because the verify-first gate above
            # has already rejected unbound callers.
            from app.models import User
            from app.models.user import inbound_call_owner
            owner_user_id = inbound_call_owner().id

        # Look up or create the contact for from_number, scoped to the
        # attributed workspace in hosted mode (phone is unique per
        # workspace, so an unscoped lookup could bind another tenant's
        # contact).
        #
        # Goes through contact_directory rather than its own
        # query-then-insert: hosted-demo pairing seeds a contact for the
        # visitor's own number and can be committing it while this request
        # runs, so both sides have to agree on the key and survive losing
        # the race. That module explains why a pre-check can't fix it.
        contact = None
        contact_id = None
        if from_number:
            from app.services.contact_directory import resolve_contact
            contact = resolve_contact(
                ws_id,  # None: the flush stamper picks the default (clone-and-own)
                from_number,
                display_name=from_number,  # phone as display name initially
                account_tier='free',
                account_status='prospect',
            )
            if contact is not None:
                db.session.flush()  # Get the ID
                contact_id = contact.id
                logger.info(
                    "Resolved contact for %s: ID %s",
                    mask_phone(from_number),
                    contact_id,
                )
                # Update last interaction timestamp
                contact.last_interaction_at = datetime.utcnow()
                contact.total_calls = (contact.total_calls or 0) + 1
            else:
                # resolve_contact returns None when from_number can't be a
                # dialable key (withheld or anonymous caller ID, a short
                # code, a SIP URI). The call is still valid without a
                # contact, so take it.
                logger.info(
                    "No contact for unkeyable caller %s: proceeding without one",
                    mask_phone(from_number),
                )

        # A call with no row yet is inbound (someone dialled our number),
        # and it goes to the AI agent first.
        call = Call(
            signalwire_call_sid=call_id,
            user_id=owner_user_id,
            contact_id=contact_id,  # Link to contact
            from_number=from_number,  # Store caller's number
            destination=to_number or 'unknown',
            destination_type='phone' if (to_number and to_number.startswith('+')) else 'sip',
            direction=direction or 'inbound',  # Use direction from SignalWire, default to inbound
            handler_type='ai',  # Initial calls go to AI agent
            status=call_state or 'initiated',
            transcription_active=True,
            workspace_id=ws_id,  # None: the flush stamper derives or defaults it
        )
        db.session.add(call)
        logger.info(
            "Created new call %s with from_number=%s contact_id=%s",
            call_id,
            mask_phone(from_number),
            contact_id,
        )
    else:
        # Update existing call
        call.update_status(call_state)
        # Update from_number if not already set
        if from_number and not call.from_number:
            call.from_number = from_number
            logger.info(
                "Updated call %s with from_number=%s",
                call_id,
                mask_phone(from_number),
            )

    db.session.commit()

    # Log the webhook event for debugging (after call is saved)
    # Use the call.id (primary key) not call_id (SignalWire ID) for the foreign key
    WebhookEvent.log_event(
        event_type='swml_request',
        payload=data,
        call_id=call.id if call else None
    )

    # Immediately mark call as ai_active since we're transferring to AI agent
    # This makes it appear in the Agent Dashboard as "AI Active"
    call.update_status('ai_active')

    # Create the initial AI leg for tracking, with no Conference row: the
    # AI leg is a transfer to the agent's own SWML, not a conference join
    # (the document below has no `join_conference`). CallLeg.conference_id
    # is nullable and stays null for AI legs. A conference exists only
    # once the AI hands off to a person.
    existing_leg = CallLeg.get_active_leg(call.id)
    if not existing_leg:
        CallLeg.create_initial_leg(
            call=call,
            leg_type='ai_agent',
            ai_agent_name='Receptionist',
        )

    db.session.commit()
    from flask import g
    g.marked_answered_call_id = call.id

    # Emit WebSocket event so frontend sees the active AI call
    from app import socketio
    call_data = {
        'call_sid': call_id,
        'signalwire_call_sid': call_id,  # Include for frontend compatibility
        'id': call.id,
        'contact_id': call.contact_id,  # Link to contact for frontend
        'phoneNumber': from_number or 'unknown',  # Show caller's number
        'from_number': from_number,  # Explicitly include for clarity
        'status': 'ai_active',  # Dashboard status
        'handler_type': 'ai',  # Explicitly mark as AI call
        'internal_status': 'ai_active',
        'destination': to_number or 'unknown',
        'destination_type': 'phone' if (to_number and to_number.startswith('+')) else 'sip',
        'transcription_active': True,
        'startTime': call.created_at.isoformat() if call.created_at else None,
        'created_at': call.created_at.isoformat() if call.created_at else None,
        'answered_at': call.answered_at.isoformat() if call.answered_at else None,
        'user_id': call.user_id,
        'queueId': 'general'
    }

    # Only to the call's workspace, whose agents see the AI-active call.
    from app.services.ws_rooms import workspace_room
    ws_room = workspace_room(call.workspace_id)
    socketio.emit('call_update', {'call': call_data}, room=ws_room)
    socketio.emit('call_status', call_data, room=ws_room)

    logger.info(f"Emitted AI call to workspace agents: {call_id}")

    # The public URL for callbacks (runtime setting, else PUBLIC_URL in env).
    base_url = get_base_url()
    logger.info(f"Using base URL: {base_url}")

    # A number pointed straight at a queue's AI specialist names the queue
    # by slug. The slug is looked up here, once the call's workspace is
    # known: two workspaces can each have a "sales", and an unscoped lookup
    # would take the route from whichever came first.
    _target_slug = None
    _route_override = None
    _wanted_slug = request.environ.get('_target_ai_queue_slug_wanted')
    if _wanted_slug:
        from app.models import Queue
        _queue = (Queue.query.execution_options(workspace_bypass=True)
                  .filter_by(slug=_wanted_slug, is_active=True,
                             workspace_id=call.workspace_id).first())
        if _queue and _queue.ai_agent_route:
            _route_override, _target_slug = _queue.ai_agent_route, _queue.slug
            logger.info("AI specialist routing for queue '%s' -> %s",
                        _wanted_slug, _queue.ai_agent_route)
        else:
            logger.warning(
                "AI specialist route requested for queue '%s' but the call's "
                "workspace has no such active queue with an AI route: falling "
                "back to triage", _wanted_slug)
    initial_handler = (
        _route_override
        or SystemConfig.get('route.initial_handler', '/receptionist')
    )

    # The caller's leg is transferred straight to the admin-configured AI
    # agent's SWML. There is no conference until the AI hands off to a
    # person. No hangup callback is possible for this leg (call_watchdog
    # explains); a `set: {call_state_url}` here would only be a script
    # variable.
    main_section: list = ["answer"]

    # Verbs that run once we know a person is on the line. Built separately
    # from main_section so the AMD branch below can gate all of it.
    post_answer: list = []

    # No recording in DEMO_MODE: visitors might say sensitive things in the
    # public sandbox, and it avoids the consent question. Other deployments
    # record every call.
    if not is_demo_mode():
        # Two-party-consent states require the announcement before
        # recording starts. The toggle and message live in SystemConfig so
        # admins can change them without a deploy.
        if SystemConfig.get('recording.consent_enabled', 'true').strip().lower() == 'true':
            # In the contact's documented language when we have one (the
            # call's own language isn't known yet: triage records it).
            from app.services.consent_notice import consent_notice, notice_language, swml_play
            contact = call.contact if call else None
            language = notice_language(getattr(contact, 'preferred_language', None))
            post_answer.append(swml_play(consent_notice(language)))
        post_answer.append({
            "record_call": {
                "format": "mp3",
                "stereo": False,
                "beep": False,
                "status_url": signed_webhook_url(f"{base_url}/api/webhooks/recording-status"),
            }
        })

    # Diagnostic switch: diagnostics.live_transcribe_enabled=false leaves
    # platform live_transcribe off, for A/B calls when media on a call
    # (TTS, recording and transcript delivery together) dies mid-call and
    # transcription is a suspect. Those calls lose the live transcript
    # panel. Default true.
    if SystemConfig.get('diagnostics.live_transcribe_enabled', 'true').strip().lower() == 'true':
        # The params (including no ai_summary on this leg, and the VAD
        # tuning) live in call_language.ai_leg_transcribe_start_params,
        # shared with the mid-call language restart so the two can't drift.
        # Transcription is pinned to one language per session, so start in
        # the best language known now: the call's own, else the contact's
        # documented language, which is also the language the agent opens
        # in. set_caller_language restarts the session if the AI detects a
        # different one mid-call.
        from app.services.call_language import (
            ai_leg_transcribe_start_params, derive_call_language,
        )
        post_answer.append({
            "live_transcribe": {
                "action": {
                    "start": ai_leg_transcribe_start_params(
                        base_url, derive_call_language(call)
                    )
                }
            }
        })

    # Sign call_db_id so the public agent route can't be used as a confused
    # deputy to render another workspace's config. The agent forwards this
    # token to /api/internal/call-context, which rejects an unsigned or
    # forged call_db_id.
    from app.utils.url_utils import call_context_token
    _ctk = call_context_token(call.id)
    agent_dest = f"{base_url}{initial_handler}?call_db_id={call.id}&ctk={_ctk}"
    if _target_slug and initial_handler.rstrip('/') == '/specialist':
        from urllib.parse import quote as _quote
        agent_dest += f"&queue={_quote(str(_target_slug))}"

    # A dial-out through this route (a callback dial) carries ai_context on
    # its Call row, written by the dialling route. The agent only sees it if
    # it is forwarded, so pass a compact whitelist as ?ctx= (the same
    # mechanism as /api/ai/outbound-swml), with values capped to keep the
    # URL bounded. Inbound calls have a fresh row with no ai_context.
    if call.direction == 'outbound' and call.ai_context:
        _ctx_src = call.ai_context_dict
        _ctx = {
            k: _ctx_src[k]
            for k in (
                'customer_name', 'company', 'reason', 'department',
                'urgency', 'additional_info', 'caller_language',
                'callback', 'callback_reason', 'callback_requested_at',
            )
            if _ctx_src.get(k) not in (None, '')
        }
        if _ctx:
            # Clamp values (URL budget) and version the envelope.
            _ctx = {
                k: (v[:297] + '...' if isinstance(v, str) and len(v) > 300 else v)
                for k, v in _ctx.items()
            }
            _ctx['ctxv'] = 1
            _ctx_b64 = base64.urlsafe_b64encode(
                json.dumps(_ctx).encode()
            ).decode()
            agent_dest += f"&ctx={_ctx_b64}"
            logger.info(
                "initial-call: re-injecting stored context (keys: %s) for "
                "outbound call %s", sorted(_ctx.keys()), call.id,
            )

    post_answer.append(
        # The caller's leg runs the AI agent's SWML directly.
        {
            "transfer": {
                "dest": agent_dest
            }
        }
    )

    # Callback dial-outs pass ?amd=1 so the AI never delivers its opening
    # to a voicemail greeting (outbound AI runs its own detect_machine in
    # ai_control.outbound_ai_swml). detect_machine sets detect_result (human |
    # machine | fax | unknown); unknown proceeds like human rather than
    # dropping a real person. Inbound calls skip AMD: the caller dialled us.
    if request.args.get('amd') == '1':
        main_section.append({
            "detect_machine": {
                # Keep detecting until the greeting/beep ends so the machine
                # branch leaves its message after the beep, not over it.
                "detect_message_end": True,
            }
        })
        main_section.append({
            "switch": {
                "variable": "detect_result",
                "case": {
                    "machine": [{
                        "transfer": {
                            "dest": f"{base_url}/api/swml/voicemail-detected?call_db_id={call.id}&ctk={_ctk}"
                        }
                    }],
                    "fax": ["hangup"],
                },
                "default": post_answer,
            }
        })
    else:
        main_section.extend(post_answer)

    swml_response = {
        "version": "1.0.0",
        "sections": {"main": main_section},
    }

    logger.debug("SWML response prepared for /api/swml/initial-call")

    return jsonify(swml_response)


@swml_bp.route('/ai-specialist/<queue_slug>', methods=['POST'])
@require_signalwire_signature
def ai_specialist(queue_slug):
    """SWML entry point for phone numbers that route directly to a queue's AI
    specialist (skipping the receptionist's triage). Settings > Phone
    Numbers points a number here when the admin picks
    target_mode='ai_specialist' for a queue.

    Falls back to the configured triage handler if the queue is missing,
    inactive, or has no ai_agent_route, so a queue config change can't
    strand inbound calls.
    """
    request.environ['_target_ai_queue_slug_wanted'] = queue_slug
    return initial_call()


@swml_bp.route('/voicemail-detected', methods=['POST'])
def voicemail_detected():
    """SWML branch target when AMD classifies an outbound dial as a machine.

    Stamps the call so wrap-up/reporting can distinguish voicemail from a
    real conversation, then leaves a short message after the greeting (the
    detect_machine verb in initial-call waits for message end) and hangs up.
    """
    # The call is named by a sequential id on a public route, so the stamp
    # is only made for a request carrying that call's own token. The message
    # plays either way.
    from app.utils.url_utils import verify_call_context_token
    call_db_id = request.args.get('call_db_id')
    call = None
    if call_db_id and verify_call_context_token(call_db_id, request.args.get('ctk')):
        call = Call.query.get(call_db_id)
    if call:
        try:
            ctx = call.ai_context_dict
            ctx['amd_result'] = 'machine'
            call.ai_context_dict = ctx
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            logger.warning(f"voicemail-detected: failed to stamp call {call_db_id}: {e}")
        WebhookEvent.log_event(
            event_type='amd_result',
            payload={'detect_result': 'machine', 'call_db_id': call.id},
            call_id=call.id,
        )
    else:
        logger.warning(f"voicemail-detected: unknown or unsigned call_db_id={call_db_id!r}")

    message = SystemConfig.get(
        'outbound.voicemail_message',
        "Hi, sorry we missed you. We'll try to reach you again soon. Goodbye.",
    )
    return jsonify({
        "version": "1.0.0",
        "sections": {
            "main": [
                {"play": {"url": f"say:{message}"}},
                "hangup",
            ]
        },
    })


@swml_bp.route('/out-of-service', methods=['POST', 'GET'])
def out_of_service():
    """SWML target for unassigned phone numbers.

    SignalWire's ``relay_script`` call handler rejects empty
    ``call_relay_script_url`` with HTTP 422 ("Call relay script url must be
    set"), so "unassign" can't just clear the URL: every assigned number
    must point somewhere. Unassigned numbers point here, which plays a
    polite "not in service" message and hangs up.

    Our list endpoint's ``_parse_phone_routing_from_url`` does not match this
    path, so numbers pointing here correctly read as ``is_assigned: False``
    in the admin UI. The number stays on the SignalWire account (we don't
    release it) but the caller hears a clean rejection instead of an error.
    """
    return jsonify({
        "version": "1.0.0",
        "sections": {
            "main": [
                "answer",
                {"play": {"url": "say:This number is not currently in service. Please check the number and try again."}},
                "hangup",
            ]
        }
    })

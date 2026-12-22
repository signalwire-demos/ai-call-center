"""What a call leaves behind when it changes hands between agents.

Live translation and the Assist sidecar both run on the caller's leg, set up
for the agent on the call: translation into that agent's language, the
sidecar with their prompt, its insights routed to their screen. Neither
stops by itself when the agent leaves. After a return to the queue, a
transfer or a dropped line, the translation session would keep running (and
billing), and the next agent's Assist panel would find the previous agent's
sidecar attached and reuse it, with the previous agent's prompt and their
choice to turn it off.

So when an agent's conference ends with the caller still on the line
(``queue_dispatch.after_conference_swml``, the one door every handoff goes
through), whatever ran for that agent stops. Translation is decided again
for whoever gets the call next (``call_language.flag_translation_if_mismatched``
at every claim) and starts when the caller joins them; their Assist panel
starts their own sidecar.
"""
import logging

logger = logging.getLogger(__name__)


def _redis():
    from app.services.redis_service import get_redis_client
    return get_redis_client()


def end_agent_session(call):
    """The agent's conference is over and the caller is still here: stop
    the translation session and the sidecar that ran for that agent, and
    forget that agent's Assist choices on this call. Best-effort: the caller
    is being moved on regardless. Returns what was stopped."""
    stopped = []
    sid = call.signalwire_call_sid
    if not sid:
        return stopped
    from app.services.signalwire_api import get_signalwire_api

    redis_client = _redis()
    try:
        translating = bool(redis_client and redis_client.get(f"translate:{call.id}"))
    except Exception:
        translating = False
    if translating:
        # Forgotten only once it's stopped: a session still running keeps its
        # marker, so /translate/status says so and the next handoff, or a
        # Stop, tries again. Cleared regardless, it billed on unseen.
        try:
            get_signalwire_api().stop_live_translate(sid)
            stopped.append('translation')
            # The translation was the leg's transcriber: the caller is still
            # here, and whoever has them next still needs a transcript.
            from app.api.call_control import _resume_transcription, _stop_agent_leg_translation
            _resume_transcription(get_signalwire_api(), call)
            # That agent's own half: their line is gone or going.
            _stop_agent_leg_translation(get_signalwire_api(), redis_client, call)
        except Exception as e:
            logger.warning(f"handoff {call.id}: could not stop live translation: {e}")
        if 'translation' in stopped:
            try:
                redis_client.delete(f"translate:{call.id}")
                from app.services.callcenter_socketio import emit_call_event
                emit_call_event(call.id, 'translate', {'action': 'stopped', 'reason': 'handoff'}, sid)
            except Exception as e:
                logger.warning(f"handoff {call.id}: translation state not cleared: {e}")

    # Assist: under the coach's own lock, so an attach or a mode switch still
    # running can't slip past (or be stopped half way). Busy: done once it
    # isn't, in the background, so the caller's next step isn't held up.
    from app.services import coach
    with coach.mode_change_lock(sid) as held:
        if held:
            if _end_assist(call):
                stopped.append('assist')
        else:
            _end_assist_later(call)
    # The next agent's Assist follows the workspace default, not this one's Off.
    coach.clear_opted_out(sid)

    if stopped:
        logger.info(f"handoff {call.id}: stopped {', '.join(stopped)} for the previous agent")
    return stopped


def _end_assist(call):
    """Under the coach lock: Assist on this call is for whoever has it now
    (``assigned_agent_id``; by now the after-conference decision has moved it
    on). A sidecar attached for anyone else is stopped, and every other agent
    who had the call gets their auto-start back, whether or not they had
    turned Assist off, so it applies again if the call returns to them.
    Returns whether a sidecar was stopped. (The next agent's own Assist
    replaces a sidecar this misses: coach.attach_sidecar_to_call.)"""
    from app.models import CallLeg
    from app.services import coach
    sid = call.signalwire_call_sid
    holder = call.assigned_agent_id
    state = coach.get_attached_state(sid)
    detached = False
    if state and str(state.get('agent_id')) != str(holder):
        try:
            from app.services import call_transport
            call_transport.detach_sidecar(call)
            detached = True
        except Exception as e:
            logger.warning(f"handoff {call.id}: could not detach the Assist sidecar: {e}")
    others = {leg.user_id for leg in CallLeg.query.filter(
        CallLeg.call_id == call.id, CallLeg.leg_type == 'human_agent', CallLeg.user_id.isnot(None))}
    if state and state.get('agent_id') is not None:
        others.add(state.get('agent_id'))
    for agent_id in others:
        if str(agent_id) != str(holder):
            coach.release_auto_start(sid, agent_id)
    return detached


def _end_assist_later(call, attempts=30):
    from flask import current_app
    from app import socketio
    try:
        app = current_app._get_current_object()
        socketio.start_background_task(_end_assist_when_free, app, call.id, attempts)
    except Exception as e:
        logger.warning(f"handoff {call.id}: Assist cleanup not scheduled: {e}")


def _end_assist_when_free(app, call_id, attempts):
    from app import db, socketio
    from app.models import Call
    from app.services import coach
    from app.tenancy import workspace_context

    def fresh():
        # Who has the call now, from the database: a copy cached by an
        # earlier retry would miss the next agent taking it meanwhile (and
        # their own Assist would be stopped as the previous agent's).
        db.session.rollback()
        return (Call.query.execution_options(workspace_bypass=True)
                .populate_existing().filter_by(id=call_id).first())

    with app.app_context():
        for _ in range(attempts):
            socketio.sleep(2)
            call = fresh()
            if call is None:
                return
            with workspace_context(call.workspace_id), coach.mode_change_lock(call.signalwire_call_sid) as held:
                if held:
                    call = fresh()
                    if call is not None:
                        _end_assist(call)
                    return
        logger.warning(f"handoff {call_id}: Assist was busy throughout; the previous sidecar may still be attached")

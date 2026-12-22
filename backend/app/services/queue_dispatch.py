"""Shared agent-dispatch helper used by both /direct-inbound (immediate
dispatch when an agent is available at call arrival) and the push-dispatch
hook in queue_service (agent becomes available while a caller is waiting).

Both paths emit the same Socket.IO `call_assignment` event to the agent's
room. The agent's frontend renders the incoming-call banner; on Accept, the
frontend hits `/api/conferences/prepare-join` to stash assignment data with a
token, then dials the AGENT_CONFERENCE_RESOURCE Fabric address with that
token. SignalWire calls our /api/conferences/agent-conference webhook, which
returns SWML that joins the agent's leg into the named conference.

Also hosts the SWML hold cycle, the caller-audible half of waiting in a
queue. A caller with no agent available does not sit in the conference:
their leg loops through short SWML documents (position announcement, a
segment of hold music waiting in SignalWire's queue, ``transfer`` back to
/api/queues/<slug>/hold), and each fetch is a decision point: keep holding,
join the conference once the dispatched agent has answered, or, past the
queue's ``max_wait_before_ai_fallback``, commit a Callback row and speak the
callback promise before releasing the line.

The music segment is ``enter_queue`` (wait_time = the segment, wait_url = our
music) for its ``status_url``: SignalWire reports ``leave`` the moment a
waiting caller hangs up, and nothing else on this leg reports a hangup
(caller_presence). Our routing stays ours: nothing ever connects to that
queue, so every caller leaves it by the wait running out, an Answer moving
them (calling.transfer), or hanging up.

Why SWML documents and not REST audio: a waiting leg has to be running some
document, and ``enter_queue``'s ``status_url`` is the only thing that reports
a hangup on it. REST play does work on a live leg (``calling.play`` with a
control_id; call_hold uses it once an agent has the call), but it says
nothing about the caller leaving, so the wait is built out of documents.

This file exists to avoid duplicating the emit code in multiple callers and
to sidestep circular imports between queue_service.py and queues.py.
"""

import json
import logging
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Hold-cycle tunables
# ---------------------------------------------------------------------------

# end_reason stamped on a call we released into the callback queue. Distinct
# from 'abandoned_in_queue' on purpose (the caller did not give up on us, we
# took them off hold) so wallboards and the call-history chip can tell the
# two apart. Also becomes the QueueAttempt.exit_reason, because
# Call.update_status feeds end_reason to close_open_queue_attempt.
END_REASON_CALLBACK_SCHEDULED = 'callback_scheduled'
# end_reason on a call released at the hard ceiling (the queue's cap is off):
# no callback, but claimed the same way, so nothing connects the caller while
# the goodbye plays.
END_REASON_HOLD_CEILING = 'hold_ceiling'

# Length of the bundled hold-music segment (backend/app/assets/hold_music.wav,
# served at /api/queues/hold-music). One hold cycle is about the announcement
# plus this, so it is also the cadence of position announcements and the
# worst-case lag
# between an agent being dispatched and the caller's leg reaching the
# join_conference decision point. Keep it short: a dispatched agent sits
# alone in the conference until the caller's current cycle finishes.
HOLD_MUSIC_SECONDS = 20

# Rough spoken length of the position announcement. Only used to aim the
# last cycle at the hold cap instead of overshooting by a full segment.
HOLD_ANNOUNCE_SECONDS = 5

# Seconds before the background teardown reaps a released call. The release
# SWML plays the ~9s closing announcement and then executes ``hangup``
# itself, so this only needs to comfortably outlast the audio; the REST
# end_call inside the teardown is a backstop for a leg whose hangup verb
# never ran.
RELEASE_TEARDOWN_DELAY_SECONDS = 15

# Absolute ceiling on one caller's hold, however the queue is configured.
# Only reachable when an admin has disabled the per-queue cap (set it to 0):
# it exists so a disabled cap can still never mean "this caller cycles until
# the heartbeat keeps the watchdog away forever". Matches
# call_watchdog.STALE_MAX_AGE['waiting'].
HOLD_LOOP_CEILING_SECONDS = 2100

# Seconds between a returned-to-queue caller leaving their conference (the
# customer-leave webhook) and _return_verify checking that their leg actually
# survived the conference teardown. A surviving leg fetches /after-conference
# and heartbeats within a second or two; 15s comfortably covers webhook and
# fetch skew without leaving a dead leg's row open for long.
RETURN_VERIFY_DELAY_SECONDS = 15

# A hold segment that ends in under half its wait_time didn't hold the caller
# (enter_queue failed: the queue refused them, or wait_url couldn't play).
# The caller's segments are plain music from then on (_native_hold_usable),
# for this long, longer than any hold can last.
NATIVE_HOLD_OFF_SECONDS = 60 * 60


# ---------------------------------------------------------------------------
# Hold-cycle SWML builders
# ---------------------------------------------------------------------------

# The two release announcements. Wording is load-bearing: the synthetic
# scenarios assert the caller actually heard "call you back" phrasing, and
# the promise variant must only ever play once a Callback row is committed.
# No "you can hang up now": ``hangup`` executes the moment the audio ends,
# so inviting the caller to hang up first just races them against us and
# makes the release read as an abandon.
RELEASE_MESSAGE_PROMISE = (
    "Thanks for your patience. Rather than keep you holding, we've "
    "added you to our callback list, and one of our specialists "
    "will call you back on this number. Thank you for calling. "
    "Goodbye."
)
RELEASE_MESSAGE_NO_PROMISE = (
    "We're sorry: our specialists are all still busy, and we "
    "haven't been able to connect you. Please try your call again "
    "a little later. Goodbye."
)

PRE_JOIN_ANNOUNCEMENT = "An agent is joining you now. Please hold."

# First audio of a renewed hold after an agent returned the caller to the
# queue. Spoken by the after-conference SWML document, which the caller's
# leg runs next anyway.
RETURN_TO_QUEUE_ANNOUNCEMENT = (
    "Let me connect you with someone better suited. "
    "Please hold for just a moment."
)

# A transferred caller holds until the colleague answers (call_transfer).
TRANSFER_HOLD_ANNOUNCEMENT = "I'm transferring you now. Please hold for just a moment."

# The agent's line dropped mid-call (a crash, a reload, the network): the
# caller goes back to the front of the queue instead of being hung up on.
AGENT_DROPPED_ANNOUNCEMENT = (
    "Sorry, we got disconnected. I'm getting you back to an agent right away. "
    "Please hold."
)


def _swml_doc(main: list) -> Dict[str, Any]:
    return {"version": "1.0.0", "sections": {"main": main}}


def hold_cycle_url(base_url: str, queue_slug: str, call_sid: str,
                   cycle: int) -> str:
    """Signed URL for one iteration of the hold cycle. The token binds the
    path only, so the per-cycle query params don't invalidate it."""
    from app.utils.url_utils import signed_webhook_url
    return signed_webhook_url(
        f"{base_url}/api/queues/{queue_slug}/hold"
        f"?call_sid={call_sid}&n={cycle}"
    )


def _hold_music_url(base_url: str) -> str:
    # Public media fetch: SignalWire's player does not carry webhook auth,
    # and the asset is not sensitive.
    return f"{base_url}/api/queues/hold-music"


def native_hold_queue_name(queue_slug: str) -> str:
    """The SignalWire queue a caller of ``queue_slug`` waits in during hold
    segments. Nothing takes a caller out of it (agents join the conference);
    it plays the music and reports the caller's hangup. Slugs are
    ``[a-z0-9-]`` (api/admin.py), so the underscore keeps every hold queue
    out of that namespace: ``hold-support`` is a slug an admin can create,
    ``hold_support`` is not."""
    return f"hold_{queue_slug}"


def hold_status_url(base_url: str, call_sid: str,
                    segment_seen_at: Optional[float] = None) -> str:
    """Signed ``status_url`` for one hold segment's ``enter_queue``
    (api/queues.py /hold-status). ``t`` is the time caller_presence recorded
    for the fetch that served the segment, so a ``leave`` can tell whether
    the leg has fetched anything since."""
    from app.utils.url_utils import signed_webhook_url
    url = f"{base_url}/api/queues/hold-status?call_sid={call_sid}"
    if segment_seen_at is not None:
        url += f"&t={segment_seen_at:.6f}"
    return signed_webhook_url(url)


def _segment_key(call_sid: str) -> str:
    return f"hold_segment:{call_sid}"


def _native_off_key(call_sid: str) -> str:
    return f"hold_native_off:{call_sid}"


def _note_native_segment(call_sid: str, next_cycle: int, seconds: int) -> None:
    """Remember a native segment just went out, so the fetch it ends with
    (cycle ``next_cycle``) can tell whether it actually held the caller."""
    import time
    from app.services.redis_service import get_redis_client
    redis = get_redis_client()
    if redis is None:
        return
    try:
        redis.set(_segment_key(call_sid),
                  json.dumps({'n': next_cycle, 'at': time.time(), 'wait': seconds}),
                  ex=int(seconds) + 120)
    except Exception as e:
        logger.warning(f"Hold cycle {call_sid}: could not note the segment: {e}")


def _native_hold_usable(call_sid: str, cycle: int) -> bool:
    """Whether this caller's hold segments can wait in SignalWire's queue.

    enter_queue that can't hold the caller (the queue refuses them, wait_url
    can't be played) returns at once and the document goes straight on to
    its ``transfer``: without this check, a fetch loop as fast as SignalWire
    can make requests. The fetch ending a native segment carries the cycle
    number it was built for, so a segment that ended in under half its wait
    is caught here and the caller's segments go back to plain music."""
    import time
    from app.services.redis_service import get_redis_client
    redis = get_redis_client()
    if redis is None:
        return True
    try:
        if redis.get(_native_off_key(call_sid)):
            return False
        raw = redis.get(_segment_key(call_sid))
        segment = json.loads(raw) if raw else None
        if not isinstance(segment, dict) or segment.get('n') != cycle:
            return True
        wait = float(segment.get('wait') or 0)
        elapsed = time.time() - float(segment.get('at') or 0)
        if wait >= 6 and elapsed < wait / 2:
            logger.error(
                f"Hold cycle {call_sid}: the queue segment ended after {elapsed:.1f}s of "
                f"{wait:.0f}s; enter_queue isn't holding this caller. Plain music from here."
            )
            redis.set(_native_off_key(call_sid), '1', ex=NATIVE_HOLD_OFF_SECONDS)
            return False
    except Exception as e:
        logger.warning(f"Hold cycle {call_sid}: native segment check failed: {e}")
    return True


def _hold_segment(base_url: str, queue_slug: str, call_sid: str, cycle: int,
                  seconds: int, *, native: bool,
                  segment_seen_at: Optional[float] = None,
                  silent: bool = False) -> list:
    """One hold segment and the fetch that ends it: ``seconds`` of music
    waiting in SignalWire's queue (``native``), or played (the fallback), then
    ``transfer`` to the next decision.

    ``silent`` is the short tail that lands a hold on its cap. Played music
    can't be cut short, so the fallback pads with silence instead of starting
    a whole segment; the queue's wait_time stops the music on time, so a
    native tail keeps playing it (left out, wait_url means SignalWire's own
    music, not silence)."""
    next_dest = {"transfer": {
        "dest": hold_cycle_url(base_url, queue_slug, call_sid, cycle + 1)
    }}
    seconds = max(2, int(seconds))
    if not native:
        url = f"silence:{seconds}" if silent else _hold_music_url(base_url)
        return [{"play": {"urls": [url]}}, next_dest]
    _note_native_segment(call_sid, cycle + 1, seconds)
    return [{"enter_queue": {
        "queue_name": native_hold_queue_name(queue_slug),
        "wait_time": seconds,
        "wait_url": _hold_music_url(base_url),
        "status_url": hold_status_url(base_url, call_sid, segment_seen_at),
    }}, next_dest]


def after_conference_url(base_url: str, call_sid: str) -> str:
    """Signed URL a caller's leg fetches when its interaction conference ends
    under it (the agent's member joins with ``end_on_exit``, so the agent
    leaving by return-to-queue, end of call or browser death ends the
    conference and the caller's script resumes). No queue slug in the path:
    the decision reads the call's live ``queue_id``, which return-to-queue
    may have retargeted while the caller sat in the conference."""
    from app.utils.url_utils import signed_webhook_url
    return signed_webhook_url(
        f"{base_url}/api/queues/after-conference?call_sid={call_sid}"
    )


def join_conference_url(base_url: str, call_sid: str) -> str:
    """Signed URL of the caller's join document (api/queues.py
    /join-conference). An agent's Answer moves the caller here with
    calling.transfer; the fetch itself is the proof the move happened."""
    from app.utils.url_utils import signed_webhook_url
    return signed_webhook_url(
        f"{base_url}/api/queues/join-conference?call_sid={call_sid}"
    )


def conference_status_url(base_url: str, conference_name: str) -> str:
    """Signed status_callback for an interaction conference (join, leave,
    end events: api/conferences.py conference_status_callback)."""
    from app.utils.url_utils import signed_webhook_url
    return signed_webhook_url(f"{base_url}/api/conferences/{conference_name}/status")


def _release_swml(promised: bool) -> Dict[str, Any]:
    """The final document of a released hold: closing announcement, then the
    leg hangs itself up. The message plays from SWML, not REST, so hangup
    runs only after the audio has finished and the caller hears the entire
    promise instead of a syllable and a click."""
    message = RELEASE_MESSAGE_PROMISE if promised else RELEASE_MESSAGE_NO_PROMISE
    return _swml_doc([
        {"play": {"url": f"say:{message}"}},
        "hangup",
    ])


def _join_conference_swml(call, base_url: str) -> Dict[str, Any]:
    """Document for a caller whose agent was dispatched while they cycled:
    announce, then join the interaction conference the agent is (about to
    be) in. Mirrors the entry SWML's dispatched branch: same conference
    name, same post-conference decision fetch.

    The verb after ``join_conference`` runs when the conference ends with
    this leg still alive, which happens whenever the agent leaves first,
    because the agent's member joins with ``end_on_exit``. That boundary is
    a decision point like a hold-cycle fetch: ``transfer`` to
    /after-conference, whose answer re-queues a returned caller (the only
    audible path for the return-to-queue announcement) or hangs up a
    finished one."""
    conference_name = (
        call.conference_name or f"interaction-{call.signalwire_call_sid}"
    )
    # The delayed path deserves the translation notice more than the
    # immediate one, not less: waiting is what happens because nobody who
    # speaks the caller's language was free, so a caller who held is the most
    # likely of all to be connected across a language gap.
    if call.needs_translation:
        from app.services.call_language import translation_notice
        announcement = translation_notice(call.caller_language)
        # Started now, while the notice plays: making way for it on the
        # caller's leg takes about as long (conferences.
        # start_translation_in_background), and it is then running by the
        # time they are in with their agent.
        try:
            from app.api.conferences import start_translation_in_background
            start_translation_in_background(call, call.signalwire_call_sid)
        except Exception as e:
            logger.warning(f"join {call.signalwire_call_sid}: translation not started early: {e}")
    else:
        announcement = PRE_JOIN_ANNOUNCEMENT

    # status_callback: the caller's own participant-leave is how we learn
    # they hung up while in the conference (app/services/caller_presence).
    # It also gives a conference the caller creates its events.
    return _swml_doc([
        {"play": {"url": f"say:{announcement}"}},
        {"join_conference": {
            "name": conference_name,
            "end_on_exit": False,
            "status_callback": conference_status_url(base_url, conference_name),
            "status_callback_event": "start end join leave",
        }},
        {"transfer": {
            "dest": after_conference_url(base_url, call.signalwire_call_sid)
        }},
    ])


def _claim_release(call, reason) -> bool:
    """Compare-and-set on end_reason: True when this caller wins the right
    to release ``call``. Whoever moves it off NULL owns the teardown, and the
    extra predicates lose to an agent who was dispatched between the hold
    check and now (push-dispatch fires from another greenlet the moment an
    agent goes available) or to a hangup/watchdog reap that already ended the
    call. Same shape as the assigned_agent_id claim in enqueue_and_build_swml.
    From here on the call is unclaimable (live_call_claim_guard) and off the
    queue list, though it stays 'waiting' until the teardown; the workspace's
    queue views are told now."""
    from sqlalchemy import text

    from app import db, socketio
    from app.services.ws_rooms import workspace_room
    try:
        claim = db.session.execute(
            text(
                "UPDATE calls SET end_reason = :reason "
                "WHERE id = :id AND end_reason IS NULL "
                "AND ended_at IS NULL AND assigned_agent_id IS NULL "
                "RETURNING id"
            ),
            {'reason': reason, 'id': call.id},
        )
        claimed = claim.fetchone() is not None
        if claimed:
            db.session.commit()
        else:
            db.session.rollback()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"Hold release {call.signalwire_call_sid}: claim failed: {e}")
        return False
    if claimed:
        try:
            db.session.refresh(call)
            socketio.emit('queue_update', {
                'call': call.to_dict(include_contact=True),
                'queue_id': call.queue_id,
                'action': 'removed',
            }, room=workspace_room(call.workspace_id))
        except Exception as e:
            logger.warning(f"Hold release {call.signalwire_call_sid}: queue_update emit failed: {e}")
    return claimed


def join_document_swml(call_sid: str, base_url: str) -> Dict[str, Any]:
    """The document an agent's Answer moves the caller to (calling.transfer
    to join_conference_url). Joins only a call that is someone's to answer;
    a caller moved here otherwise goes back to holding."""
    from app.models import Call
    from app.services import caller_presence
    from app.tenancy import workspace_context

    call = Call.find_by_sid(call_sid) if call_sid else None
    if call is None:
        return _swml_doc(["hangup"])
    with workspace_context(call.workspace_id):
        if (call.ended_at is not None or call.status in Call.TERMINAL_STATUSES
                or call.end_reason):   # being released at the hold cap
            return _swml_doc(["hangup"])
        if call.assigned_agent_id and call.status in ('assigned', 'active'):
            caller_presence.touch(call_sid, 'conference')
            return _join_conference_swml(call, base_url)
        caller_presence.touch(call_sid, 'hold')
        return _swml_doc([{"transfer": {
            "dest": hold_cycle_url(base_url, (call.queue_id or '').strip(), call_sid, 1)
        }}])


def bring_caller_to_agent(call, base_url: str) -> bool:
    """The assigned agent answered: move the caller from the hold cycle into
    the conference now, rather than at their next cycle fetch (up to one
    hold cycle, ~25 s).
    If the move doesn't land, that next fetch serves the join document
    anyway (the offer is marked answered). Returns whether it was sent."""
    from app.services import caller_presence
    from app.services.signalwire_api import get_signalwire_api
    last = caller_presence.seen(call.signalwire_call_sid)
    if last and last.get('where') == 'conference':
        return True
    try:
        get_signalwire_api().transfer_call(
            call.signalwire_call_sid, join_conference_url(base_url, call.signalwire_call_sid),
        )
        return True
    except Exception as e:
        logger.warning(f"bring_caller_to_agent {call.signalwire_call_sid}: transfer failed "
                       f"(their next hold fetch joins them): {e}")
        return False


def _offer_wait_swml(base_url: str, queue_slug: str, call_sid: str,
                     cycle: int, *, native: bool = True,
                     segment_seen_at: Optional[float] = None) -> Dict[str, Any]:
    """An agent is being offered this call: music until they answer (the
    Answer moves the caller in), then the next hold decision. No position
    announcement: the caller is no longer in line, they're being connected."""
    return _swml_doc(_hold_segment(
        base_url, queue_slug, call_sid, cycle, HOLD_MUSIC_SECONDS,
        native=native, segment_seen_at=segment_seen_at,
    ))


def _offered_swml(call, base_url: str, queue_slug: str, call_sid: str, cycle: int,
                  *, native: bool = True, segment_seen_at: Optional[float] = None):
    """The caller of an assigned call: in once the agent has answered,
    otherwise holding while the offer rings."""
    from app.services import caller_presence
    from app.services.call_offers import offer_answered
    if offer_answered(call):
        caller_presence.touch(call_sid, 'conference')
        return _join_conference_swml(call, base_url)
    return _offer_wait_swml(base_url, queue_slug, call_sid, cycle,
                            native=native, segment_seen_at=segment_seen_at)


def _cycle_swml(base_url: str, queue_slug: str, call_sid: str, cycle: int,
                position: Optional[int], waited: Optional[int],
                cap: Optional[int], *, native: bool = True,
                segment_seen_at: Optional[float] = None) -> Dict[str, Any]:
    """One hold iteration: (announcement +) music, then transfer back to the
    hold endpoint for the next decision. Cycle 1 skips the announcement:
    the entry SWML's greeting said the position seconds ago."""
    main = []
    announce = cycle > 1 and position is not None
    if announce:
        main.append({"play": {"url": (
            f"say:You are number {position} in the queue. "
            f"Please continue holding."
        )}})

    # Land the release near the cap instead of a full segment past it: when
    # less than one normal cycle remains, the segment is the remainder.
    remaining = None
    if cap is not None and waited is not None:
        remaining = max(0, cap - waited)
    announce_len = HOLD_ANNOUNCE_SECONDS if announce else 0
    if remaining is not None and remaining < announce_len + HOLD_MUSIC_SECONDS:
        main += _hold_segment(
            base_url, queue_slug, call_sid, cycle, remaining - announce_len,
            native=native, segment_seen_at=segment_seen_at, silent=True,
        )
    else:
        main += _hold_segment(
            base_url, queue_slug, call_sid, cycle, HOLD_MUSIC_SECONDS,
            native=native, segment_seen_at=segment_seen_at,
        )
    return _swml_doc(main)


def _queue_hold_cap_seconds(queue_slug: str, workspace_id) -> Optional[int]:
    """The queue's ``max_wait_before_ai_fallback``, or None when unbounded.

    Read fresh on every announcement rather than captured once, so an admin
    editing the queue in Settings takes effect on callers who are already
    holding.

    Returns None when the cap is disabled (admin set it to 0 or NULL) or the
    queue row has gone away; in both cases only HOLD_LOOP_CEILING_SECONDS
    bounds the loop.

    Filters ``workspace_id`` explicitly instead of leaning on the ORM
    auto-scope: this runs in a background greenlet with no request context,
    so ``current_workspace_id()`` is None and nothing would be filtered,
    and queue slugs repeat across workspaces, so an unfiltered
    ``filter_by(slug=...)`` would read some other tenant's setting.
    """
    from app.models import Queue

    try:
        queue = Queue.query.filter_by(
            slug=queue_slug, workspace_id=workspace_id,
        ).first()
    except Exception as e:
        logger.warning(
            f"Hold cap lookup failed for queue '{queue_slug}' "
            f"(workspace {workspace_id}): {e}"
        )
        return None

    if queue is None:
        return None
    cap = queue.max_wait_before_ai_fallback
    if cap is None or int(cap) <= 0:
        return None
    return int(cap)


def _waited_seconds(entry: Optional[Dict[str, Any]]) -> Optional[int]:
    """How long this caller has been waiting, per their queue entry.

    Keys off the entry's ``enqueued_at``, which is set back by the time the
    caller already spent in earlier queue stays (see
    ``queue_service.enqueue_call``), so this is the queue-wait clock the
    hold cap and the queue list use, and bouncing a caller between agents
    can't reset it.

    None when the entry has no parseable timestamp; callers treat that as
    "wait unknown" and leave the caller holding rather than guess.
    """
    from datetime import datetime

    if not entry:
        return None
    raw = entry.get('enqueued_at')
    if not raw:
        return None
    try:
        enqueued_at = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return max(0, int((datetime.utcnow() - enqueued_at).total_seconds()))


def _pending_callback_for(call):
    """The call's live pending Callback row, if any. 'Live' means not
    completed and not expired, the same definition the callback board uses.
    None on lookup failure (callers treat that as 'no promise to speak of')."""
    from datetime import datetime

    from app import db
    from app.models import Callback

    try:
        return (
            db.session.query(Callback)
            .filter(
                Callback.call_id == call.id,
                Callback.completed_at.is_(None),
                Callback.expires_at > datetime.utcnow(),
            )
            .order_by(Callback.requested_at.desc())
            .first()
        )
    except Exception as e:
        logger.warning(f"Pending-callback lookup failed for call {call.id}: {e}")
        return None


def _claim_hold_release(
    call, queue_slug: str, workspace_id, waited_seconds: int, cap_seconds: int,
) -> Tuple[bool, Optional[Any]]:
    """Hold timeout: claim the call and make the callback promise durable.

    Runs when a waiting caller passes their queue's
    ``max_wait_before_ai_fallback``. Enrolling them in the callback queue
    (``models/callback.py`` + ``api/callbacks.py``, already agent-facing)
    turns an unbounded hold into a promise somebody can actually keep: the
    row lands on the callback board, an agent claims and dials it, and the
    outcome vocabulary already covers "caller said no thanks" (`declined`).

    Not an AI hand-back, despite the column name: there is no working
    primitive to re-point a live leg at an AI route from REST. The hold
    cycle is what makes this announcement possible: the caller's leg
    fetches its next document from us, so the promise rides back as SWML
    and the leg hangs up only once it has played.

    Ordering, so the caller is never lied to:
      1. Atomically claim the call, losing to an agent who just took it.
      2. Create and commit the callback row, so the promise is durable.
      3. Dequeue, so no dispatch lands on a leg we are about to release.
    Only then does the hold endpoint serve the release SWML that actually
    speaks the promise (and hangs up after it finished playing).

    Returns ``(claimed, callback)``: ``claimed`` False means someone else
    (dispatch, hangup, another cycle) owns the call; serve their outcome
    instead. ``callback`` None with ``claimed`` True means release without a
    promise (no dialable number, workspace cap, or the row create failed).

    Caller must hold ``workspace_context(workspace_id)``: the auto-scope,
    the flush-time stamper and the per-workspace callback cap all key off it.
    """
    from app import db
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client

    call_sid = call.signalwire_call_sid

    # (1) Claim the release (_claim_release).
    claimed = _claim_release(call, END_REASON_CALLBACK_SCHEDULED)

    if not claimed:
        logger.info(
            f"Hold timeout {call_sid}: lost the claim: the call was "
            f"assigned or already ended. Leaving it alone."
        )
        return False, None
    db.session.refresh(call)

    # (2) Only promise a callback we can actually place. No number to dial
    # (SIP/web origin, withheld caller ID) or the workspace is at its
    # callback cap: release honestly with no promise attached.
    to_number = (call.customer_number or '').strip()
    dialable = bool(to_number) and (
        to_number.startswith('+') or to_number.isdigit()
    )

    callback = None
    blocked_reason = None
    if not dialable:
        blocked_reason = f'no dialable caller number ({call.customer_number!r})'
    else:
        from app.hosted import hooks
        capped = hooks.cap_denial('callbacks')
        if capped:
            blocked_reason = f'workspace callback cap reached ({capped[0].get("cap")})'

    if blocked_reason is None:
        # Idempotence: a redelivered release document or a re-enqueued
        # caller must not mint two live promises for one call. Reuse any
        # pending row instead.
        callback = _pending_callback_for(call)

        if callback is None:
            try:
                # create_from_call snapshots the AI-collected reason,
                # caller name and context, so the agent who dials back
                # picks up the thread instead of re-triaging. The
                # system-side fact goes in notes, not reason: reason is
                # the caller's own words and overwriting it would throw
                # away the triage.
                from app.models import Callback
                callback = Callback.create_from_call(call, queue_id=queue_slug)
                callback.phone_number = to_number
                callback.notes = (
                    f'Auto-enrolled by the queue hold timeout: waited '
                    f'{waited_seconds}s in "{queue_slug}", past the queue\'s '
                    f'{cap_seconds}s maximum, with no agent available.'
                )
                db.session.add(callback)
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                callback = None
                blocked_reason = f'callback row create failed: {e}'
                logger.error(f"Hold timeout {call_sid}: {blocked_reason}")
            else:
                try:
                    # Canonical emitter, reused rather than duplicated so
                    # the payload shape can't drift from the REST paths.
                    from app.api.callbacks import _emit_callback_event
                    _emit_callback_event('created', callback)
                except Exception as e:
                    logger.warning(
                        f"Hold timeout {call_sid}: callback_event emit failed: {e}"
                    )

    # (3) Out of the queue before the goodbye plays: a caller we are about
    # to release must not be dispatched to an agent.
    try:
        QueueService(
            get_redis_client(), workspace_id=workspace_id,
        ).remove_call_from_all_queues(call_sid)
    except Exception as e:
        logger.warning(f"Hold timeout {call_sid}: dequeue failed: {e}")

    if callback is not None:
        logger.warning(
            f"[hold_timeout] {call_sid} waited {waited_seconds}s in "
            f"'{queue_slug}' (cap {cap_seconds}s) → callback {callback.id} "
            f"for {to_number}, line released"
        )
    else:
        logger.warning(
            f"[hold_timeout] {call_sid} waited {waited_seconds}s in "
            f"'{queue_slug}' (cap {cap_seconds}s) → released with NO "
            f"callback: {blocked_reason}"
        )
    return True, callback


def _schedule_release_teardown(call_sid: str, workspace_id) -> None:
    """Arrange the DB/Redis teardown for a call whose release SWML was just
    served. Runs delayed in a greenlet because the leg is still playing the
    closing announcement, and SWML-parked legs deliver no call-state
    webhook (see call_watchdog's module docstring), so if we don't close
    the row ourselves nobody will until the watchdog."""
    from flask import current_app

    from app import socketio
    from app.services import caller_presence

    # The release document hangs the caller up itself; that line ending is
    # ours, not the caller's (caller_presence.line_ended).
    caller_presence.note_released(call_sid)
    app = current_app._get_current_object()
    socketio.start_background_task(_release_teardown, app, call_sid, workspace_id)


def _release_teardown(app, call_sid: str, workspace_id) -> None:
    """Runs in a greenlet ~RELEASE_TEARDOWN_DELAY_SECONDS after the release
    document went out. By then the announcement has played and the
    document's own ``hangup`` has dropped the leg; reap_call's end_call is
    only a backstop for a leg whose hangup verb never ran, so an error from
    it is the expected outcome, not a failure. reap_call keeps a
    pre-stamped 'callback_scheduled' end_reason and emits the same events
    the webhook 'ended' branch would."""
    from app import socketio
    from app.models import Call
    from app.services.call_watchdog import reap_call
    from app.tenancy import workspace_context

    with app.app_context():
        socketio.sleep(RELEASE_TEARDOWN_DELAY_SECONDS)
        with workspace_context(workspace_id):
            call = Call.find_by_sid(call_sid)
            if call is None:
                return
            if call.ended_at is not None or call.status in Call.TERMINAL_STATUSES:
                return
            try:
                reap_call(call)
            except Exception as e:
                logger.error(f"Release teardown {call_sid}: cleanup failed: {e}")


def _queue_entry_for(redis, workspace_id, queue_slug: str, call_sid: str):
    """(position, entry) for this caller in the queue zset, or (None, None)
    when they are not queued. Raises on a Redis read failure: the caller
    must treat that as 'unknown', not 'gone', so a Redis blip never
    releases a live caller."""
    from app.services.ws_rooms import ws_key

    members = redis.zrange(ws_key(workspace_id, f"queue:{queue_slug}"), 0, -1)
    for idx, raw in enumerate(members):
        try:
            raw_str = raw.decode() if isinstance(raw, bytes) else raw
            parsed = json.loads(raw_str)
            if parsed.get('call_id') == call_sid:
                return idx + 1, parsed
        except Exception:
            continue
    return None, None


def _unqueued_seen_before(redis, call_sid: str, within: int) -> bool:
    """Whether the caller's previous hold fetch, within ``within`` seconds,
    also found them out of the queue; records this one. True when Redis can't
    say, which lets the release go ahead. A fetch that finds them queued or offered
    forgets it (``_forget_unqueued``), so it takes two misses in a row."""
    key = f"hold_unqueued:{call_sid}"
    try:
        seen = redis.get(key)
        redis.set(key, '1', ex=within)
    except Exception:
        return True
    return bool(seen)


def _forget_unqueued(redis, call_sid: str) -> None:
    if redis is None:
        return
    try:
        redis.delete(f"hold_unqueued:{call_sid}")
    except Exception:
        pass


def hold_cycle_swml(
    call_sid: str, queue_slug: str, cycle: int, base_url: str,
) -> Dict[str, Any]:
    """Decide and build the next SWML document for a caller parked on hold.

    This is the whole hold state machine. The caller's leg fetches it via
    the ``transfer`` at the end of the entry SWML (cycle 1) and of every
    cycle document after that, so each fetch is a decision point observed at
    most one music segment after the state changed:

      - release already claimed:   speak it again (redelivery), hangup
      - call ended:                hangup
      - agent dispatched:          music until they answer, then pre-join
                                   announcement, join_conference
      - past the queue's hold cap: claim, mint the Callback, promise, hangup
      - past the hard ceiling:     honest no-promise release
      - otherwise:                 position announcement, music, transfer

    Checked in that order so we never announce "please continue holding" on
    the same pass that takes the caller off hold. Any unexpected error in
    the HTTP wrapper (api/queues.py) degrades to a polite hangup rather
    than dead air.
    """
    from app import db
    from app.models import Call
    from app.services.redis_service import get_redis_client
    from app.tenancy import workspace_context

    call = Call.find_by_sid(call_sid) if call_sid else None
    if call is None:
        logger.warning(f"Hold cycle: unknown call {call_sid!r}: hanging up")
        return _swml_doc(["hangup"])

    workspace_id = call.workspace_id
    with workspace_context(workspace_id):
        from app.services import caller_presence

        # Redelivery of an already-claimed release (previous response lost
        # mid-flight, or a crash between claim and respond): the durable
        # state decides the wording, and the teardown is (re)scheduled;
        # it no-ops on an already-ended call.
        if call.end_reason == END_REASON_CALLBACK_SCHEDULED:
            caller_presence.touch(call_sid, 'hold')
            _schedule_release_teardown(call_sid, workspace_id)
            return _release_swml(_pending_callback_for(call) is not None)

        if call.ended_at is not None or call.status in Call.TERMINAL_STATUSES:
            return _swml_doc(["hangup"])

        # Before the touch below: this fetch is how a native segment that
        # didn't hold the caller is caught.
        native = _native_hold_usable(call_sid, cycle)

        # The fetch is the proof the caller is still there (caller_presence),
        # and the segment this document holds them in names it, so that the
        # segment's leave can tell a caller who moved on from one who hung up.
        seen_at = caller_presence.touch(call_sid, 'hold')

        # Offered to an agent: the caller keeps holding until the agent
        # answers (their Answer moves the caller in; caller_presence and
        # call_offers). Both dispatch paths commit assigned_agent_id before
        # dequeuing, so a caller observed neither assigned nor queued below
        # is genuinely out of routing, not mid-handoff.
        if call.assigned_agent_id:
            _forget_unqueued(get_redis_client(), call_sid)
            return _offered_swml(call, base_url, queue_slug, call_sid, cycle,
                                 native=native, segment_seen_at=seen_at)

        redis = get_redis_client()
        position = entry = None
        queue_read_ok = False
        if redis:
            try:
                position, entry = _queue_entry_for(
                    redis, workspace_id, queue_slug, call_sid,
                )
                queue_read_ok = True
            except Exception as e:
                logger.warning(f"Hold cycle {call_sid}: queue read failed: {e}")

        if not queue_read_ok:
            # Redis unavailable: keep the caller alive on plain music and
            # retry the decision next cycle. position=None suppresses the
            # announcement (we don't know it).
            return _cycle_swml(
                base_url, queue_slug, call_sid, cycle, None, None, None,
                native=native, segment_seen_at=seen_at,
            )

        if position is None:
            # Not queued, not assigned, not ended: the queue entry
            # evaporated under a live leg (admin cleared the queue, watchdog
            # swept a sibling, stale re-enqueue). Release honestly instead
            # of cycling music forever on a call routing has forgotten.
            #
            # Believed on the second fetch in a row, not the first. Two
            # ordinary moments look the same for a few milliseconds: a
            # requeue that has committed 'waiting' but not yet re-added the
            # entry, and a dispatch that claimed and dequeued the caller
            # after this fetch read the row. Released on the first, a caller
            # who is back in line, or being offered, would be hung up with
            # no callback.
            if not _unqueued_seen_before(redis, call_sid, caller_presence.HOLD_SILENCE_SECONDS):
                return _cycle_swml(
                    base_url, queue_slug, call_sid, cycle, None, None, None,
                    native=native, segment_seen_at=seen_at,
                )
            logger.warning(
                f"Hold cycle {call_sid}: no longer queued in '{queue_slug}' "
                f"and not assigned: releasing with no promise"
            )
            _schedule_release_teardown(call_sid, workspace_id)
            return _release_swml(False)

        _forget_unqueued(redis, call_sid)
        cap = _queue_hold_cap_seconds(queue_slug, workspace_id)
        # Time spent waiting for a person, every queue stay summed (not the
        # call's age, which counts the AI conversation and time talking to an
        # agent). The entry's arrival clock only for a call with no timeline.
        from app.services.interaction_timeline import (
            best_effort, queue_wait, queue_waited_seconds, record_queue_entered,
        )
        stays = queue_wait(call)
        if stays is not None and stays[1] is None:
            # Holding and unassigned, but every stay is closed: whatever put
            # them back in the queue didn't record it. Open one now, or the
            # clock (and with it the cap and the ceiling) stays stopped.
            best_effort(record_queue_entered, call, queue_slug)
            db.session.commit()
        waited = queue_waited_seconds(call)
        if waited is None:
            waited = _waited_seconds(entry)

        # Re-attempt dispatch on the caller's own clock.
        #
        # Dispatch is otherwise only tried at arrival, or when an agent
        # transitions to available. That leaves a hole the language policy
        # falls straight into: wait_then_translate declines a mismatched
        # agent at arrival (waited=0), and if that agent was already
        # available there is never a transition, so the wait never expires
        # and the caller holds until the cap turns them into a callback.
        #
        # The hold cycle is already the caller's timer, so ask again here.
        # Push-dispatch does the eligibility check with the real waited time
        # and owns the atomic claim, so this is a nudge rather than a second
        # dispatch implementation.
        try:
            from app.services.queue_service import QueueService
            qs_retry = QueueService(get_redis_client(), workspace_id=workspace_id)
            for agent_id in qs_retry.get_available_agents(queue_slug):
                qs_retry._push_dispatch_waiting_call(str(agent_id))
                db.session.refresh(call)
                if call.assigned_agent_id:
                    logger.info(
                        f"Hold cycle {call_sid}: dispatched to agent "
                        f"{call.assigned_agent_id} after waiting {waited}s"
                    )
                    return _offered_swml(call, base_url, queue_slug, call_sid, cycle,
                                         native=native, segment_seen_at=seen_at)
        except Exception as e:
            logger.warning(
                f"Hold cycle {call_sid}: re-dispatch attempt failed "
                f"(continuing to hold): {e}"
            )

        if cap is not None and waited is not None and waited >= cap:
            claimed, callback = _claim_hold_release(
                call, queue_slug, workspace_id, waited, cap,
            )
            if claimed:
                _schedule_release_teardown(call_sid, workspace_id)
                return _release_swml(callback is not None)
            # Lost the claim: a dispatch or teardown won between the cap
            # check and now. Serve whatever the winner decided.
            db.session.refresh(call)
            if call.assigned_agent_id:
                return _offered_swml(call, base_url, queue_slug, call_sid, cycle,
                                     native=native, segment_seen_at=seen_at)
            if call.end_reason == END_REASON_CALLBACK_SCHEDULED:
                _schedule_release_teardown(call_sid, workspace_id)
                return _release_swml(_pending_callback_for(call) is not None)
            return _swml_doc(["hangup"])

        if waited is not None and waited >= HOLD_LOOP_CEILING_SECONDS:
            # Cap disabled by the admin; the hard ceiling still bounds the
            # hold. Claimed like the cap's release, then dequeued, so no
            # dispatch or Take lands during the goodbye; no promise: a
            # disabled cap must not silently start scheduling callbacks.
            if not _claim_release(call, END_REASON_HOLD_CEILING):
                db.session.refresh(call)
                if call.assigned_agent_id:
                    return _offered_swml(call, base_url, queue_slug, call_sid, cycle,
                                         native=native, segment_seen_at=seen_at)
                return _swml_doc(["hangup"])
            try:
                from app.services.queue_service import QueueService
                QueueService(
                    redis, workspace_id=workspace_id,
                ).remove_call_from_all_queues(call_sid)
            except Exception as e:
                logger.warning(
                    f"Hold cycle {call_sid}: ceiling dequeue failed: {e}"
                )
            logger.warning(
                f"Hold cycle {call_sid}: hit the {HOLD_LOOP_CEILING_SECONDS}s "
                f"ceiling (queue '{queue_slug}' has no max-wait cap): "
                f"releasing with no promise"
            )
            _schedule_release_teardown(call_sid, workspace_id)
            return _release_swml(False)

        # Normal iteration (presence was touched above, which also feeds the
        # watchdog's heartbeat fast-skip).
        return _cycle_swml(
            base_url, queue_slug, call_sid, cycle, position, waited, cap,
            native=native, segment_seen_at=seen_at,
        )


def after_conference_swml(call_sid: str, base_url: str) -> Dict[str, Any]:
    """The caller's interaction conference ended under them: decide where
    they go (``_after_conference_decision``), then stop what ran for the
    agent that conference was for (translation in their language, their
    Assist sidecar: call_handoff), now that the decision has moved the call
    on to whoever has it next."""
    doc = _after_conference_decision(call_sid, base_url)
    try:
        from app.models import Call
        from app.tenancy import workspace_context
        call = Call.find_by_sid(call_sid) if call_sid else None
        if call is not None and call.ended_at is None and call.status not in Call.TERMINAL_STATUSES:
            from app.services.call_handoff import end_agent_session
            with workspace_context(call.workspace_id):
                end_agent_session(call)
    except Exception as e:
        logger.warning(f"After-conference {call_sid}: handoff cleanup failed: {e}")
    return doc


def _after_conference_decision(call_sid: str, base_url: str) -> Dict[str, Any]:
    """Decide the fate of a caller leg whose interaction conference just
    ended under it.

    The agent's conference member joins with ``end_on_exit``, so the agent
    leaving ends the conference and the caller's script resumes at the
    ``transfer`` that fetches this. Two ways that happens with the caller
    still alive:

      - Return-to-queue: call_control committed status='waiting', cleared
        the assignment and re-enqueued before telling the agent's browser
        to hang up, so by the time this fetch arrives the durable state
        already says "back in the queue". Speak the handoff announcement
        and ``transfer`` into the SWML hold cycle, the machine that owns
        position announcements, re-dispatch and the hold cap. An inline
        ``hangup`` after ``join_conference`` would instead disconnect the
        returned caller the moment the agent left.

      - The agent's leg dropped mid-call (a crash, a reload, the network):
        status is still 'active' and End didn't record ``call_end_intent``.
        The caller goes back to the front of the queue with an apology.
        (End hangs the caller up itself; one still here is hung up.)

    A caller re-taken by another agent between the return commit and this
    fetch, or transferred to one (status 'assigned'), holds in the hold
    cycle until that agent answers, as every offered caller does, never
    alone in a conference an agent may not answer. Everything else
    defaults to hangup: this endpoint must never strand a leg in silence or
    re-join a conference nobody is coming back to.
    """
    from app.models import Call
    from app.services.redis_service import get_redis_client
    from app.tenancy import workspace_context

    call = Call.find_by_sid(call_sid) if call_sid else None
    if call is None:
        logger.warning(
            f"After-conference: unknown call {call_sid!r}: hanging up"
        )
        return _swml_doc(["hangup"])

    with workspace_context(call.workspace_id):
        if (
            call.ended_at is not None
            or call.status in Call.TERMINAL_STATUSES
            or call.end_reason is not None
        ):
            return _swml_doc(["hangup"])

        # The fetch proves the leg survived the conference teardown
        # (caller_presence; it also feeds _return_verify and the watchdog).
        from app.services import caller_presence
        caller_presence.touch(call_sid, 'hold')

        if call.status == 'waiting' and call.assigned_agent_id is None:
            queue_slug = (call.queue_id or '').strip()
            if not queue_slug:
                logger.warning(
                    f"After-conference {call_sid}: returned to queue but no "
                    f"queue to hold in: hanging up"
                )
                return _swml_doc(["hangup"])
            # (A vanished queue entry is not checked here: the hold cycle's
            # first fetch releases honestly in that case, with wording we'd
            # only duplicate.)
            logger.info(
                f"After-conference {call_sid}: returned to queue "
                f"'{queue_slug}': announcing and entering the hold cycle"
            )
            return _swml_doc([
                {"play": {"url": f"say:{RETURN_TO_QUEUE_ANNOUNCEMENT}"}},
                {"transfer": {
                    "dest": hold_cycle_url(base_url, queue_slug, call_sid, 1)
                }},
            ])

        if call.status == 'assigned' and call.assigned_agent_id:
            # Re-taken between the return commit and this fetch, or
            # transferred to a named agent (call_transfer.py). The caller
            # holds until that agent answers; their Answer moves the caller
            # into a fresh instance of the same conference.
            # A transfer is offered only now: the old conference is over, so
            # the new agent can't join it just before it ends under them.
            from app.services.call_transfer import offer_transfer_once
            offer_transfer_once(call)
            queue_slug = (call.queue_id or '').strip()
            from app.services.call_offers import offer_answered
            if offer_answered(call) or not queue_slug:
                caller_presence.touch(call_sid, 'conference')
                return _join_conference_swml(call, base_url)
            return _swml_doc([
                {"play": {"url": f"say:{TRANSFER_HOLD_ANNOUNCEMENT}"}},
                {"transfer": {
                    "dest": hold_cycle_url(base_url, queue_slug, call_sid, 1)
                }},
            ])

        if call.status == 'active':
            # The conference ended under a caller who was talking to an agent.
            # Pressing End hangs up the caller first (api/calls.py end_call),
            # so a caller still here means the agent's leg dropped: a crash, a
            # reload, the network. Don't hang up on them for it.
            redis = get_redis_client()
            ended_on_purpose = False
            if redis:
                try:
                    ended_on_purpose = bool(redis.get(f"call_end_intent:{call_sid}"))
                except Exception:
                    pass
            if not ended_on_purpose:
                requeued = _requeue_after_agent_dropped(call)
                if requeued:
                    return _swml_doc([
                        {"play": {"url": f"say:{AGENT_DROPPED_ANNOUNCEMENT}"}},
                        {"transfer": {
                            "dest": hold_cycle_url(base_url, requeued, call_sid, 1)
                        }},
                    ])

        # Ended on purpose, or nothing to put them back into: hang up.
        return _swml_doc(["hangup"])


def _requeue_after_agent_dropped(call) -> Optional[str]:
    """The agent's leg dropped mid-call: back to the front of the call's
    queue for the next agent (priority 1, the most urgent), with the agent
    freed (offline: their line is gone; their browser sets them again when it
    comes back). Returns the queue slug, or None if there's no queue to put
    them in."""
    from sqlalchemy import text
    from app import db
    from app.services.queue_service import QueueService
    queue_slug = (call.queue_id or '').strip()
    if not queue_slug:
        return None
    dropped_agent = call.assigned_agent_id
    moved = db.session.execute(text(
        "UPDATE calls SET assigned_agent_id = NULL, status = 'waiting' "
        "WHERE id = :id AND status = 'active' RETURNING id"
    ), {'id': call.id}).fetchone()
    if not moved:
        db.session.rollback()
        return None
    from app.services.interaction_timeline import best_effort, record_return_to_queue
    best_effort(record_return_to_queue, call, queue_slug, reason='agent_disconnected', priority=1)
    # Their leg is over, as on a return or a transfer. Left open, a
    # supervisor's Whisper would coach the dead leg and the call would still
    # show them on it while the caller waits for the next agent.
    if dropped_agent:
        from app.models.call_leg import CallLeg
        for leg in (CallLeg.query.filter_by(call_id=call.id, user_id=dropped_agent, leg_type='human_agent')
                    .filter(CallLeg.status.in_(('active', 'on_hold', 'connecting'))).all()):
            leg.end_leg(reason='agent_disconnected')
    db.session.commit()
    db.session.refresh(call)
    # A held caller: the music stops and the hold goes with the agent, as on
    # a return or a transfer. Left behind, the next agent's Hold would find
    # it and play nothing. The agent is gone either way, so a stop that fails is
    # logged and the record kept (a Resume can still stop it).
    try:
        from app.services.call_hold import end_hold_for_handoff
        end_hold_for_handoff(call)
    except Exception as e:
        logger.warning(f"Agent-dropped requeue of call {call.id}: could not end the hold: {e}")
    from app.services.redis_service import get_redis_client
    qs = QueueService(get_redis_client(), workspace_id=call.workspace_id)
    try:
        context = json.loads(call.ai_context) if call.ai_context else {}
    except (ValueError, TypeError):
        context = {}
    try:
        if dropped_agent:
            state = qs.get_agent_status(str(dropped_agent)) or {}
            if state.get('status') == 'busy':
                qs.set_agent_status(str(dropped_agent), 'offline')
        qs.enqueue_call(
            call_id=call.signalwire_call_sid, queue_id=queue_slug, priority=1,
            context=context, caller_info={'number': call.customer_number, 'name': None},
        )
    except Exception as e:
        logger.warning(f"Agent-dropped requeue of call {call.id}: queue update failed: {e}")
    try:
        from app.services.callcenter_socketio import emit_call_event, emit_call_update
        emit_call_update(call)
        emit_call_event(call.id, 'transfer', {'action': 'agent_disconnected'}, call.signalwire_call_sid)
    except Exception:
        pass
    logger.warning(f"Call {call.id}: agent {dropped_agent}'s line dropped; caller back at the front of '{queue_slug}'")
    return queue_slug


def requeue_declined_offer(call, agent_id: int, reason: str = 'declined',
                           agent_next_status: str = 'available') -> bool:
    """The agent offered ``call`` declined it (the banner's Decline), or a
    transfer offer to them went unanswered (call_transfer): back in its queue
    for anyone else, and the agent free again. The caller holds in the hold
    cycle (moved back there if an Answer had already brought them into the
    conference); the next agent to answer brings them in.

    Only while the offer stands: the release is one conditional UPDATE (still
    assigned to this agent, still unanswered), so a timeout that fires as the
    agent accepts can't pull the call out from under them. Returns whether
    it was released. The agent goes to ``agent_next_status`` (Break when an
    offer went unanswered: call_offers) and the banner is withdrawn from all
    their tabs."""
    from sqlalchemy import text
    from app import db, socketio
    from app.services.interaction_timeline import (
        best_effort, record_queue_entered, record_queue_offer_declined,
    )
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client
    from app.services.ws_rooms import workspace_room

    queue_id = call.queue_id
    declining_agent = str(agent_id)
    released = db.session.execute(text(
        "UPDATE calls SET assigned_agent_id = NULL, status = 'waiting' "
        "WHERE id = :id AND assigned_agent_id = :agent AND status = 'assigned' RETURNING id"
    ), {'id': call.id, 'agent': int(agent_id)}).fetchone()
    if not released:
        db.session.rollback()
        logger.info(f"Offer of call {call.id} to agent {agent_id} no longer stands; not re-queued")
        return False
    db.session.commit()
    db.session.refresh(call)

    qs = QueueService(get_redis_client(), workspace_id=call.workspace_id)

    # Record the decline before the agent goes available below. Otherwise
    # set_agent_status('available') re-triggers push-dispatch, which sees
    # the same call at the queue head, picks the same agent (single-agent
    # setups) and rings them again, in an endless banner loop.
    qs.mark_decline(declining_agent, call.signalwire_call_sid)

    # Back in the queue means a queue stay is open: a call that was answered
    # and then handed on (a transfer its target didn't answer) has none, and
    # without one the hold cap's clock (interaction_timeline.queue_wait)
    # stands still.
    # Idempotent while a stay is already open (an ordinary declined offer).
    if queue_id:
        best_effort(record_queue_entered, call, queue_id)
    best_effort(record_queue_offer_declined, call, int(declining_agent))
    db.session.commit()

    # Re-add to the queue zset (was removed when this agent was assigned).
    if queue_id:
        try:
            context = json.loads(call.ai_context) if call.ai_context else {}
        except (ValueError, TypeError):
            context = {}
        qs.enqueue_call(
            call_id=call.signalwire_call_sid,
            queue_id=queue_id,
            priority=context.get('priority', 5),
            context=context,
            caller_info={'number': call.customer_number, 'name': None},
        )
        # A caller already moved into the conference (the agent answered,
        # then their own line never joined) goes back to holding, where the
        # hold cycle announces, enforces the cap and keeps proving they're
        # there, instead of sitting alone in the conference.
        from app.services import caller_presence
        last = caller_presence.seen(call.signalwire_call_sid)
        if last and last.get('where') == 'conference':
            try:
                from app.services.signalwire_api import get_signalwire_api
                from app.utils.url_utils import get_base_url
                get_signalwire_api().transfer_call(
                    call.signalwire_call_sid,
                    hold_cycle_url(get_base_url(), queue_id, call.signalwire_call_sid, 1),
                )
            except Exception as e:
                logger.warning(f"Re-queued call {call.id}: could not move the caller back to hold: {e}")
            # Their join started what runs for the agent they were brought to
            # (translation into that agent's language). A REST move fetches no
            # after-conference document, the one place that stops it, so
            # left alone it would run on through the hold, billing, and into
            # the next agent's call.
            try:
                from app.services.call_handoff import end_agent_session
                from app.tenancy import workspace_context
                with workspace_context(call.workspace_id):
                    end_agent_session(call)
            except Exception as e:
                logger.warning(f"Re-queued call {call.id}: handoff cleanup failed: {e}")

    # Free the declining agent so they can take the next call (or this one
    # again, if there are no other agents; that's a separate "exclude
    # declined-by" feature). Only clear if Redis still thinks they're busy
    # on this call.
    agent_state = qs.get_agent_status(declining_agent)
    if agent_state and agent_state.get('current_call_id') == call.signalwire_call_sid:
        qs.set_agent_status(declining_agent, agent_next_status)
    from app.services.call_offers import withdraw
    withdraw(agent_id, call.id, reason)

    # Offer it to whoever is already free now, not at the caller's next
    # hold-cycle fetch (dispatch otherwise runs only then, or when an agent
    # becomes available). Push-dispatch serves the longest-waiting eligible
    # caller and skips the agent who just declined (mark_decline above).
    if queue_id:
        try:
            for other in qs.get_available_agents(queue_id):
                if str(other) == declining_agent:
                    continue
                qs._push_dispatch_waiting_call(str(other))
                db.session.refresh(call)
                if call.assigned_agent_id:
                    break
        except Exception as e:
            logger.warning(f"Re-queued call {call.id}: re-dispatch attempt failed: {e}")

    # Notify the workspace's dashboards: the call is back in the queue.
    socketio.emit('queue_update', {
        'call': call.to_dict(include_contact=True),
        'queue_id': queue_id,
        'action': 'added',
    }, room=workspace_room(call.workspace_id))

    logger.info(
        f"Re-queued call {call.id} into '{queue_id}' after agent "
        f"{declining_agent} declined"
    )
    return True


def schedule_return_verify(call_sid: str, workspace_id) -> None:
    """Arrange the survival check for a returned-to-queue caller whose
    customer-leave event just arrived. The conference dying under the
    caller is expected on that path (their leg should be fetching
    /after-conference right now), but if SignalWire tore the leg down with
    the conference instead, nothing else will ever close the row
    (SWML-parked legs deliver no call-state webhook), so verify shortly
    and reap only if the leg never checked in."""
    from flask import current_app

    from app import socketio

    app = current_app._get_current_object()
    socketio.start_background_task(_return_verify, app, call_sid, workspace_id)


def _return_verify(app, call_sid: str, workspace_id) -> None:
    """Runs ~RETURN_VERIFY_DELAY_SECONDS after a returned-to-queue
    caller left their conference. A surviving leg has heartbeated (the
    /after-conference fetch and every hold cycle set ``call_heartbeat``) or
    the call has progressed (re-assigned / active / terminal); absent all
    of those, the leg died with the conference: ``reap_call`` closes the
    row (abandoned_in_queue), dequeues and backstop-ends the leg."""
    from app import socketio
    from app.models import Call
    from app.services.call_watchdog import reap_call
    from app.services.redis_service import get_redis_client
    from app.tenancy import workspace_context

    with app.app_context():
        socketio.sleep(RETURN_VERIFY_DELAY_SECONDS)
        with workspace_context(workspace_id):
            call = Call.find_by_sid(call_sid)
            if call is None:
                return
            if call.ended_at is not None or call.status in Call.TERMINAL_STATUSES:
                return
            from app.services.call_transfer import transfer_pending
            returned = call.status == 'waiting' and call.assigned_agent_id is None
            if not returned and not transfer_pending(call):
                # Progressed: re-taken, answered, or otherwise moved on.
                return
            redis = get_redis_client()
            if redis is None:
                return
            try:
                heartbeat = redis.get(f"call_heartbeat:{call_sid}")
            except Exception as e:
                # Unknown is not gone: never reap a live caller over a
                # Redis blip. The watchdog's sweep owns the long tail.
                logger.warning(
                    f"Return verify {call_sid}: heartbeat read failed: {e}"
                )
                return
            if heartbeat:
                return  # leg alive in the hold cycle
            logger.warning(
                f"Return verify {call_sid}: leg never re-entered the hold "
                f"cycle after its conference ended: closing the row"
            )
            # The teardown frees the target (assigned) and, with a transfer
            # in flight, the agent who started it.
            try:
                reap_call(call)
            except Exception as e:
                logger.error(f"Return verify {call_sid}: cleanup failed: {e}")


# ---------------------------------------------------------------------------
# Unified queue onboarding, used by both /direct-inbound and /route
# ---------------------------------------------------------------------------

class _AssignmentGone(Exception):
    """The call was torn down between the claim and the offer."""


def enqueue_and_build_swml(
    *,
    call,
    queue_slug: str,
    context: Dict[str, Any],
    base_url: str,
    routing_strategy: str = 'round_robin',
    caller_language: str = 'en-US',
    agent_languages: Optional[Dict[str, Any]] = None,
    skill_levels: Optional[Dict[str, Any]] = None,
    priority: int = 5,
    start_live_transcribe: bool = True,
) -> Dict[str, Any]:
    """Single queue-onboarding entry point. Both /direct-inbound (PSTN caller
    arrives directly at a phone number) and /route (AI agent transfers a
    caller to the queue) call this. They differ only in what context they've
    collected and pass in; the queue lifecycle from here on is identical.

    Side effects (all best-effort, none of them fatal to returning SWML):
      - Ensures Conference DB row exists for ``interaction-<call_sid>``
      - Enqueues the call in Redis ``queue:<slug>`` (no-op if already there)
      - Emits ``queue_update action='added'`` so dashboards refresh
      - If an agent is available right now, dispatches them: marks Call as
        assigned, sets their Redis status to busy, removes from queue zset,
        emits ``call_assignment`` to the agent's room

    Returns: SWML dict for the caller's leg: answer, live_transcribe, the
        greeting, then a ``transfer`` into the SWML hold cycle, whether or
        not an agent was dispatched. The cycle (``hold_cycle_swml``) owns
        position announcements, the ``max_wait_before_ai_fallback``
        timeout and the conference join once the agent answers (their
        Answer moves the caller there too: ``bring_caller_to_agent``).
        See ``_claim_hold_release``.
    """
    from datetime import datetime
    from app import db, socketio
    from app.models import Conference, User
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client
    from app.utils.url_utils import signed_webhook_url

    call_sid = call.signalwire_call_sid
    conference_name = f"interaction-{call_sid}"

    # Conference DB row, so ConferenceParticipants / supervisor monitoring
    # / call-leg tracking have a row to attach to. Owner is filled later if a
    # dispatch happens below; otherwise stays NULL until push-dispatch later.
    try:
        conf = Conference.get_active_by_name(conference_name)
        if not conf:
            conf = Conference.create_interaction_conference(
                call_id=call_sid,
                queue_id=queue_slug,
                agent_user_id=None,
            )
    except Exception as e:
        logger.warning(f"enqueue_and_build_swml: Conference row creation failed (non-fatal): {e}")
        conf = None

    if call.conference_name != conference_name:
        call.conference_name = conference_name
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Enqueue in Redis, keyed to the call's workspace.
    qs = QueueService(get_redis_client(), workspace_id=call.workspace_id)
    queue_position = 1
    try:
        queue_result = qs.enqueue_call(
            call_id=call_sid,
            queue_id=queue_slug,
            priority=priority,
            context=context,
            caller_info={
                'number': call.customer_number,
                'name': context.get('customer_name'),
            },
        )
        if isinstance(queue_result, dict):
            queue_position = queue_result.get('position', 1)
    except Exception as e:
        logger.warning(f"enqueue_and_build_swml: enqueue failed (non-fatal): {e}")

    # Emit queue_update so the workspace's Queue tab + counts update.
    try:
        from app.services.ws_rooms import workspace_room
        socketio.emit('queue_update', {
            'call': call.to_dict(include_contact=True),
            'queue_id': queue_slug,
            'action': 'added',
        }, room=workspace_room(call.workspace_id))
    except Exception as e:
        logger.warning(f"enqueue_and_build_swml: queue_update emit failed: {e}")

    # Default greeting (no-agent path). Switches below if we dispatch now.
    greeting = (
        f"say:All of our specialists are currently helping other customers. "
        f"You are number {queue_position} in the queue. Please hold."
    )
    agent_dispatched = False

    # Immediate-dispatch check. Same selection used by push-dispatch later if
    # no agent is available now: one code path.
    # An agent reserved for this call but not (yet) assigned it: released if
    # the claim loses or fails, or they'd stay busy with no call.
    reserved_agent_id = None
    try:
        available_agents = qs.get_available_agents(queue_slug)
        if available_agents:
            # Build the map when the caller didn't supply one. /direct-inbound
            # passes none, and select_agent skips its language-preference pass
            # entirely on a falsy map, so without this the path a PSTN caller
            # actually arrives on would never prefer an agent who speaks
            # their language. (The translation flag reads the User row; the
            # selection needs the map.)
            if not agent_languages:
                try:
                    agent_languages = qs.get_languages_for_agents(available_agents)
                except Exception as e:
                    logger.warning(
                        f"enqueue_and_build_swml: agent language lookup failed "
                        f"(routing without language preference): {e}"
                    )
                    agent_languages = {}
            # A caller who has just arrived has waited zero seconds, so any
            # policy that holds out for a language match declines the fallback
            # here and lets them queue. The delayed path re-asks with the real
            # wait time as the caller sits in the hold cycle.
            from app.models import Queue as QueueModel
            from app.services.call_language import language_fallback_allowed
            queue_row = QueueModel.query.filter_by(
                slug=queue_slug, workspace_id=call.workspace_id,
            ).first()
            agent_id_str = qs.select_agent(
                queue_slug=queue_slug,
                routing_strategy=routing_strategy,
                available_agents=available_agents,
                skill_levels=skill_levels or {},
                call_priority=priority,
                caller_language=caller_language,
                agent_languages=agent_languages or {},
                allow_language_fallback=language_fallback_allowed(
                    queue_row, waited_seconds=0, caller_language=caller_language,
                ),
            )
            if agent_id_str:
                # Unscoped (a platform-user agent is invisible inside the
                # call's workspace scope; see QueueService
                # _push_dispatch_waiting_call). And reserved atomically
                # before the claim: another dispatch may be handing the same
                # agent a different call right now.
                agents = User.query.execution_options(workspace_bypass=True)
                try:
                    selected_user = agents.filter_by(id=int(agent_id_str)).first()
                except (ValueError, TypeError):
                    selected_user = agents.filter_by(email=agent_id_str).first()
                if (selected_user and selected_user.signalwire_address
                        and qs.reserve_agent(str(selected_user.id), call_sid)):
                    reserved_agent_id = str(selected_user.id)
                    # Atomic claim, as in push-dispatch. Two
                    # immediate-dispatch paths can fire in parallel (two
                    # concurrent inbound calls arriving while several agents
                    # are available); without the WHERE clause both would
                    # write to assigned_agent_id and one of the banner
                    # recipients would later get rejected on Take.
                    from sqlalchemy import text
                    from app.models.call import live_call_claim_guard
                    claim_at = datetime.utcnow()
                    _guard_sql, _guard_binds = live_call_claim_guard()
                    claim = db.session.execute(
                        text(
                            "UPDATE calls "
                            "SET assigned_agent_id = :uid, assigned_at = :ts, status = 'assigned' "
                            "WHERE id = :id AND assigned_agent_id IS NULL "
                            + _guard_sql +
                            "RETURNING id"
                        ),
                        {'uid': selected_user.id, 'ts': claim_at, 'id': call.id,
                         **_guard_binds},
                    )
                    if claim.fetchone():
                        if conf:
                            conf.owner_user_id = selected_user.id
                        # Committed on its own, before the extras below, so
                        # a rollback after one of them fails can't take the
                        # claim with it and ring the agent for a call the
                        # database no longer gives them. A commit
                        # that fails here leaves the reservation for the
                        # handler below to release.
                        db.session.commit()
                        reserved_agent_id = None  # now an assignment
                        try:
                            from app.services.interaction_timeline import best_effort, record_queue_offered
                            best_effort(record_queue_offered, call, selected_user.id, claim_at)
                            # Language-preference fallback -> live
                            # translation. Shared with the delayed
                            # push-dispatch path so a caller who waits for an
                            # agent gets the same treatment as one dispatched
                            # on arrival; that is the common case here, since
                            # waiting is what happens when no matching agent
                            # was free.
                            from app.services.call_language import (
                                flag_translation_if_mismatched,
                            )
                            flag_translation_if_mismatched(call, selected_user)
                            db.session.commit()
                            db.session.refresh(call)
                        except Exception:
                            db.session.rollback()
                        # The claim is committed, so a caller who hung up
                        # while the steps above ran has been torn down and
                        # the agent released. Ring only for an assignment
                        # that still stands.
                        db.session.refresh(call)
                        if (call.status != 'assigned'
                                or call.assigned_agent_id != selected_user.id):
                            logger.info(
                                f"enqueue_and_build_swml: call {call_sid} is no "
                                f"longer assigned to agent {selected_user.id} "
                                f"(status={call.status}); not ringing them")
                            raise _AssignmentGone()
                        try:
                            qs.set_agent_status(
                                str(selected_user.id), 'busy', current_call_id=call_sid
                            )
                        except Exception as e:
                            logger.warning(f"enqueue_and_build_swml: agent busy failed: {e}")
                        try:
                            qs.remove_call_from_all_queues(call_sid)
                        except Exception as e:
                            logger.warning(f"enqueue_and_build_swml: dequeue after assign failed: {e}")
                        emit_call_assignment_to_agent(
                            call=call,
                            agent=selected_user,
                            conference_name=conference_name,
                            queue_slug=queue_slug,
                            context=context,
                        )
                        if call.needs_translation:
                            # The caller is about to be connected to someone
                            # who does not speak their language. Say so, in
                            # their language, before the pause starts: an
                            # unexplained delay between replies reads as a
                            # broken line, and a caller who hangs up on a
                            # working translation is worse off than one who
                            # waited for a matching agent.
                            from app.services.call_language import (
                                translation_notice,
                            )
                            greeting = "say:" + translation_notice(
                                call.caller_language
                            )
                        else:
                            greeting = (
                                "say:Connecting you to an agent now. "
                                "They'll be joining you shortly, please hold."
                            )
                        agent_dispatched = True
                    else:
                        # Lost the race: another path claimed the call. Fall
                        # through to the announcement-loop branch so this
                        # caller gets a normal queue experience while the
                        # winning path runs its own dispatch sequence.
                        db.session.rollback()
                        qs.unreserve_agent(str(selected_user.id), call_sid)
                        reserved_agent_id = None
                        logger.info(
                            f"enqueue_and_build_swml: lost claim race on "
                            f"call {call_sid}: another worker assigned. "
                            f"Falling through to queue hold."
                        )
    except _AssignmentGone:
        pass
    except Exception as e:
        logger.warning(f"enqueue_and_build_swml: immediate-dispatch check failed (non-fatal): {e}")
        if reserved_agent_id:
            db.session.rollback()
            qs.unreserve_agent(reserved_agent_id, call_sid)

    # Caller-side SWML, the same structure for /direct-inbound and /route.
    main_section: list = ["answer"]
    if start_live_transcribe:
        # Persists across the conference join so transcripts continue to flow
        # to /api/webhooks/transcription throughout the call.
        #
        # lang: the caller's known language (threaded in by /route from
        # global_data, by /direct-inbound from the call/contact). Only
        # matters on the /direct-inbound path in practice: when an AI agent
        # transfers here a session is already running on this leg and the
        # re-start below is a no-op.
        from app.services.call_language import normalize_language, transcribe_vad_silence_ms
        main_section.append({
            "live_transcribe": {
                "action": {
                    "start": {
                        "webhook": signed_webhook_url(f"{base_url}/api/webhooks/transcription"),
                        "lang": normalize_language(caller_language) or 'en-US',
                        "live_events": True,
                        "ai_summary": True,
                        # Steer the end-of-session summary toward a CRM wrap-up note.
                        # Delivered on teardown as conversation_summary in the
                        # calling.ai.transcribe.conversation_log event, which becomes
                        # the wrap-up note (webhooks._apply_ai_wrapup_summary). This is
                        # the conference/human leg, so it captures the human
                        # conversation. This is the canonical copy of the wrap-up
                        # summary prompt. The only other copy is the REST manual-start
                        # path in services/signalwire_api.py; keep the two in sync.
                        "ai_summary_prompt": (
                            "Summarize this call for an agent's CRM wrap-up in 2-4 "
                            "sentences of plain prose (no headings or lists). Cover ONLY "
                            "what actually happened: why the caller reached out, what was "
                            "discussed or done, and how the call ended. Do NOT invent or "
                            "assume outcomes, next steps, follow-ups, or appointments that "
                            "were not explicitly stated in the conversation. If the call "
                            "was brief, unresolved, or the caller was unclear, say so "
                            "plainly rather than inferring a resolution."
                        ),
                        "direction": ["remote-caller", "local-caller"],
                        "vad_silence_ms": transcribe_vad_silence_ms(),
                    }
                }
            }
        })
    main_section.append({"play": {"url": greeting}})
    # This fetch is the caller's leg too (caller_presence), and they're
    # headed for the hold cycle. A caller who hangs up during the greeting
    # never fetches it, and the greeting plays before the queue, so nothing
    # reports them gone: without this, never seen in hold, they'd stay
    # 'waiting' (offered to agents) until the watchdog's age cap.
    from app.services import caller_presence
    caller_presence.touch(call_sid, 'hold')
    if agent_dispatched:
        # An agent is being offered the call. The caller holds (the hold
        # cycle, which keeps proving they're there) until the agent answers;
        # the Answer moves them into the conference (bring_caller_to_agent).
        # Parked in the conference instead, they would be left alone in it
        # when the offer is declined or goes unanswered.
        main_section.append({
            "transfer": {
                "dest": hold_cycle_url(base_url, queue_slug, call_sid, 1)
            }
        })
    else:
        # Nobody available: enter the SWML hold cycle instead of the
        # conference. Each cycle plays the position + music and transfers
        # back to /api/queues/<slug>/hold, whose response is the next
        # decision (keep holding / join_conference once dispatched /
        # callback promise at the hold cap).
        main_section.append({
            "transfer": {
                "dest": hold_cycle_url(base_url, queue_slug, call_sid, 1)
            }
        })

    return {"version": "1.0.0", "sections": {"main": main_section}}


# ---------------------------------------------------------------------------
# Call assignment dispatch
# ---------------------------------------------------------------------------


def emit_call_assignment_to_agent(
    *,
    call,
    agent,
    conference_name: str,
    queue_slug: str,
    context: Optional[Dict[str, Any]] = None,
    transfer: Optional[Dict[str, Any]] = None,
) -> bool:
    """Notify an agent's frontend about an incoming call assignment.

    Returns True if the event was emitted, False if preconditions weren't met
    (missing agent, missing call, etc.); callers can use this to decide
    whether to fall back to "no agent available" SWML.

    Args:
        call: Call ORM row. Must have signalwire_call_sid, id, from_number,
              contact_id.
        agent: User ORM row representing the dispatched agent.
        conference_name: SignalWire conference the agent should join, e.g.
            ``interaction-<call_sid>``. Caller is (or will be) in this same
            conference.
        queue_slug: the queue this dispatch came from, surfaced in the
            agent's UI for context.
        context: optional AI-collected or routing context to surface in the
            agent's incoming-call banner.
        transfer: ``{'from': {'id', 'name'}, 'note'}`` when another agent is
            handing this call over (call_control.transfer_call); the banner
            says who and shows the note.
    """
    from app import socketio  # local import: avoids a circular import at module load

    if not agent or not call:
        logger.warning(
            "emit_call_assignment_to_agent skipped: missing agent or call "
            f"(agent={bool(agent)}, call={bool(call)})"
        )
        return False

    context = context or {}

    payload = {
        'call_id': call.signalwire_call_sid,
        'call_db_id': call.id,
        'caller_number': call.customer_number,
        'queue_id': queue_slug,
        'context': context,
        'agent_id': agent.id,
        'agent_name': agent.name or agent.email,
        'conference_name': conference_name,
        'agent_call_sid': None,  # server-initiated dial-out pattern not used
        'customer_info': {
            'phone': call.customer_number,
            'name': context.get('customer_name'),
            'contact_id': call.contact_id,
        },
    }
    if transfer:
        payload['assignment_type'] = 'transfer'
        payload['transferred_by'] = transfer.get('from')
        payload['transfer_note'] = transfer.get('note')

    socketio.emit('call_assignment', payload, room=str(agent.id))
    # Unanswered, it expires: back to the queue, the agent on Break.
    from app.services.call_offers import start_timer
    start_timer(call, agent.id, kind='queue')
    logger.info(
        f"Dispatched call {call.signalwire_call_sid} → agent {agent.id} "
        f"({agent.email}) via conference {conference_name}"
    )

    # No caller-side announcement from here. The caller hears it from their
    # own SWML: the entry greeting on immediate dispatch, then the join
    # document the agent's Answer moves them to (bring_caller_to_agent, or
    # their next hold-cycle fetch if that move doesn't land).

    # The AI Coach (sidecar) is not attached here. The sidecar bills per
    # minute, so we don't pre-attach speculatively at dispatch: the agent decides
    # per-call via the Coach panel mode picker, which hits
    # POST /api/calls/<sid>/coach/attach to start it. Admin gates this with
    # the `can_use_coach` permission flag.

    return True

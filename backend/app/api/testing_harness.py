"""Synthetic-caller test harness endpoints.

Serves the SWML for an outbound "caller bot" leg (an AI playing a customer
persona, dialed at this deployment's own inbound number by the orchestrator
in ``testing/run_scenario.py``), receives the bot's post-prompt verdict, and
exposes per-call ground truth for assertions.

Registered only when ``TESTING_HARNESS_ENABLED`` is truthy (see
``app/__init__.py``), so an install that never sets the flag has none of
these routes. Auth mirrors the rest of the API surface:

  - ``/bot-swml`` and ``/verdict`` are fetched/POSTed by SignalWire, so they
    sit behind ``require_webhook_auth`` and their URLs are produced by
    ``signed_webhook_url``, the same contract as every other webhook route.
  - Every other route is driven by the orchestrator and enforces
    ``require_internal_auth``.

Verdicts live only in Redis (with a TTL). The setup routes (queues, seeded
agents and contacts, run resets) do write product rows; the product side of
a test call is recorded by the normal call pipeline, which is what the
assertions read back.
"""

import base64
import json
import logging
import re
from datetime import datetime

from flask import Blueprint, jsonify, request

from app.utils.webhook_auth import require_internal_auth, require_webhook_auth

logger = logging.getLogger(__name__)

harness_bp = Blueprint('testing_harness', __name__)

_VERDICT_TTL_SECONDS = 6 * 3600
_RUN_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')


def _verdict_key(run_id: str) -> str:
    return f'testing:verdict:{run_id}'


def _clean_run_id(raw) -> str | None:
    raw = (raw or '').strip()
    return raw if _RUN_ID_RE.match(raw) else None


@harness_bp.route('/ping', methods=['GET'])
@require_internal_auth
def ping():
    """Orchestrator preflight: proves the harness is enabled and auth works.
    Also names the default workspace so a non-hosted run knows where its
    calls land."""
    from app.tenancy import DEFAULT_WORKSPACE_ID
    from app.utils.url_utils import get_base_url
    try:
        # Fresh, because right after a runtime rotation another worker's 5 s
        # cache could still hand the runner the dead tunnel.
        public_url = get_base_url(fresh=True)
    except RuntimeError:
        public_url = None
    return jsonify({'ok': True, 'harness': 'enabled',
                    'default_workspace_id': DEFAULT_WORKSPACE_ID,
                    # The URL the running backend hands SignalWire (a runtime
                    # value wins over .env), so the runner tests the tunnel
                    # the stack is actually on, not the one .env remembers.
                    'public_url': public_url})


@harness_bp.route('/bot-swml', methods=['GET', 'POST'])
@require_webhook_auth
def bot_swml():
    """SWML for the caller-bot leg, rendered from a b64 mission envelope.

    Query params:
        m: urlsafe-b64 JSON: {persona, post_prompt, temperature?, params?,
           languages?}
        run_id: correlates the leg with its verdict.

    The mission rides in the URL (same mechanism as /api/swml/initial-call's
    ``?ctx=``) so the bot needs no server-side state before the call exists.
    """
    run_id = _clean_run_id(request.args.get('run_id'))
    if run_id is None:
        return jsonify({'error': 'run_id query param is required'}), 400
    try:
        mission = json.loads(
            base64.urlsafe_b64decode((request.args.get('m') or '').encode())
        )
        persona = mission['persona']
        post_prompt = mission['post_prompt']
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("bot-swml: bad mission envelope (%s)", exc)
        return jsonify({'error': 'invalid mission envelope'}), 400

    from app.utils.url_utils import get_base_url, signed_webhook_url
    verdict_url = signed_webhook_url(
        f"{get_base_url()}/api/testing/verdict?run_id={run_id}"
    )

    params = {
        # The bot is the caller: stay quiet until the far end greets.
        'wait_for_user': True,
        'attention_timeout': 20000,
        # Safety net: a stuck conversation still ends and still yields a
        # verdict, rather than burning minutes until someone kills the leg.
        'inactivity_timeout': 90000,
    }
    params.update(mission.get('params') or {})

    ai_verb = {
        'prompt': {
            'text': persona,
            'temperature': mission.get('temperature', 0.6),
        },
        'post_prompt': {'text': post_prompt, 'temperature': 0.0},
        'post_prompt_url': verdict_url,
        'params': params,
    }
    # Optional multilingual voice/ASR config for the bot: a list of SWML
    # language entries ({name, code, voice}), e.g. ElevenLabs multilingual
    # voices, so scenarios can exercise language memory and mid-call
    # switching on the receiving agents.
    if mission.get('languages'):
        ai_verb['languages'] = mission['languages']
    ai_verb.update({
        'SWAIG': {
            'functions': [
                {
                    'function': 'end_call',
                    'purpose': (
                        'Hang up the phone. Use this once your mission is '
                        'complete and you have said goodbye.'
                    ),
                    'argument': {'type': 'object', 'properties': {}},
                    # Serverless: a constant data_map output carrying a
                    # hangup action, so there is no webhook round-trip and it
                    # works from a bare SWML document.
                    'data_map': {
                        'output': {
                            'response': 'The call is ending now.',
                            'action': [
                                {
                                    'SWML': {
                                        'version': '1.0.0',
                                        'sections': {'main': [{'hangup': {}}]},
                                    }
                                }
                            ],
                        }
                    },
                }
            ]
        },
    })

    document = {
        'version': '1.0.0',
        'sections': {
            'main': [
                # Both legs on tape, so a person can listen afterwards for
                # anything the structured assertions can't measure.
                {'record_call': {'format': 'mp3', 'stereo': True,
                                 'direction': 'both'}},
                {'ai': ai_verb},
                {'hangup': {}},
            ]
        },
    }
    logger.info("bot-swml: served mission for run %s", run_id)
    return jsonify(document)


@harness_bp.route('/verdict', methods=['POST'])
@require_webhook_auth
def receive_verdict():
    """Post-prompt receiver for the bot leg, parked in Redis by run_id."""
    run_id = _clean_run_id(request.args.get('run_id'))
    if run_id is None:
        return jsonify({'error': 'run_id query param is required'}), 400
    data = request.get_json(silent=True) or {}

    post_prompt_data = data.get('post_prompt_data') or {}
    parsed = post_prompt_data.get('parsed') or []
    # The bot's own log: what it said and whether the far end cut it off
    # (interrupted, barged, text_heard_approx). Caller speech the product
    # never heard is usually the bot stopping itself on hearing the product
    # speak, and only this log shows that. Prompts are left out: they are
    # the scenario's persona.
    bot_log = data.get('raw_call_log') or data.get('call_log')
    if not isinstance(bot_log, list):
        bot_log = []
    record = {
        'received_at': datetime.utcnow().isoformat(),
        'call_id': data.get('call_id'),
        'caller_id_num': data.get('caller_id_num'),
        'raw': post_prompt_data.get('raw'),
        'parsed': parsed[0] if parsed else None,
        'global_data': data.get('global_data') or {},
        'call_log': [e for e in bot_log
                     if isinstance(e, dict) and e.get('role') != 'system'],
    }

    from app.services.redis_service import get_redis_client
    redis_client = get_redis_client()
    if redis_client is None:
        logger.error("verdict: Redis unavailable: verdict for %s dropped", run_id)
        return jsonify({'error': 'storage unavailable'}), 503
    redis_client.set(
        _verdict_key(run_id), json.dumps(record), ex=_VERDICT_TTL_SECONDS
    )
    logger.info(
        "verdict: stored for run %s (call %s, parsed=%s)",
        run_id, record['call_id'], record['parsed'] is not None,
    )
    return jsonify({'success': True})


@harness_bp.route('/verdict/<run_id>', methods=['GET'])
@require_internal_auth
def get_verdict(run_id):
    run_id = _clean_run_id(run_id)
    if run_id is None:
        return jsonify({'error': 'bad run_id'}), 400
    from app.services.redis_service import get_redis_client
    redis_client = get_redis_client()
    raw = redis_client.get(_verdict_key(run_id)) if redis_client else None
    if not raw:
        return jsonify({'found': False}), 404
    raw = raw.decode() if isinstance(raw, (bytes, bytearray)) else raw
    return jsonify({'found': True, 'verdict': json.loads(raw)})


# Queue fields a scenario may change, snapshotted before the first change in a
# workspace so /reset-run-state can put them back. is_active is included so a
# queue a scenario created is switched off again rather than left routable.
_QUEUE_SNAPSHOT_FIELDS = (
    'language_fallback_policy', 'language_wait_seconds',
    'max_wait_before_ai_fallback', 'routing_strategy', 'ai_agent_route',
    'display_name', 'description', 'is_active',
)
HARNESS_AGENT_DOMAIN = '@harness.invalid'


def _queue_snapshot_key(workspace_id) -> str:
    return f'harness:queue_originals:{workspace_id}'


def _snapshot_queue_once(workspace_id, queue, *, created: bool) -> None:
    """Record a queue's pre-harness values the first time a run touches it."""
    import json
    from app.services.redis_service import get_redis_client
    rc = get_redis_client()
    if rc is None:
        return
    key = _queue_snapshot_key(workspace_id)
    if rc.hexists(key, queue.slug):
        return
    original = {'__created__': True} if created else {
        f: getattr(queue, f) for f in _QUEUE_SNAPSHOT_FIELDS
    }
    rc.hset(key, queue.slug, json.dumps(original, default=str))


@harness_bp.route('/configure-queue', methods=['POST'])
@require_internal_auth
def configure_queue():
    """Set queue routing config for a run.

    Policies are expressed in seconds of caller patience, and a scenario that
    cannot change them either waits out production timings on every call or
    tests only the default. With a 60s language wait, for example, the
    caller bot's patience runs out first and the notice it was sent to
    listen for plays to nobody.
    """
    from app import db
    from app.models import Queue
    from app.tenancy import workspace_context

    data = request.get_json(silent=True) or {}
    if 'routing_strategy' in data and data['routing_strategy'] not in Queue.ROUTING_STRATEGIES:
        return jsonify({'error': f'routing_strategy must be one of {list(Queue.ROUTING_STRATEGIES)}'}), 400
    raw_workspace = data.get('workspace_id')
    queue_slug = (data.get('queue_slug') or '').strip()
    if not raw_workspace or not queue_slug:
        return jsonify({'error': 'workspace_id and queue_slug are required'}), 400

    workspace_id = raw_workspace
    if not isinstance(raw_workspace, int) and not str(raw_workspace).isdigit():
        from app.hosted import hooks
        workspace_id = hooks.resolve_workspace_id(str(raw_workspace))
        if workspace_id is None:
            return jsonify({'error': f'unknown workspace {raw_workspace!r}'}), 404
    else:
        workspace_id = int(raw_workspace)

    with workspace_context(None):
        queue = Queue.query.filter_by(
            slug=queue_slug, workspace_id=workspace_id,
        ).first()
        if queue is None:
            if not data.get('create'):
                return jsonify({'error': f"queue '{queue_slug}' not found"}), 404
            # A scenario may need a queue that no template has (a queue
            # created in the UI, for instance). Same shape as
            # POST /api/admin/queues, including the generic-specialist default.
            queue = Queue(
                slug=queue_slug,
                workspace_id=workspace_id,
                display_name=data.get('display_name') or queue_slug.title(),
                description=data.get('description'),
                routing_strategy=data.get('routing_strategy', 'round_robin'),
                ai_agent_route=data.get('ai_agent_route') or '/specialist',
                is_active=True,
            )
            db.session.add(queue)
            db.session.flush()
            _snapshot_queue_once(workspace_id, queue, created=True)
        else:
            _snapshot_queue_once(workspace_id, queue, created=False)
            if data.get('create') and not queue.is_active:
                # Created by an earlier run and switched off by its reset.
                queue.is_active = True

        for field in ('language_fallback_policy', 'language_wait_seconds',
                      'max_wait_before_ai_fallback', 'routing_strategy',
                      'ai_agent_route', 'display_name', 'description'):
            if field in data:
                setattr(queue, field, data[field])
        db.session.commit()
        logger.info(
            "configure-queue: '%s' policy=%s wait=%ss cap=%ss",
            queue_slug, queue.language_fallback_policy,
            queue.language_wait_seconds, queue.max_wait_before_ai_fallback,
        )
        return jsonify(queue.to_dict())


@harness_bp.route('/seed-agent', methods=['POST'])
@require_internal_auth
def seed_agent():
    """Put a human agent in a queue, available, with declared languages.

    This gives the caller a person to reach. Nothing here needs a browser:
    availability is a Redis status and queue membership is a
    QueueAgentAssignment row, and the agent desktop is just one client of
    the same two operations. What still needs a browser is the agent's
    audio (a WebRTC leg) and anything drawn on their screen, but routing
    decisions, the language fallback and every announcement the caller
    hears happen before an agent leg exists.

    Body:
        workspace_id: the run's demo workspace (from /api/demo/start)
        queue_slug:   queue to activate them on
        languages:    BCP-47 codes they speak, e.g. ["en-US"]
        name:         optional label, defaults to 'harness-agent'
        status:       optional, defaults to 'available'
    """
    from app import db
    from app.models import Queue, QueueAgentAssignment, User
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client
    from app.tenancy import workspace_context

    data = request.get_json(silent=True) or {}
    raw_workspace = data.get('workspace_id')
    queue_slug = (data.get('queue_slug') or '').strip()
    if not raw_workspace or not queue_slug:
        return jsonify({'error': 'workspace_id and queue_slug are required'}), 400

    # /api/demo/start returns the workspace's public id (a uuid), not the
    # integer primary key, and the runner passes through whatever it was
    # given, so accept either.
    workspace_id = raw_workspace
    if not isinstance(raw_workspace, int) and not str(raw_workspace).isdigit():
        from app.hosted import hooks
        workspace_id = hooks.resolve_workspace_id(str(raw_workspace))
        if workspace_id is None:
            return jsonify({
                'error': f'unknown workspace {raw_workspace!r}',
            }), 404
    else:
        workspace_id = int(raw_workspace)

    languages = data.get('languages') or ['en-US']
    name = (data.get('name') or 'harness-agent').strip()
    status = (data.get('status') or 'available').strip()
    email = f"{name}@harness.invalid"

    with workspace_context(None):
        queue = Queue.query.filter_by(
            slug=queue_slug, workspace_id=workspace_id,
        ).first()
        if queue is None:
            return jsonify({
                'error': f"queue '{queue_slug}' not found in workspace {workspace_id}",
            }), 404

        agent = User.query.filter_by(
            email=email, workspace_id=workspace_id,
        ).first()
        if agent is None:
            agent = User(email=email, name=name, workspace_id=workspace_id,
                         role='agent', is_active=True)
            agent.set_password('harness-not-a-login')
            db.session.add(agent)
        agent.languages = languages
        # Immediate dispatch skips any selected agent without an address, so
        # an agent seeded without one would look available and never be
        # assigned, and the scenario would silently test nothing.
        agent.signalwire_address = agent.signalwire_address or f"/private/{name}"
        db.session.commit()

        assignment = QueueAgentAssignment.query.filter_by(
            queue_id=queue.id, user_id=agent.id,
        ).first()
        if assignment is None:
            assignment = QueueAgentAssignment(queue_id=queue.id, user_id=agent.id)
            db.session.add(assignment)
        assignment.is_activated = True
        assignment.skill_level = data.get('skill_level', 5)
        db.session.commit()

        qs = QueueService(get_redis_client(), workspace_id=workspace_id)
        # Rehydrate explicitly. set_agent_status only rebuilds the activation
        # sets on a transition into available (status == 'available' and
        # previous != 'available'), so seeding a second queue for an agent
        # who is already available would leave the assignment row without
        # its Redis set, and a caller routed to that queue would find no
        # candidates.
        qs._rehydrate_queue_activations(str(agent.id))
        # No browser holds this agent (answer-as-agent dials for them), so
        # routing must not take them for a closed tab (agent_sockets).
        from app.services.agent_sockets import mark_synthetic
        mark_synthetic(agent.id)
        qs.set_agent_status(str(agent.id), status)
        qs._rehydrate_queue_activations(str(agent.id))

        logger.info(
            "seed-agent: %s (id=%s) languages=%s activated on '%s' status=%s",
            email, agent.id, languages, queue_slug, status,
        )
        return jsonify({
            'agent_id': agent.id,
            'email': email,
            'languages': languages,
            'queue_slug': queue_slug,
            'status': status,
            'available_agents': qs.get_available_agents(queue_slug),
        })


@harness_bp.route('/reset-run-state', methods=['POST'])
@require_internal_auth
def reset_run_state():
    """Give a run in a shared workspace the clean slate a fresh one would have.

    Hosted mode hands every run its own workspace, so nothing leaks between
    runs. A clone-and-own install has one workspace, and without this each run
    inherits the last one's state: its seeded agents stay available and take
    the next dispatch, the test caller arrives as a returning caller with
    history, its pending callbacks wait for the next agent, and any queue a
    scenario configured or created stays in force.

    The scope is deliberately narrow, only what the harness itself made or
    the dedicated test number touched:
      - agents whose email ends in @harness.invalid: offline, queue
        activations off;
      - non-terminal calls from the test number or assigned to a harness
        agent: ended (end_reason 'harness_reset') and removed from Redis
        queues;
      - the test number's contact: detached (its phone becomes an archive
        marker, history kept for inspection) so the next call is a stranger;
      - open callbacks for the test number, claimed or not: closed
        (outcome 'harness_reset');
      - queues changed through /configure-queue: restored from the snapshot
        taken before the first change; queues a run created: switched off.

    Body: {"workspace_id": 1, "caller_number": "+15550001111"}
    """
    import json
    import time
    from datetime import datetime
    from app import db
    from app.models import Call, Contact, Queue, QueueAgentAssignment, User
    from app.models.callback import Callback
    from app.services.queue_service import QueueService
    from app.services.redis_service import get_redis_client
    from app.tenancy import workspace_context

    data = request.get_json(silent=True) or {}
    raw_workspace = data.get('workspace_id')
    caller = (data.get('caller_number') or '').strip()
    if not raw_workspace or not caller:
        return jsonify({'error': 'workspace_id and caller_number are required'}), 400
    if not (isinstance(raw_workspace, int) or str(raw_workspace).isdigit()):
        from app.hosted import hooks
        workspace_id = hooks.resolve_workspace_id(str(raw_workspace))
        if workspace_id is None:
            return jsonify({'error': f'unknown workspace {raw_workspace!r}'}), 404
    else:
        workspace_id = int(raw_workspace)
    spellings = list({caller, caller if caller.startswith('+') else '+' + caller, caller.lstrip('+')})

    rc = get_redis_client()
    qs = QueueService(rc, workspace_id=workspace_id) if rc is not None else None
    summary = {'agents_retired': 0, 'calls_ended': 0, 'contacts_detached': 0,
               'callbacks_closed': 0, 'queues_restored': 0, 'queues_deactivated': 0}

    with workspace_context(None):
        agents = User.query.filter(
            User.workspace_id == workspace_id,
            User.email.like(f'%{HARNESS_AGENT_DOMAIN}'),
        ).all()
        agent_ids = [a.id for a in agents]
        if agent_ids:
            QueueAgentAssignment.query.filter(
                QueueAgentAssignment.user_id.in_(agent_ids),
            ).update({'is_activated': False}, synchronize_session=False)
        for a in agents:
            if qs is not None:
                qs.set_agent_status(str(a.id), 'offline')
            summary['agents_retired'] += 1

        live = Call.query.filter(
            Call.workspace_id == workspace_id,
            ~Call.status.in_(Call.TERMINAL_STATUSES),
            db.or_(Call.from_number.in_(spellings),
                   Call.assigned_agent_id.in_(agent_ids or [-1])),
        ).all()
        for call in live:
            call.update_status('ended', end_reason='harness_reset')
            if qs is not None and call.signalwire_call_sid:
                qs.remove_call_from_all_queues(call.signalwire_call_sid)
            summary['calls_ended'] += 1

        contacts = Contact.query.filter(
            Contact.workspace_id == workspace_id, Contact.phone.in_(spellings),
        ).all()
        contact_ids = [c.id for c in contacts]
        now = datetime.utcnow()
        # Every open callback for the test caller, claimed or not: a callback
        # an agent (usually a harness agent) claimed and never completed is
        # just as able to surface in the next run.
        pending = Callback.query.filter(
            Callback.workspace_id == workspace_id,
            Callback.completed_at.is_(None),
            db.or_(Callback.phone_number.in_(spellings),
                   Callback.contact_id.in_(contact_ids or [-1])),
        ).all()
        for cb in pending:
            cb.completed_at = now
            cb.outcome = 'harness_reset'
            summary['callbacks_closed'] += 1
        for c in contacts:
            # <= 20 chars (the column), unique, never dialable.
            c.phone = f'arch{c.id}-{int(time.time()) % 10**8}'[:20]
            summary['contacts_detached'] += 1

        if rc is not None:
            key = _queue_snapshot_key(workspace_id)
            for slug, raw in (rc.hgetall(key) or {}).items():
                slug = slug.decode() if isinstance(slug, bytes) else slug
                raw = raw.decode() if isinstance(raw, bytes) else raw
                queue = Queue.query.filter_by(slug=slug, workspace_id=workspace_id).first()
                if queue is None:
                    continue
                original = json.loads(raw)
                if original.get('__created__'):
                    queue.is_active = False
                    summary['queues_deactivated'] += 1
                    continue
                for field, value in original.items():
                    if field in _QUEUE_SNAPSHOT_FIELDS:
                        setattr(queue, field, value)
                summary['queues_restored'] += 1
            rc.delete(key)

        db.session.commit()

    logger.info('reset-run-state: workspace %s %s', workspace_id, summary)
    return jsonify({'ok': True, 'workspace_id': workspace_id, **summary})


@harness_bp.route('/seed-contact', methods=['POST'])
@require_internal_auth
def seed_contact():
    """Give the caller a known language before the call is placed.

    A Spanish-speaking scenario (sofia) needs a caller triage can
    understand. A first-time Spanish caller is transcribed with en-US ASR
    and the platform has no auto-detect, so the words arrive mangled
    ("persona por favor" becomes "persona for Favor") and the call fails
    before the language-fallback chain it is testing begins.
    Contact.preferred_language makes the call open in that language, which
    is what the product does for a caller it has met before.

    Body:
        workspace_id:       run's demo workspace (public uuid or integer pk)
        phone:              caller number to seed
        preferred_language: BCP-47 code, e.g. 'es-ES'
        first_name:         optional
    """
    from app import db
    from app.models import Contact
    from app.tenancy import workspace_context

    data = request.get_json(silent=True) or {}
    raw_workspace = data.get('workspace_id')
    phone = (data.get('phone') or '').strip()
    language = (data.get('preferred_language') or '').strip()
    if not raw_workspace or not phone:
        return jsonify({'error': 'workspace_id and phone are required'}), 400

    workspace_id = raw_workspace
    if not isinstance(raw_workspace, int) and not str(raw_workspace).isdigit():
        from app.hosted import hooks
        workspace_id = hooks.resolve_workspace_id(str(raw_workspace))
        if workspace_id is None:
            return jsonify({'error': f'unknown workspace {raw_workspace!r}'}), 404
    else:
        workspace_id = int(raw_workspace)

    normalised = phone if phone.startswith('+') else '+' + phone.lstrip('+')
    with workspace_context(None):
        contact = Contact.query.filter(
            Contact.workspace_id == workspace_id,
            Contact.phone.in_([phone, normalised]),
        ).first()
        if contact is None:
            contact = Contact(workspace_id=workspace_id, phone=normalised)
            db.session.add(contact)
        if language:
            contact.preferred_language = language
        if data.get('first_name'):
            contact.first_name = data['first_name']
        db.session.commit()
        logger.info(
            'seed-contact: %s language=%s in workspace %s',
            normalised, language or '(unchanged)', workspace_id,
        )
        return jsonify({
            'contact_id': contact.id,
            'phone': contact.phone,
            'preferred_language': contact.preferred_language,
            'first_name': contact.first_name,
        })


@harness_bp.route('/call-report', methods=['GET'])
@require_internal_auth
def call_report():
    """Ground truth for one test call: Call row, transcript and contact.

    Query params:
        phone: the bot's caller number (E.164-ish; normalized here)
        since: ISO timestamp. Only calls created after it count, so two
               missions in one run can't read each other's call.

    Platform-scoped on purpose: the harness must find the call in whichever
    demo workspace the pairing landed it. Like /api/internal/*, the route
    needs internal auth, and it exists only where the harness is enabled.
    """
    from app.models import Call, Contact
    from app.models.transcription import Transcription
    from app.tenancy import workspace_context
    from app import db

    phone = (request.args.get('phone') or '').strip()
    norm = Contact.normalize_phone(phone)
    if not norm:
        return jsonify({'error': 'phone query param is required'}), 400
    since = None
    raw_since = (request.args.get('since') or '').strip()
    if raw_since:
        try:
            since = datetime.fromisoformat(raw_since.replace('Z', '+00:00'))
            since = since.replace(tzinfo=None)  # DB stores naive UTC
        except ValueError:
            return jsonify({'error': 'since must be ISO-8601'}), 400

    with workspace_context(None):
        query = Call.query.filter(Call.from_number.in_([phone, norm]))
        if since is not None:
            query = query.filter(Call.created_at > since)
        # The earliest call after `since`, not the latest: the runner passes
        # the dial moment as `since`, and with other calls from the same
        # number in flight the newest row can belong to someone else's call.
        #
        # More precisely, the earliest one the bot spoke on. A dial can reach
        # our number twice a few seconds apart, and the first leg then has
        # nobody on it (the AI greets silence and the watchdog closes it).
        # Until the bot has said anything, the earliest call stands.
        calls = query.order_by(Call.created_at.asc()).limit(5).all()
        if not calls:
            return jsonify({'found': False}), 404
        spoke = {
            call_id for (call_id,) in db.session.query(Transcription.call_id)
            .filter(Transcription.call_id.in_([c.id for c in calls]),
                    Transcription.speaker == 'caller')
            .distinct()
        }
        call = next((c for c in calls if c.id in spoke), calls[0])

        rows = (
            db.session.query(Transcription)
            .filter_by(call_id=call.id)
            .order_by(Transcription.sequence_number.asc(), Transcription.id.asc())
            .all()
        )
        contact = (
            db.session.get(Contact, call.contact_id) if call.contact_id else None
        )

        report = {
            'found': True,
            'call': {
                'id': call.id,
                'sid': call.signalwire_call_sid,
                'workspace_id': call.workspace_id,
                'contact_id': call.contact_id,
                'direction': call.direction,
                'handler_type': call.handler_type,
                'ai_agent_name': call.ai_agent_name,
                'status': call.status,
                'end_reason': call.end_reason,
                'queue_id': call.queue_id,
                'caller_language': call.caller_language,
                # The language-fallback decision. Without it here, an
                # assertion on it resolves to None and reads as a product
                # failure when it is really a harness gap.
                'needs_translation': call.needs_translation,
                'assigned_agent_id': call.assigned_agent_id,
                'duration': call.duration,
                'summary': call.summary,
                'disposition_code': call.disposition_code,
                'agent_notes': call.agent_notes,
                'ai_context': call.ai_context_dict,
                'created_at': call.created_at.isoformat() if call.created_at else None,
                'ended_at': call.ended_at.isoformat() if call.ended_at else None,
            },
            'transcript': [
                {
                    'sequence': r.sequence_number,
                    'speaker': r.speaker,
                    'text': r.transcript,
                    'is_final': r.is_final,
                }
                for r in rows
            ],
            'contact': None,
        }

        # AI tool invocations, as persisted for Call Detail. This is the only
        # ground truth for them that outlives the call: they are broadcast on
        # the live Event Stream, but the always-on producer (/post-prompt
        # swaig_log) fires as the AI session ends, so on an AI-only call the
        # panel is already gone. A scenario asserting on these is asserting
        # exactly what a human would see after hanging up.
        from app.models import WebhookEvent
        tool_events = (
            WebhookEvent.query
            .filter_by(call_id=call.id, event_type='ai_tool_call')
            .order_by(WebhookEvent.created_at.asc())
            .all()
        )
        report['tool_calls'] = [
            {
                'function_name': (e.payload or {}).get('function_name'),
                'arguments': (e.payload or {}).get('arguments') or {},
                'source': (e.payload or {}).get('source'),
                'ai_session_id': (e.payload or {}).get('ai_session_id'),
                'response_excerpt': (e.payload or {}).get('response_excerpt'),
                'at': e.created_at.isoformat() if e.created_at else None,
            }
            for e in tool_events
            if isinstance(e.payload, dict)
        ]
        # Joined for the harness's string ops (contains/contains_any), since
        # the assertion vocabulary has no list-membership operator. Name,
        # arguments and result go in one assertable string: from the tool
        # name alone a scenario cannot tell "looked up the product the caller
        # asked about and was told we don't sell it" from "looked up
        # something else", which is the point of asserting on a catalog
        # lookup.
        report['tool_calls_text'] = ' | '.join(
            '{}({}) -> {}'.format(
                t['function_name'] or '',
                json.dumps(t['arguments'], sort_keys=True),
                t['response_excerpt'] or '',
            )
            for t in report['tool_calls']
        )
        # Which AI sessions rendered for this call, in order, as reported by
        # each agent's own register-ai-leg. This is the receiving side's
        # record: a transfer whose target never rendered leaves no entry.
        session_events = (
            WebhookEvent.query
            .filter_by(call_id=call.id, event_type='ai_session')
            .order_by(WebhookEvent.created_at.asc(), WebhookEvent.id.asc())
            .all()
        )
        report['ai_sessions'] = [
            (e.payload or {}).get('agent_name') for e in session_events
            if isinstance(e.payload, dict) and (e.payload or {}).get('agent_name')
        ]
        report['ai_sessions_text'] = ' > '.join(report['ai_sessions'])
        report['final_ai_agent'] = report['ai_sessions'][-1] if report['ai_sessions'] else None

        # Where each transfer tool actually sent the caller, in order. Tool
        # names cannot tell a transfer_to_human that fell through to the
        # assistant from one that queued the caller, and escalate_to_human
        # sets Call.queue_id too. Rows come from POST /api/internal/
        # transfer-decision, which every transfer tool calls as it resolves.
        transfer_events = (
            WebhookEvent.query
            .filter_by(call_id=call.id, event_type='ai_transfer')
            .all()
        )
        # Decision order, not arrival order: the agents number each decision
        # (payload.seq) and a delayed POST must not reorder the journey.
        transfer_events.sort(key=lambda e: (
            ((e.payload or {}).get('seq') if isinstance(e.payload, dict) and isinstance((e.payload or {}).get('seq'), int) else 10**9),
            e.created_at or datetime.min, e.id,
        ))
        report['transfers'] = [
            {
                'tool': (e.payload or {}).get('tool'),
                'target': (e.payload or {}).get('target'),
                'department': (e.payload or {}).get('department'),
                'source_agent': (e.payload or {}).get('source_agent'),
                'evidence': (e.payload or {}).get('evidence'),
                'fell_through': bool((e.payload or {}).get('fell_through')),
                'caller_turn': (e.payload or {}).get('caller_turn'),
                'seq': (e.payload or {}).get('seq'),
                'at': e.created_at.isoformat() if e.created_at else None,
            }
            for e in transfer_events
            if isinstance(e.payload, dict)
        ]
        # "tool->target:department" hops joined with " > ", for contains ops.
        report['transfer_targets'] = ' > '.join(
            '{}->{}:{}'.format(t['tool'] or '', t['target'] or '', t['department'] or '')
            for t in report['transfers']
        )
        report['first_transfer_target'] = (
            report['transfers'][0]['target'] if report['transfers'] else None
        )
        report['final_transfer_target'] = (
            report['transfers'][-1]['target'] if report['transfers'] else None
        )
        # The document the caller would receive on joining, rendered from the
        # live Call row. Otherwise "was the caller told X?" is only answerable
        # through the caller bot, and the bot reliably hangs up before
        # caller-side SWML audio plays (a translation notice, for example).
        # What the product serves is the real subject of that assertion;
        # whether a synthetic caller waited for it is a property of the
        # harness.
        try:
            if call.conference_name:
                from app.services.queue_dispatch import _join_conference_swml
                from app.utils.url_utils import get_base_url
                doc = _join_conference_swml(call, get_base_url())
                spoken = []

                def _collect(node):
                    if isinstance(node, dict):
                        for key, value in node.items():
                            if key == 'play':
                                items = value if isinstance(value, list) else [value]
                                for item in items:
                                    url = (item.get('url') if isinstance(item, dict)
                                           else item)
                                    if isinstance(url, str) and url.startswith('say:'):
                                        spoken.append(url[4:])
                            else:
                                _collect(value)
                    elif isinstance(node, list):
                        for item in node:
                            _collect(item)

                _collect(doc)
                report['join_document_text'] = ' '.join(spoken)
        except Exception as exc:  # never let a probe break the report
            report['join_document_error'] = str(exc)[:200]

        report['tool_call_names'] = ','.join(
            t['function_name'] or '' for t in report['tool_calls']
        )
        # One Call row spans several AI sessions: triage hands off to a
        # specialist, and each fires its own post_prompt. A bare "any tool
        # persisted" check can be satisfied by the early triage session
        # alone, which says nothing about whether the final session's
        # backfill landed (the final session's post_prompt is the one that
        # races the panel teardown). Counting distinct sessions lets a
        # scenario tell those apart.
        sessions = []
        for t in report['tool_calls']:
            sid = t['ai_session_id']
            if sid and sid not in sessions:
                sessions.append(sid)
        report['tool_call_sessions'] = sessions
        report['tool_call_session_count'] = len(sessions)
        # Names from the last session that persisted anything. Read it with
        # tool_call_session_count: on its own it cannot prove the terminal
        # session persisted (if that session wrote nothing, this reports the
        # previous one instead), and the count exposes the difference.
        last_session = sessions[-1] if sessions else None
        report['tool_call_last_session_names'] = ','.join(
            t['function_name'] or '' for t in report['tool_calls']
            if last_session and t['ai_session_id'] == last_session
        )
        if contact is not None:
            # Queue-scenario ground truth: the durable promise minted by a
            # hold timeout (or an explicit callback request) for this caller.
            from app.models.callback import Callback
            pending_cb = Callback.find_pending_for_contact(contact.id)
            report['pending_callback'] = (
                {
                    'reason': pending_cb.reason,
                    'status': pending_cb.status,
                    'scheduled_for': (
                        pending_cb.scheduled_for.isoformat()
                        if pending_cb.scheduled_for else None
                    ),
                    'requested_at': (
                        pending_cb.requested_at.isoformat()
                        if pending_cb.requested_at else None
                    ),
                }
                if pending_cb is not None else None
            )
            report['callback_count'] = (
                db.session.query(Callback)
                .filter_by(contact_id=contact.id)
                .count()
            )
            report['contact'] = {
                'id': contact.id,
                'phone': contact.phone,
                'first_name': contact.first_name,
                'last_name': contact.last_name,
                'display_name': contact.display_name,
                'computed_display_name': contact.computed_display_name,
                'total_calls': contact.total_calls,
                'preferred_language': contact.preferred_language,
                'interaction_digest': contact.interaction_digest_list,
                'last_interaction_at': (
                    contact.last_interaction_at.isoformat()
                    if contact.last_interaction_at else None
                ),
            }
    return jsonify(report)


# Statuses in which a dispatched call is worth answering. Mirrors
# call_control.ACTIVE_AGENT_CALL_STATUSES plus 'connecting', which is where a
# push-dispatched call sits between selection and the caller's next hold cycle.
_ANSWERABLE_STATUSES = ('assigned', 'connecting', 'active', 'answered', 'on_hold')


@harness_bp.route('/answer-as-agent', methods=['POST'])
@require_internal_auth
def answer_as_agent():
    """Put a synthetic agent on a dispatched call, with no browser or WebRTC.

    The agent desktop's audio leg is not special. It is whatever executes the
    SWML that ``/api/conferences/agent-conference`` serves for a
    ``conference_join`` token, and that document is just::

        ["answer", {"join_conference": {"name": <conf>, ...}}]

    Nothing in it is browser-shaped, so a synthetic agent is the same two
    steps the real desktop takes:

      1. ``POST /api/conferences/prepare-join``  as the agent, with a real JWT
      2. a leg that runs ``/api/conferences/agent-conference?token=<token>``

    Step 1 goes over HTTP to this same backend instead of re-implementing the
    token mint, so that endpoint's own authorization runs, including the
    pinning that ignores a body-supplied ``agent_id``. Re-implementing it
    here would test the harness rather than the product.

    Step 2 is where the desktop and this leg differ. The desktop dials
    ``<AGENT_CONFERENCE_RESOURCE>?token=<token>`` with the browser SDK, and
    the token arrives in the fetch's ``to``. A REST dial to that same Fabric
    address reaches the resource through an internal SIP hop that drops the
    query string: the fetch's ``to`` is ``sip:steer@<internal host>`` with no
    token in it, so the document served is a refusal and a hangup, and the
    agent never joins. So this leg fetches the document itself, with the
    token in its own ``url``, and the far end of the dial is ``to_script``,
    an inline document that answers and stays silent. The document and the
    endpoint that serves it are the desktop's; only the route the token
    takes to them differs.

    The leg joins silent: its origin is a PSTN number with no media source.
    That still covers the conference bridge, assignment state,
    return-to-queue, backup/escalate, the supervisor shapes and wrap-up.
    Giving the synthetic agent a voice is a separate job;
    ``/api/conferences/ai/<name>/join`` joins a talking AI into a conference
    and is the route for that.

    ``join_conference.end_on_exit`` is true: when this leg hangs up, the
    conference ends, so teardown order matters in a scenario.

    Body:
        workspace_id: the run's demo workspace (public uuid or integer pk)
        name:         harness agent label, as passed to /seed-agent
        wait_seconds: how long to wait for a dispatch (default 90, cap 100,
                      because gunicorn's request timeout is 120)
        call_sid:     optional; answer this specific call rather than
                      whichever one is currently assigned
    """
    import os
    import time

    import requests as _requests

    from app import db
    from app.models import Call, User
    from app.tenancy import workspace_context
    from app.utils.jwt_utils import generate_tokens

    data = request.get_json(silent=True) or {}
    raw_workspace = data.get('workspace_id')
    if not raw_workspace:
        return jsonify({'error': 'workspace_id is required'}), 400

    # Same dual-shape acceptance as /seed-agent: /api/demo/start hands the
    # runner a public uuid, not the integer pk.
    workspace_id = raw_workspace
    if not isinstance(raw_workspace, int) and not str(raw_workspace).isdigit():
        from app.hosted import hooks
        workspace_id = hooks.resolve_workspace_id(str(raw_workspace))
        if workspace_id is None:
            return jsonify({'error': f'unknown workspace {raw_workspace!r}'}), 404
    else:
        workspace_id = int(raw_workspace)

    name = (data.get('name') or 'harness-agent').strip()
    email = (data.get('email') or f'{name}@harness.invalid').strip()
    # This endpoint mints a JWT, which is a real credential, so only for an
    # agent the harness itself created and never for an operator's account,
    # whatever the body asks for.
    if not email.endswith('@harness.invalid'):
        return jsonify({
            'error': 'refusing to mint a token for a non-harness user',
        }), 403

    try:
        wait_seconds = min(int(data.get('wait_seconds') or 90), 100)
    except (TypeError, ValueError):
        wait_seconds = 90
    want_sid = (data.get('call_sid') or '').strip() or None

    with workspace_context(None):
        agent = User.query.filter_by(
            email=email, workspace_id=workspace_id,
        ).first()
        if agent is None:
            return jsonify({
                'error': f'no harness agent {email!r} in workspace {workspace_id}',
            }), 404

        agent_id = agent.id
        workspace = agent.workspace
        extra_claims = (
            {'wsid': workspace.public_id} if workspace is not None else None
        )

        # Wait for the dispatch. A push-dispatched caller is only assigned when
        # their hold cycle comes round, so this can take tens of seconds;
        # polling here keeps that wait off the runner.
        deadline = time.time() + wait_seconds
        call = None
        while True:
            db.session.expire_all()
            query = Call.query.filter(
                Call.assigned_agent_id == agent_id,
                Call.conference_name.isnot(None),
                Call.status.in_(_ANSWERABLE_STATUSES),
            )
            if want_sid:
                query = query.filter(Call.signalwire_call_sid == want_sid)
            call = query.order_by(Call.id.desc()).first()
            if call is not None or time.time() >= deadline:
                break
            time.sleep(2)

        if call is None:
            # 200, not an error: "nobody was dispatched to me" is a result a
            # scenario may want to assert on, not a harness malfunction.
            return jsonify({
                'answered': False,
                'reason': f'no call dispatched to this agent within {wait_seconds}s',
                'agent_id': agent_id,
            })

        conference_name = call.conference_name
        call_db_id = call.id
        call_sid = call.signalwire_call_sid
        tokens = generate_tokens(agent_id, extra_claims=extra_claims)

    base = os.getenv('BACKEND_INTERNAL_URL', 'http://localhost:5000')

    try:
        prepared = _requests.post(
            f'{base}/api/conferences/prepare-join',
            timeout=20,
            headers={'Authorization': f"Bearer {tokens['access_token']}"},
            json={'conference_name': conference_name, 'call_id': str(call_db_id)},
        )
    except _requests.RequestException as exc:
        return jsonify({'answered': False,
                        'reason': f'prepare-join unreachable: {exc}'}), 502
    if prepared.status_code >= 300:
        return jsonify({
            'answered': False,
            'reason': f'prepare-join HTTP {prepared.status_code}: '
                      f'{prepared.text[:200]}',
        }), 502

    token = (prepared.json() or {}).get('token')
    if not token:
        return jsonify({'answered': False,
                        'reason': 'prepare-join returned no token'}), 502

    space = os.getenv('SIGNALWIRE_SPACE')
    project = os.getenv('SIGNALWIRE_PROJECT_ID')
    api_token = os.getenv('SIGNALWIRE_API_TOKEN')
    from_number = (os.getenv('SIGNALWIRE_FROM_NUMBER')
                   or os.getenv('SIGNALWIRE_PHONE_NUMBER'))
    if not all([space, project, api_token, from_number]):
        return jsonify({
            'answered': False,
            'reason': 'SignalWire credentials or from-number not configured',
        }), 500

    # This leg runs the agent's join document once the far end answers, so it
    # is the conference member: the leg id the dial returns is the one the
    # participant events name, and ending it is the agent hanging up. The far
    # end only has to answer and stay up; it ends when this leg does.
    from app.utils.url_utils import get_base_url
    join_url = f'{get_base_url()}/api/conferences/agent-conference?token={token}'
    far_end = {'version': '1.0.0', 'sections': {'main': [
        'answer',
        {'play': {'url': 'silence:3600'}},
    ]}}

    try:
        dialed = _requests.post(
            f'https://{space}/api/calling/calls',
            auth=(project, api_token), timeout=30,
            json={'command': 'dial', 'params': {
                'from': from_number,
                'url': join_url,
                'to_script': far_end,
            }},
        )
    except _requests.RequestException as exc:
        return jsonify({'answered': False,
                        'reason': f'dial failed: {exc}'}), 502
    if dialed.status_code >= 300:
        return jsonify({
            'answered': False,
            'reason': f'dial HTTP {dialed.status_code}: {dialed.text[:200]}',
        }), 502

    body = dialed.json() if dialed.content else {}
    leg_id = body.get('id') or body.get('call_id')
    logger.info(
        'answer-as-agent: agent %s dialled into conference %s as leg %s',
        agent_id, conference_name, leg_id,
    )
    return jsonify({
        'answered': True,
        'agent_id': agent_id,
        'agent_leg_id': leg_id,
        'call_sid': call_sid,
        'call_db_id': call_db_id,
        'conference_name': conference_name,
    })

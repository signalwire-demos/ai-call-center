from flask import request, jsonify, g
from app import db
from app.utils.errors import safe_error
from app.api import admin_bp
from app.models import Call, Transcription, User, WebhookEvent
from app.models.system_config import SystemConfig
from app.models.document import DocumentCollection, Document, AgentCollectionAssignment
from app.models.queue import Queue, QueueAgentAssignment
from app.models.user import ADMIN_SURFACE_ROLES
from app.utils.decorators import authenticate_request, require_auth, require_full_admin, require_role
from app.utils.rate_limit import rate_limit
from app.utils.url_utils import get_base_url
from app.services import signalwire_client as sw_client

# Roles an admin is allowed to assign via the User Management UI.
# ``visitor`` is deliberately absent: only hosted-demo provisioning mints it,
# so it can neither be handed out nor escalated away from here (and the
# routes that write this field are @require_full_admin anyway).
VALID_USER_ROLES = ('admin', 'supervisor', 'agent')


def _require_platform_admin():
    """403 body for workspace-bound admins on platform-resource endpoints:
    phone-number routing, fabric webhook sync, demo stats and subscriber
    provisioning act on install-wide SignalWire state that no single tenant
    may touch. Platform admins (workspace NULL: the operator, and every
    clone-and-own admin) pass. Returns None to allow.
    """
    if getattr(request.current_user, 'workspace_id', None) is None:
        return None
    return (
        {
            'error': 'This is a platform-level operation not available inside a workspace.',
            'code': 'platform_only',
        },
        403,
    )


@admin_bp.before_request
def _enforce_admin_role():
    """Admit only the admin surface's roles on every /api/admin/* route.

    Stands in for per-route @require_auth and populates request.current_user
    for the handlers.

    ADMIN_SURFACE_ROLES includes the hosted-demo ``visitor`` role, an
    anonymous member of the public scoped only by the tenancy data filter,
    which does nothing about side-effecting endpoints. So the routes a
    visitor must not perform carry ``@require_full_admin`` as well. The gate
    here stays coarse on purpose: a role that isn't on the admin surface at
    all (supervisor, agent) never sees these paths.
    """
    # Workspace admins (hosted visitors) get every admin query scoped to
    # their workspace; platform admins (workspace NULL) stay unscoped.
    user, refusal = authenticate_request()
    if refusal:
        return refusal

    if user.role not in ADMIN_SURFACE_ROLES:
        # Not on the admin surface: no user on the request, no scope.
        request.current_user = None
        g.workspace_id = None
        return jsonify({
            'error': 'Admin role required',
            'current_role': user.role,
        }), 403
import logging
import re

logger = logging.getLogger(__name__)


# =============================================================================
# Fabric Webhook Sync
# =============================================================================

@admin_bp.route('/fabric/sync-webhooks', methods=['POST'])
@require_auth
def sync_fabric_webhooks():
    """Re-point managed Fabric SWML Webhook resources at the current public URL.

    Runs automatically at backend startup; this endpoint exposes the same
    operation for on-demand triggering (e.g. after a URL change without a
    container recreate).
    """
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]

    from app.services.fabric_lock import FabricLockBusy, fabric_url_mutation
    from app.services.fabric_sync import sync_all
    try:
        with fabric_url_mutation(wait_seconds=20):
            result = sync_all(get_base_url(fresh=True))
    except FabricLockBusy as exc:
        return jsonify({'error': str(exc), 'code': 'fabric_busy'}), 409
    status = 200 if all(
        r.get('ok') or r.get('skipped') for r in result.values()
    ) else 502
    return jsonify(result), status


@admin_bp.route('/deployment/public-url', methods=['GET'])
@require_auth
def get_deployment_public_url():
    """Where SignalWire reaches this stack: the live value and where it comes
    from (runtime config or environment), plus the https tunnel ngrok's local
    API reports, if reachable, as a suggestion."""
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]
    from app.services.deployment_url import public_url_status
    return jsonify(public_url_status(detect=request.args.get('detect', 'true') != 'false'))


@admin_bp.route('/deployment/public-url', methods=['PUT'])
@require_auth
@require_full_admin
def put_deployment_public_url():
    """Set the public URL at runtime. Body: {"url": "https://host",
    "rehost_previous": true}. Validates a bare https origin, stores it in
    SystemConfig (wins over env from now on), re-points everything this app
    manages, and re-hosts whatever else still pointed at the previous host.
    No container recreate needed."""
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]
    from app.services import deployment_url
    from app.services.fabric_lock import FabricLockBusy, FabricLockLost

    body = request.get_json(silent=True) or {}
    try:
        url = deployment_url.normalize_public_origin(body.get('url'))
    except deployment_url.PublicUrlError as exc:
        return jsonify({'error': str(exc), 'code': 'invalid_url'}), 400
    rehost_previous = body.get('rehost_previous', True)
    if not isinstance(rehost_previous, bool):
        return jsonify({'error': 'rehost_previous must be true or false', 'code': 'invalid_rehost_previous'}), 400
    try:
        result = deployment_url.set_public_url(
            url, user_id=getattr(request.current_user, 'id', None),
            rehost_previous=rehost_previous)
    except FabricLockBusy as exc:
        return jsonify({'error': str(exc), 'code': 'fabric_busy'}), 409
    except FabricLockLost as exc:
        return jsonify({'error': str(exc), 'code': 'fabric_lock_lost'}), 409
    return jsonify(result), (200 if result['ok'] else 502)


@admin_bp.route('/deployment/inventory', methods=['GET'])
@require_auth
def get_deployment_inventory():
    """Public-URL status plus what in the SignalWire project still points
    where: managed numbers and whether they are on the current host, other
    hosts still referenced (previous tunnels, other apps), and webhook
    resources this app created under old URLs that nothing uses any more."""
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]
    from app.services import fabric_inventory
    from app.services.deployment_url import _host_of, public_url_status
    status = public_url_status(detect=request.args.get('detect', 'true') != 'false')
    try:
        inventory = fabric_inventory.build_inventory(_host_of(status['url']))
    except Exception as exc:
        return jsonify({**status, 'error': f'Could not inventory SignalWire resources: {exc}',
                        'code': 'inventory_failed'}), 502
    return jsonify({**status, **inventory})


@admin_bp.route('/fabric/prune', methods=['POST'])
@require_auth
@require_full_admin
def prune_fabric_resources():
    """Delete webhook resources this app created under previous public URLs
    that no phone number or Fabric address references. Candidates are
    recomputed server-side on every call; body {"dry_run": true, "ids": [..]}
    (ids optional, narrows the set). dry_run defaults to true."""
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]
    from app.services import fabric_inventory
    from app.services.deployment_url import _host_of
    from app.services.fabric_lock import FabricLockBusy, FabricLockLost, fabric_url_mutation

    body = request.get_json(silent=True) or {}
    dry_run = body.get('dry_run', True)
    ids = body.get('ids')
    if not isinstance(dry_run, bool):
        return jsonify({'error': 'dry_run must be true or false', 'code': 'invalid_dry_run'}), 400
    if ids is not None and not (isinstance(ids, list) and all(isinstance(i, str) for i in ids)):
        return jsonify({'error': 'ids must be a list of resource ids', 'code': 'invalid_ids'}), 400
    try:
        with fabric_url_mutation(wait_seconds=20):
            # "Stale" is judged against the host in force NOW: read it fresh
            # (no process cache) and only once the lock is held, so a URL
            # change on another worker cannot make resources on the new
            # host look stale to this prune.
            try:
                current_host = _host_of(get_base_url(fresh=True))
            except RuntimeError:
                return jsonify({'error': 'PUBLIC_URL is not set; cannot tell which resources are stale',
                                'code': 'no_public_url'}), 400
            result = fabric_inventory.prune_stale_resources(current_host, dry_run=dry_run, ids=ids)
    except (FabricLockBusy, FabricLockLost) as exc:
        return jsonify({'error': str(exc), 'code': 'fabric_busy'}), 409
    except Exception as exc:
        return jsonify({'error': f'Could not inventory SignalWire resources: {exc}',
                        'code': 'inventory_failed'}), 502
    return jsonify(result), (200 if result['ok'] else 502)


@admin_bp.route('/fabric/rehost', methods=['POST'])
@require_auth
@require_full_admin
def rehost_fabric_urls():
    """Swap one public host for another across every URL SignalWire stores
    for this project: phone-number script/status/message URLs and the
    request/fallback/status URLs of swml_webhook + cxml_webhook resources.

    The managed sync (POST /fabric/sync-webhooks) only knows the call
    center's own routes. This is the tool for everything else that shared
    the old tunnel (other apps' numbers, experiments) after a rotation.
    Scheme, embedded credentials, path and query are preserved; only the
    host changes. Nothing is re-signed.

    Body: {"from_host": "old.ngrok-free.app", "to_host": "new.ngrok-free.app",
           "dry_run": true}. dry_run defaults to true and must be sent as
    false to write. URLs in the response are redacted.
    """
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]

    from app.services import fabric_rehost
    from app.services.fabric_lock import FabricLockBusy, fabric_url_mutation

    body = request.get_json(silent=True) or {}
    try:
        from_host = fabric_rehost.normalize_host(body.get('from_host'), name='from_host')
        to_host = fabric_rehost.normalize_host(body.get('to_host'), name='to_host')
    except fabric_rehost.RehostInputError as exc:
        return jsonify({'error': str(exc), 'code': 'invalid_host'}), 400
    dry_run = body.get('dry_run', True)
    if not isinstance(dry_run, bool):
        return jsonify({'error': 'dry_run must be true or false', 'code': 'invalid_dry_run'}), 400
    if from_host == to_host:
        return jsonify({'error': 'from_host and to_host are the same', 'code': 'same_host'}), 400

    try:
        with fabric_url_mutation(wait_seconds=20):
            try:
                changes = fabric_rehost.plan_rehost(from_host, to_host)
            except Exception as exc:
                return jsonify({'error': f'Could not inventory SignalWire resources: {exc}',
                                'code': 'inventory_failed'}), 502
            result = {'ok': True, 'applied': [], 'errors': []}
            if not dry_run and changes:
                result = fabric_rehost.apply_rehost(changes)
    except FabricLockBusy as exc:
        return jsonify({'error': str(exc), 'code': 'fabric_busy'}), 409

    return jsonify({
        'dry_run': dry_run,
        'from_host': from_host,
        'to_host': to_host,
        'change_count': len(changes),
        'changes': fabric_rehost.redacted(changes),
        'applied': result['applied'],
        'errors': result['errors'],
    }), (200 if result['ok'] else 502)


# =============================================================================
# Clear Calls
# =============================================================================

@admin_bp.route('/clear-calls', methods=['POST'])
@require_auth
@require_full_admin
def clear_calls():
    """Delete stale calls (not ended, older than an hour, still in a
    pre-answer state) and their transcriptions.

    Full-admin only: an unattended bulk delete of Call and Transcription rows
    is a maintenance tool, not a demo action, and nothing in the frontend
    calls it. (It is workspace-scoped by the auto-filter, so a visitor could
    only reach their own data, but there's no reason to hand it out.)
    """
    logger.info(f"CLEAR CALLS REQUEST from user: {request.current_user.id}")

    try:
        from datetime import datetime, timedelta
        one_hour_ago = datetime.utcnow() - timedelta(hours=1)

        stale_calls = db.session.query(Call).filter(
            db.and_(
                Call.ended_at.is_(None),
                Call.created_at < one_hour_ago,
                Call.status.in_(['created', 'ringing', 'answered', 'initiated'])
            )
        ).all()

        logger.info(f"Found {len(stale_calls)} stale calls to clean up")

        deleted_transcriptions = 0
        for call in stale_calls:
            transcriptions = Transcription.query.filter_by(call_id=call.id).all()
            for t in transcriptions:
                db.session.delete(t)
                deleted_transcriptions += 1

        deleted_calls = len(stale_calls)
        for call in stale_calls:
            logger.info(f"Deleting stale call: {call.id}, status={call.status}, created_at={call.created_at}")
            db.session.delete(call)

        db.session.commit()

        logger.info(f"Successfully deleted {deleted_calls} calls and {deleted_transcriptions} transcriptions")

        return jsonify({
            'success': True,
            'deleted_calls': deleted_calls,
            'deleted_transcriptions': deleted_transcriptions,
            'message': f'Cleared {deleted_calls} stale calls from database'
        }), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to clear calls: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Failed to clear calls', e, 500)


# =============================================================================
# Agent Routing Config
# =============================================================================

@admin_bp.route('/agent-config', methods=['GET'])
@require_auth
def get_agent_config():
    """Get current agent routing configuration."""
    try:
        config = SystemConfig.get_routing_config()

        # Also fetch available agents from ai_control module
        from app.api.ai_control import AI_AGENTS
        return jsonify({
            'config': config,
            'available_agents': AI_AGENTS,
        }), 200
    except Exception as e:
        logger.error(f"Failed to get agent config: {str(e)}")
        return safe_error('Failed to get agent config', e, 500)


@admin_bp.route('/agent-config', methods=['PUT'])
@require_auth
def update_agent_config():
    """Update agent routing configuration."""
    try:
        data = request.get_json()
        if not data:
            return jsonify({'error': 'No data provided'}), 400

        user_id = request.current_user.id
        updated = []

        for slot in ['initial_handler']:
            if slot in data:
                key = f'route.{slot}'
                SystemConfig.set(key, data[slot], user_id=user_id)
                updated.append(slot)

        return jsonify({
            'success': True,
            'updated': updated,
            'config': SystemConfig.get_routing_config(),
        }), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update agent config: {str(e)}")
        return safe_error('Failed to update agent config', e, 500)


# =============================================================================
# Agent Assist (the AI coach and the Assist rail)
# =============================================================================

@admin_bp.route('/assist-settings', methods=['GET'])
def get_assist_settings():
    """This workspace's Agent Assist settings (see services/assist_settings),
    with the values a workspace that never saved any would get."""
    from app.services.assist_settings import defaults, get_settings, MODES, RAIL_DISPLAYS
    return jsonify({
        'settings': get_settings(),
        'defaults': defaults(),
        'options': {'default_mode': list(MODES), 'rail_display': list(RAIL_DISPLAYS)},
    }), 200


@admin_bp.route('/assist-settings', methods=['PUT'])
def update_assist_settings():
    """Save Agent Assist settings. Only the fields sent change; nothing is
    saved when any field is invalid."""
    from app.models.user import FULL_ADMIN_ROLES
    from app.services.assist_settings import get_settings, update_settings
    data = request.get_json(silent=True) or {}
    # The model decides what the coach costs per minute: a hosted visitor
    # keeps the deployment's choice.
    if ('model' in data and request.current_user.role not in FULL_ADMIN_ROLES
            and data['model'] != get_settings()['model']):
        return jsonify({'error': 'Only an admin can change the coach model.'}), 403
    try:
        settings, errors = update_settings(data, user_id=request.current_user.id)
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update assist settings: {e}")
        return jsonify({'error': 'Failed to save the Agent Assist settings'}), 500
    if errors:
        return jsonify({'error': '; '.join(errors), 'errors': errors}), 400
    return jsonify({'success': True, 'settings': settings}), 200


# -----------------------------------------------------------------------------
# Sidecars: versions of Assist an admin sets up (scope, tools), picked per queue
# -----------------------------------------------------------------------------

def _sidecar_queues():
    from app.models import Queue
    from app.tenancy import current_workspace_id, DEFAULT_WORKSPACE_ID
    workspace_id = current_workspace_id() or DEFAULT_WORKSPACE_ID
    queues = Queue.query.filter_by(workspace_id=workspace_id).order_by(Queue.display_name).all()
    return workspace_id, [{'slug': q.slug, 'name': q.display_name} for q in queues]


@admin_bp.route('/assist-sidecars', methods=['GET'])
def list_assist_sidecars():
    """This workspace's sidecars, with what a sidecar can be given: the
    tools bound to Assist (each with how it behaves by default) and the
    queues that can pick one."""
    from app.services import assist_sidecars, assist_tools
    workspace_id, queues = _sidecar_queues()
    tools = [
        {'name': t['name'], 'description': t['description'],
         'default': assist_tools.default_mode(t['name'])}
        for t in assist_tools.list_tools(workspace_id, fresh=True)
    ]
    return jsonify({
        'sidecars': assist_sidecars.list_all(workspace_id),
        'tools': tools,
        'queues': queues,
        'limits': {'scope': assist_sidecars.MAX_SCOPE_CHARS, 'name': assist_sidecars.MAX_NAME_CHARS},
    }), 200


def _save_assist_sidecar(sidecar_id=None):
    from app.services import assist_sidecars
    workspace_id, queues = _sidecar_queues()
    try:
        sidecar, errors, status = assist_sidecars.save(
            workspace_id, request.get_json(silent=True) or {}, sidecar_id=sidecar_id,
            known_queues=[q['slug'] for q in queues])
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to save a sidecar: {e}")
        return jsonify({'error': 'Failed to save the sidecar'}), 500
    if errors:
        return jsonify({'error': ' '.join(errors), 'errors': errors}), status
    return jsonify({'success': True, 'sidecar': sidecar,
                    'sidecars': assist_sidecars.list_all(workspace_id)}), 200


@admin_bp.route('/assist-sidecars', methods=['POST'])
def create_assist_sidecar():
    """Create a sidecar: ``{name, scope?, tools?, queue_slugs?, is_default?}``."""
    return _save_assist_sidecar()


@admin_bp.route('/assist-sidecars/<int:sidecar_id>', methods=['PUT'])
def update_assist_sidecar(sidecar_id):
    """Change a sidecar. Only the fields sent change. Applies the next time
    Assist starts on a call; one already running keeps what it started with,
    except that a tool turned off stops working at once."""
    return _save_assist_sidecar(sidecar_id)


@admin_bp.route('/assist-sidecars/<int:sidecar_id>', methods=['DELETE'])
def delete_assist_sidecar(sidecar_id):
    """Delete a sidecar. Its queues go back to the workspace's default."""
    from app.services import assist_sidecars
    workspace_id, _queues = _sidecar_queues()
    if not assist_sidecars.delete(workspace_id, sidecar_id):
        return jsonify({'error': 'That sidecar no longer exists.'}), 404
    return jsonify({'success': True, 'sidecars': assist_sidecars.list_all(workspace_id)}), 200


# =============================================================================
# Call Handling (how calls are connected)
# =============================================================================

@admin_bp.route('/call-handling-settings', methods=['GET'])
def get_call_handling_settings():
    """This workspace's call handling settings (see
    services/call_handling_settings), with the values a workspace that never
    saved any would get."""
    from app.services.call_handling_settings import defaults, get_settings
    return jsonify({'settings': get_settings(), 'defaults': defaults()}), 200


@admin_bp.route('/call-handling-settings', methods=['PUT'])
def update_call_handling_settings():
    """Save call handling settings. Only the fields sent change; nothing is
    saved when any field is invalid."""
    from app.services.call_handling_settings import update_settings
    data = request.get_json(silent=True) or {}
    try:
        settings, errors = update_settings(data, user_id=request.current_user.id)
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update call handling settings: {e}")
        return jsonify({'error': 'Failed to save the call handling settings'}), 500
    if errors:
        return jsonify({'error': '; '.join(errors), 'errors': errors}), 400
    return jsonify({'success': True, 'settings': settings}), 200


# =============================================================================
# Branding (white-label)
# =============================================================================

_HEX_COLOR = re.compile(r'^#[0-9a-fA-F]{6}$')


@admin_bp.route('/branding', methods=['GET'])
@require_auth
def get_branding():
    """Current white-label branding (None values mean stock SignalWire)."""
    return jsonify({'branding': SystemConfig.get_branding_config()}), 200


@admin_bp.route('/branding', methods=['PUT'])
@require_auth
def update_branding():
    """Update white-label branding. Saving an empty string clears a field.

    Applies live: the frontend re-fetches /api/config/runtime after save and
    re-applies CSS variables, with no rebuild or restart.
    """
    try:
        data = request.get_json() or {}
        user_id = request.current_user.id
        updated = []

        for field in SystemConfig.BRANDING_FIELDS:
            if field not in data:
                continue
            value = (data[field] or '').strip()
            if value and field.startswith('color_') and not _HEX_COLOR.match(value):
                return jsonify({'error': f'{field} must be a #rrggbb hex value'}), 400
            if value and field == 'logo_url' and not value.startswith(('https://', 'http://', '/')):
                return jsonify({'error': 'logo_url must be an http(s) URL or absolute path'}), 400
            if field == 'product_name' and len(value) > 60:
                return jsonify({'error': 'product_name must be 60 characters or fewer'}), 400
            SystemConfig.set(f'branding.{field}', value, user_id=user_id)
            updated.append(field)

        return jsonify({
            'success': True,
            'updated': updated,
            'branding': SystemConfig.get_branding_config(),
        }), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update branding: {str(e)}")
        return jsonify({'error': 'Failed to update branding'}), 500


# =============================================================================
# Queue Management
# =============================================================================

@admin_bp.route('/queues', methods=['GET'])
@require_auth
def list_queues():
    """List all queues with agent counts."""
    try:
        queues = Queue.query.order_by(Queue.display_name).all()
        return jsonify({
            'queues': [q.to_dict(include_agent_count=True) for q in queues]
        }), 200
    except Exception as e:
        logger.error(f"Failed to list queues: {str(e)}")
        return safe_error('Failed to list queues', e, 500)


def _priority_ok(value):
    """A queue priority: a whole number, 1 (most urgent) to 10, or none (the
    queue then has no default of its own: 5)."""
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 10)


@admin_bp.route('/queues', methods=['POST'])
@require_auth
def create_queue():
    """Create a new queue."""
    try:
        from app.hosted import hooks
        capped = hooks.cap_denial('queues')
        if capped:
            return jsonify(capped[0]), capped[1]

        data = request.get_json()
        if not data or not data.get('slug') or not data.get('display_name'):
            return jsonify({'error': 'slug and display_name are required'}), 400

        slug = data['slug'].lower().strip()
        if not re.match(r'^[a-z0-9]([a-z0-9-]*[a-z0-9])?$', slug):
            return jsonify({'error': 'slug must be lowercase alphanumeric with hyphens'}), 400

        if Queue.find_by_slug(slug):
            return jsonify({'error': f'Queue "{slug}" already exists'}), 409

        routing_strategy = data.get('routing_strategy', 'round_robin')
        if routing_strategy not in Queue.ROUTING_STRATEGIES:
            return jsonify({
                'error': f'routing_strategy must be one of {list(Queue.ROUTING_STRATEGIES)}'
            }), 400
        if not _priority_ok(data.get('default_priority', 5)):
            return jsonify({'error': 'default_priority must be a whole number from 1 (most urgent) to 10'}), 400
        # What to do when nobody available speaks the caller's language.
        # Validated rather than trusted: an unknown policy string would make
        # language_fallback_allowed fall through to its wait branch and hold
        # callers for a threshold nobody configured.
        language_policy = data.get('language_fallback_policy', 'translate_now')
        if language_policy not in Queue.LANGUAGE_FALLBACK_POLICIES:
            return jsonify({
                'error': 'language_fallback_policy must be one of '
                         f'{list(Queue.LANGUAGE_FALLBACK_POLICIES)}'
            }), 400
        language_wait = data.get('language_wait_seconds', 60)
        try:
            language_wait = int(language_wait)
        except (TypeError, ValueError):
            return jsonify({'error': 'language_wait_seconds must be a number'}), 400
        if not 0 <= language_wait <= 3600:
            return jsonify({
                'error': 'language_wait_seconds must be between 0 and 3600'
            }), 400

        sla_error = _sla_settings_error(data)
        if sla_error:
            return jsonify({'error': sla_error}), 400

        queue = Queue(
            slug=slug,
            display_name=data['display_name'],
            description=data.get('description'),
            routing_strategy=routing_strategy,
            # Blank means the generic specialist, which is what the agents
            # resolve anyway. There is no per-queue /<slug>-ai agent to guess.
            ai_agent_route=data.get('ai_agent_route') or '/specialist',
            default_priority=data.get('default_priority', 5),
            sla_threshold_seconds=data.get('sla_threshold_seconds', 60),
            # An explicit None is NULL (hang-ups don't count); left as None,
            # the column's default would make it 10.
            sla_abandon_after_seconds=(
                sql_null() if data.get('sla_abandon_after_seconds', 10) is None
                else data.get('sla_abandon_after_seconds', 10)),
            requeue_keeps_place=data.get('requeue_keeps_place', True),
            max_wait_before_ai_fallback=data.get('max_wait_before_ai_fallback', 120),
            language_fallback_policy=language_policy,
            language_wait_seconds=language_wait,
        )
        db.session.add(queue)
        db.session.commit()

        from app import socketio
        from app.services.ws_rooms import workspace_room
        socketio.emit('queue_config_changed', {'action': 'created', 'queue': queue.to_dict()},
                      room=workspace_room(queue.workspace_id))

        return jsonify({'queue': queue.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to create queue: {str(e)}")
        return safe_error('Failed to create queue', e, 500)


def sql_null():
    from sqlalchemy import null
    return null()


def _sla_settings_error(data):
    """What's wrong with the service-level settings in a queue write, or None."""
    if 'sla_abandon_after_seconds' in data:
        value = data['sla_abandon_after_seconds']
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)
                                  or not 0 <= value <= 3600):
            return ('sla_abandon_after_seconds must be a whole number of seconds from 0 '
                    'to 3600, or null for hang-ups not to count')
    if 'requeue_keeps_place' in data and not isinstance(data['requeue_keeps_place'], bool):
        return 'requeue_keeps_place must be true or false'
    return None


@admin_bp.route('/queues/<int:queue_id>', methods=['PUT'])
@require_auth
def update_queue(queue_id):
    """Update queue settings."""
    try:
        queue = Queue.query.get(queue_id)
        if not queue:
            return jsonify({'error': 'Queue not found'}), 404

        data = request.get_json()

        if 'routing_strategy' in data and data['routing_strategy'] not in Queue.ROUTING_STRATEGIES:
            return jsonify({
                'error': f'routing_strategy must be one of {list(Queue.ROUTING_STRATEGIES)}'
            }), 400
        if 'default_priority' in data and not _priority_ok(data['default_priority']):
            return jsonify({'error': 'default_priority must be a whole number from 1 (most urgent) to 10'}), 400
        if 'language_fallback_policy' in data:
            if data['language_fallback_policy'] not in Queue.LANGUAGE_FALLBACK_POLICIES:
                return jsonify({
                    'error': 'language_fallback_policy must be one of '
                             f'{list(Queue.LANGUAGE_FALLBACK_POLICIES)}'
                }), 400
        if 'language_wait_seconds' in data:
            try:
                seconds = int(data['language_wait_seconds'])
            except (TypeError, ValueError):
                return jsonify({'error': 'language_wait_seconds must be a number'}), 400
            if not 0 <= seconds <= 3600:
                return jsonify({
                    'error': 'language_wait_seconds must be between 0 and 3600'
                }), 400
            data['language_wait_seconds'] = seconds

        sla_error = _sla_settings_error(data)
        if sla_error:
            return jsonify({'error': sla_error}), 400

        for field in ['display_name', 'description', 'is_active', 'routing_strategy',
                      'ai_agent_route', 'default_priority',
                      'sla_threshold_seconds', 'sla_abandon_after_seconds', 'requeue_keeps_place',
                      'max_wait_before_ai_fallback',
                      'language_fallback_policy', 'language_wait_seconds']:
            if field in data:
                setattr(queue, field, data[field])

        db.session.commit()

        from app import socketio
        from app.services.ws_rooms import workspace_room
        socketio.emit('queue_config_changed', {'action': 'updated', 'queue': queue.to_dict()},
                      room=workspace_room(queue.workspace_id))

        return jsonify({'queue': queue.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update queue: {str(e)}")
        return safe_error('Failed to update queue', e, 500)


@admin_bp.route('/queues/<int:queue_id>', methods=['DELETE'])
@require_auth
def delete_queue(queue_id):
    """Delete a queue and its agent assignments."""
    try:
        queue = Queue.query.get(queue_id)
        if not queue:
            return jsonify({'error': 'Queue not found'}), 404

        slug = queue.slug
        queue_ws_id = queue.workspace_id  # capture before the row is gone
        db.session.delete(queue)
        db.session.commit()

        from app import socketio
        from app.services.ws_rooms import workspace_room
        socketio.emit('queue_config_changed', {'action': 'deleted', 'queue_slug': slug},
                      room=workspace_room(queue_ws_id))

        return jsonify({'success': True, 'message': f'Queue "{slug}" deleted'}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to delete queue: {str(e)}")
        return safe_error('Failed to delete queue', e, 500)


# =============================================================================
# Queue-Agent Assignments
# =============================================================================

@admin_bp.route('/queues/<int:queue_id>/agents', methods=['GET'])
@require_auth
def get_queue_agents(queue_id):
    """Get agents assigned to a queue."""
    try:
        queue = Queue.query.get(queue_id)
        if not queue:
            return jsonify({'error': 'Queue not found'}), 404

        assignments = QueueAgentAssignment.query.filter_by(queue_id=queue_id).all()
        return jsonify({
            'queue': queue.to_dict(),
            'assignments': [a.to_dict() for a in assignments],
        }), 200
    except Exception as e:
        logger.error(f"Failed to get queue agents: {str(e)}")
        return safe_error('Failed to get queue agents', e, 500)


@admin_bp.route('/queues/<int:queue_id>/agents', methods=['PUT'])
@require_auth
def update_queue_agents(queue_id):
    """Replace all agent assignments for a queue.
    Body: { "assignments": [{ "user_id": 1, "skill_level": 7 }, ...] }
    """
    try:
        queue = Queue.query.get(queue_id)
        if not queue:
            return jsonify({'error': 'Queue not found'}), 404

        data = request.get_json()
        if not data or 'assignments' not in data:
            return jsonify({'error': 'assignments array required'}), 400

        QueueAgentAssignment.query.filter_by(queue_id=queue_id).delete()

        for item in data['assignments']:
            user_id = item.get('user_id')
            if not user_id:
                continue
            user = User.query.get(user_id)
            if not user:
                continue
            assignment = QueueAgentAssignment(
                queue_id=queue_id,
                user_id=user_id,
                skill_level=item.get('skill_level', 5),
                is_activated=False,
            )
            db.session.add(assignment)

        db.session.commit()

        assignments = QueueAgentAssignment.query.filter_by(queue_id=queue_id).all()
        return jsonify({
            'success': True,
            'assignments': [a.to_dict() for a in assignments],
        }), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update queue agents: {str(e)}")
        return safe_error('Failed to update queue agents', e, 500)


# =============================================================================
# Document Collections
# =============================================================================

@admin_bp.route('/collections', methods=['GET'])
@require_auth
def list_collections():
    """List all document collections with document counts."""
    try:
        collections = DocumentCollection.query.order_by(DocumentCollection.id).all()
        return jsonify({
            'collections': [c.to_dict() for c in collections]
        }), 200
    except Exception as e:
        logger.error(f"Failed to list collections: {str(e)}")
        return safe_error('Failed to list collections', e, 500)


@admin_bp.route('/collections', methods=['POST'])
@require_auth
def create_collection():
    """Create a new document collection."""
    try:
        from app.hosted import hooks
        capped = hooks.cap_denial('collections')
        if capped:
            return jsonify(capped[0]), capped[1]

        data = request.get_json()
        if not data or not data.get('name') or not data.get('display_name'):
            return jsonify({'error': 'name and display_name are required'}), 400

        # Check for duplicate name
        existing = DocumentCollection.query.filter_by(name=data['name']).first()
        if existing:
            return jsonify({'error': f'Collection with name "{data["name"]}" already exists'}), 409

        collection = DocumentCollection(
            name=data['name'],
            display_name=data['display_name'],
            description=data.get('description', ''),
        )
        db.session.add(collection)
        db.session.commit()

        return jsonify({'collection': collection.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to create collection: {str(e)}")
        return safe_error('Failed to create collection', e, 500)


@admin_bp.route('/collections/<int:collection_id>', methods=['PUT'])
@require_auth
def update_collection(collection_id):
    """Update a document collection's metadata."""
    try:
        collection = DocumentCollection.query.get(collection_id)
        if not collection:
            return jsonify({'error': 'Collection not found'}), 404

        data = request.get_json()
        if data.get('display_name'):
            collection.display_name = data['display_name']
        if 'description' in data:
            collection.description = data['description']

        db.session.commit()
        return jsonify({'collection': collection.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update collection: {str(e)}")
        return safe_error('Failed to update collection', e, 500)


@admin_bp.route('/collections/<int:collection_id>', methods=['DELETE'])
@require_auth
def delete_collection(collection_id):
    """Delete a collection and all its documents."""
    try:
        collection = DocumentCollection.query.get(collection_id)
        if not collection:
            return jsonify({'error': 'Collection not found'}), 404

        # Also remove any agent assignments for this collection
        AgentCollectionAssignment.query.filter_by(collection_id=collection_id).delete()

        db.session.delete(collection)
        db.session.commit()

        return jsonify({'success': True, 'message': f'Collection "{collection.name}" deleted'}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to delete collection: {str(e)}")
        return safe_error('Failed to delete collection', e, 500)


# =============================================================================
# Documents
# =============================================================================

@admin_bp.route('/collections/<int:collection_id>/documents', methods=['GET'])
@require_auth
def list_documents(collection_id):
    """List all documents in a collection."""
    try:
        collection = DocumentCollection.query.get(collection_id)
        if not collection:
            return jsonify({'error': 'Collection not found'}), 404

        documents = Document.query.filter_by(collection_id=collection_id).order_by(Document.updated_at.desc()).all()
        return jsonify({
            'documents': [d.to_dict() for d in documents],
            'collection': collection.to_dict(include_doc_count=False),
        }), 200
    except Exception as e:
        logger.error(f"Failed to list documents: {str(e)}")
        return safe_error('Failed to list documents', e, 500)


@admin_bp.route('/collections/<int:collection_id>/documents', methods=['POST'])
@require_auth
def create_document(collection_id):
    """Create a new document in a collection."""
    try:
        from app.hosted import hooks
        capped = hooks.cap_denial('documents')
        if capped:
            return jsonify(capped[0]), capped[1]

        collection = DocumentCollection.query.get(collection_id)
        if not collection:
            return jsonify({'error': 'Collection not found'}), 404

        data = request.get_json()
        if not data or not data.get('title') or not data.get('content'):
            return jsonify({'error': 'title and content are required'}), 400

        doc = Document(
            collection_id=collection_id,
            title=data['title'],
            content=data['content'],
            is_published=False,
        )
        db.session.add(doc)
        db.session.commit()

        return jsonify({'document': doc.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to create document: {str(e)}")
        return safe_error('Failed to create document', e, 500)


@admin_bp.route('/documents/<int:doc_id>', methods=['PUT'])
@require_auth
def update_document(doc_id):
    """Update a document's title and/or content."""
    try:
        doc = Document.query.get(doc_id)
        if not doc:
            return jsonify({'error': 'Document not found'}), 404

        data = request.get_json()
        if data.get('title'):
            doc.title = data['title']
        if 'content' in data:
            doc.content = data['content']
        if 'is_published' in data:
            doc.is_published = data['is_published']

        from datetime import datetime
        doc.updated_at = datetime.utcnow()
        db.session.commit()

        return jsonify({'document': doc.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update document: {str(e)}")
        return safe_error('Failed to update document', e, 500)


@admin_bp.route('/documents/<int:doc_id>', methods=['DELETE'])
@require_auth
def delete_document(doc_id):
    """Delete a document."""
    try:
        doc = Document.query.get(doc_id)
        if not doc:
            return jsonify({'error': 'Document not found'}), 404

        db.session.delete(doc)
        db.session.commit()

        return jsonify({'success': True}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to delete document: {str(e)}")
        return safe_error('Failed to delete document', e, 500)


# =============================================================================
# Reindex (proxy to AI agents)
# =============================================================================

@admin_bp.route('/collections/<int:collection_id>/reindex', methods=['POST'])
@require_auth
@rate_limit('admin_reindex', limit=10, window_seconds=60)
def reindex_collection(collection_id):
    """Trigger reindexing of a collection's documents into pgvector.

    Stays open to hosted visitors on purpose: "change what the AI knows" is a
    headline demo beat and KB edits don't reach pgvector without this. The
    outbound POST goes to a fixed internal URL (AI_AGENTS_ADMIN_URL, from
    env, not request data), so there's no SSRF here; the abuse angle is
    embedding compute, which the per-IP rate limit above bounds.

    The work itself lives in app.services.kb_index, which boot and workspace
    provisioning also call; this endpoint is the manual entry point to it.
    """
    from app.services.kb_index import reindex_collection as run_reindex

    try:
        collection = DocumentCollection.query.get(collection_id)
        if not collection:
            return jsonify({'error': 'Collection not found'}), 404

        logger.info(f"Triggering reindex for collection '{collection.name}'")
        result = run_reindex(collection)
        status = result.get('status')

        if status == 'ok':
            return jsonify({
                'success': True,
                'collection': result['collection'],
                'documents_indexed': result['documents'],
                'chunks_indexed': result['chunks_indexed'],
            }), 200
        if status == 'empty':
            return jsonify({'error': 'No documents to index'}), 400
        if status == 'unreachable':
            logger.error("Cannot reach AI agents service for reindex")
            return jsonify({'error': 'Cannot reach AI agents service. Is it running?'}), 503
        if status == 'timeout':
            logger.error("Reindex request timed out")
            return jsonify({'error': 'Reindex timed out. Try again or reduce document count.'}), 504
        # kb_index returns the raw exception text in result['error'], and
        # this endpoint admits anonymous hosted-demo `visitor` users, so
        # passing it through would hand a stranger our internals. The detail
        # stays in the log lines above.
        if status == 'failed':
            logger.error(f"Reindex failed: {result.get('http_status')} - {result.get('error')}")
            return jsonify({
                'error': 'Reindex failed. The search service rejected the request.',
                'status_code': result.get('http_status'),
            }), 502

        logger.error(f"Failed to reindex: {result.get('error')}")
        return jsonify({'error': 'Reindex failed.'}), 500
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to reindex: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Failed to reindex', e, 500)


# =============================================================================
# Agent-Collection Assignments
# =============================================================================

@admin_bp.route('/agent-assignments', methods=['GET'])
@require_auth
def get_agent_assignments():
    """Get all agent-to-collection assignments."""
    try:
        # Optional filter by agent_id
        agent_id = request.args.get('agent_id')

        query = AgentCollectionAssignment.query
        if agent_id:
            query = query.filter_by(agent_id=agent_id)

        assignments = query.all()

        return jsonify({
            'assignments': [a.to_dict() for a in assignments]
        }), 200
    except Exception as e:
        logger.error(f"Failed to get agent assignments: {str(e)}")
        return safe_error('Failed to get agent assignments', e, 500)


@admin_bp.route('/agent-assignments', methods=['PUT'])
@require_auth
def update_agent_assignments():
    """Update agent-to-collection assignments.

    Body: { "assignments": [{ "agent_id": "sales-ai", "collection_id": 1 }] }
    Replaces all of the workspace's assignments with the provided list.
    """
    try:
        data = request.get_json()
        if not data or 'assignments' not in data:
            return jsonify({'error': 'assignments array is required'}), 400

        # Clear existing assignments.
        #
        # Deliberately not `AgentCollectionAssignment.query.delete()`:
        # tenancy auto-scoping only rewrites SELECTs (tenancy.py skips bulk
        # UPDATE/DELETE on purpose so the demo-reset wipe isn't silently
        # narrowed to one tenant), so a bulk delete here would wipe every
        # workspace's assignments whenever one workspace saved its KB
        # bindings. Fetch-then-delete runs the scoped SELECT first, so this
        # only touches the caller's own workspace, and stays a full wipe for
        # a platform-level (clone-and-own) admin, whose context is None.
        # There are only a handful of agent/collection pairs, so per-row
        # deletes cost nothing.
        for existing in AgentCollectionAssignment.query.all():
            db.session.delete(existing)

        for item in data['assignments']:
            if not item.get('agent_id') or not item.get('collection_id'):
                continue

            # The collection must exist and belong to the caller's workspace.
            # filter_by().first() rather than .get(): a cold .get() emits a
            # filtered SELECT, but a warm one is answered straight from the
            # identity map, so if anything earlier in the request loaded that
            # row under a wider scope, .get() would hand it back unfiltered.
            # An explicit query always goes through the filter.
            collection = DocumentCollection.query.filter_by(
                id=item['collection_id']
            ).first()
            if not collection:
                continue

            assignment = AgentCollectionAssignment(
                agent_id=item['agent_id'],
                collection_id=item['collection_id'],
            )
            db.session.add(assignment)

        db.session.commit()

        # Agents resolve their KB binding per request from a 30s-TTL cache
        # (capture_base_url, then attach_knowledge_search, in
        # ai-agents/main_agent.py), so no restart is needed.
        assignments = AgentCollectionAssignment.query.all()
        return jsonify({
            'success': True,
            'assignments': [a.to_dict() for a in assignments],
            'message': 'Saved: agents pick up knowledge base changes on new calls within 30 seconds',
        }), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update agent assignments: {str(e)}")
        return safe_error('Failed to update agent assignments', e, 500)


# =============================================================================
# User Management
# =============================================================================

@admin_bp.route('/users', methods=['POST'])
@require_auth
@require_full_admin
def create_user():
    """Create a team member (Settings > User Management).

    Full-admin only: minting accounts, and choosing their role, is user
    management, not something an anonymous visitor performs.

    A workspace admin creates users inside their workspace (the flush
    stamper takes g.workspace_id, so the row lands scoped); a platform
    admin's creations stay platform-level, matching clone-and-own's user
    model. Hosted-mode colleagues exist for routing and wallboard realism
    and to demo the surface. They cannot log in with a password (hosted
    login only matches platform users), and if no password is supplied the
    account gets an unusable random one.
    """
    try:
        from app.hosted import hooks
        capped = hooks.cap_denial('users')
        if capped:
            return jsonify(capped[0]), capped[1]

        data = request.get_json() or {}
        email = (data.get('email') or '').strip().lower()
        name = (data.get('name') or '').strip()
        role = (data.get('role') or 'agent').strip()

        if not email or '@' not in email:
            return jsonify({'error': 'A valid email is required'}), 400
        if not name:
            return jsonify({'error': 'name is required'}), 400
        if role not in VALID_USER_ROLES:
            return jsonify({
                'error': f'role must be one of: {", ".join(VALID_USER_ROLES)}'
            }), 400

        # Per-workspace uniqueness (COALESCE(workspace_id,0)+email index):
        # this lookup runs auto-scoped, so it checks exactly the right layer
        # for both workspace and platform admins.
        if User.query.filter_by(email=email).first():
            return jsonify({'error': 'A user with this email already exists'}), 409

        password = data.get('password')
        if password is not None and len(str(password)) < 12:
            return jsonify({'error': 'password must be at least 12 characters'}), 400
        from app.models.user import PASSWORD_MAX_BYTES
        if password is not None and len(str(password).encode('utf-8')) > PASSWORD_MAX_BYTES:
            return jsonify({'error': f'password must be at most {PASSWORD_MAX_BYTES} bytes'}), 400

        import secrets as _secrets
        user = User(
            email=email,
            name=name,
            role=role,
            is_active=True,
            languages=data.get('languages') or ['en-US'],
            permissions={},
        )
        user.set_password(str(password) if password else _secrets.token_urlsafe(32))
        db.session.add(user)
        db.session.commit()

        return jsonify({'success': True, 'user': user.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to create user: {str(e)}")
        return safe_error('Failed to create user', e, 500)


@admin_bp.route('/users', methods=['GET'])
@require_auth
def list_users():
    """List users for admin management.

    Auto-scoped by tenancy: a workspace admin sees their workspace's
    members; platform admins (workspace NULL) see everyone.
    """
    try:
        users = (
            User.query
            .order_by(User.created_at.desc())
            .all()
        )
        return jsonify({
            'users': [u.to_dict() for u in users]
        }), 200
    except Exception as e:
        logger.error(f"Failed to list users: {str(e)}")
        return safe_error('Failed to list users', e, 500)


@admin_bp.route('/users/<int:user_id>', methods=['PUT'])
@require_auth
@require_full_admin
def update_user(user_id):
    """Update a user's role. Full-admin only.

    Role assignment is the privilege-escalation surface: a visitor with this
    route could mint an 'admin' inside their workspace and reach everything
    @require_full_admin protects.
    """
    data = request.get_json() or {}
    new_role = data.get('role')

    if new_role not in VALID_USER_ROLES:
        return jsonify({
            'error': f'role must be one of: {", ".join(VALID_USER_ROLES)}'
        }), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404


    # Admins can't demote themselves, which avoids a lockout when there is
    # only one admin left.
    if request.current_user.id == user_id and new_role != 'admin':
        return jsonify({
            'error': 'You cannot change your own role away from admin'
        }), 400

    try:
        user.role = new_role
        db.session.commit()
        logger.info(
            f"User {user_id} ({user.email}) role set to '{new_role}' "
            f"by admin {request.current_user.id}"
        )
        return jsonify({'user': user.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update user role: {str(e)}")
        return safe_error('Failed to update user role', e, 500)


@admin_bp.route('/users/<int:user_id>/languages', methods=['PUT'])
@require_auth
def update_user_languages(user_id):
    """Set the BCP-47 languages this user speaks. Admin-only.

    Used by the routing layer to prefer language-matched agents and to
    decide whether to start live_translate when a call connects.
    """
    data = request.get_json() or {}
    languages = data.get('languages')

    if not isinstance(languages, list) or not all(isinstance(l, str) and l for l in languages):
        return jsonify({'error': 'languages must be a non-empty list of BCP-47 strings'}), 400
    if not languages:
        return jsonify({'error': 'languages cannot be empty: every agent needs at least one'}), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404


    try:
        user.languages = languages
        db.session.commit()
        logger.info(
            f"User {user_id} ({user.email}) languages set to {languages} "
            f"by admin {request.current_user.id}"
        )
        return jsonify({'user': user.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update user languages: {str(e)}")
        return safe_error('Failed to update user languages', e, 500)


KB_FACTBOOK_MODES = {'off', 'manual', 'auto'}
COACH_MODES = {'off', 'on_request', 'auto'}
COACH_INTENSITIES = {'terse', 'standard', 'verbose'}


@admin_bp.route('/users/<int:user_id>/kb-factbook-mode', methods=['PUT'])
@require_auth
def update_user_kb_factbook_mode(user_id):
    """Set this user's Knowledge Factbook mode for Agent Assist. Admin-only."""
    data = request.get_json() or {}
    mode = data.get('kb_factbook_mode')

    if mode not in KB_FACTBOOK_MODES:
        return jsonify({
            'error': f'kb_factbook_mode must be one of: {", ".join(sorted(KB_FACTBOOK_MODES))}'
        }), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404


    try:
        user.kb_factbook_mode = mode
        db.session.commit()
        logger.info(
            f"User {user_id} ({user.email}) kb_factbook_mode set to '{mode}' "
            f"by admin {request.current_user.id}"
        )
        return jsonify({'user': user.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update kb_factbook_mode: {str(e)}")
        return safe_error('Failed to update the Factbook mode', e, 500)


@admin_bp.route('/users/<int:user_id>/coach-settings', methods=['PUT'])
@require_auth
def update_user_coach_settings(user_id):
    """Set this user's AI Coach style preset. Admin-only.

    Body: ``{coach_intensity: terse|standard|verbose}``.

    ``coach_mode`` is not set here: agents pick the mode per call in the
    live Coach panel (gated by the ``can_use_coach`` permission flag). This
    endpoint only writes the agent's style preset, which the sidecar prompt
    uses at attach time.
    """
    data = request.get_json() or {}
    intensity = data.get('coach_intensity')

    # coach_mode is not accepted here. An older client that sends it is
    # ignored rather than refused, so the request doesn't fail outright.
    if 'coach_mode' in data:
        logger.info(
            f"coach-settings: ignoring deprecated coach_mode field for user "
            f"{user_id}. Mode is now an in-call agent toggle."
        )

    if intensity is None:
        return jsonify({'error': 'coach_intensity is required'}), 400
    if intensity not in COACH_INTENSITIES:
        return jsonify({
            'error': f'coach_intensity must be one of: {", ".join(sorted(COACH_INTENSITIES))}'
        }), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404


    try:
        user.coach_intensity = intensity
        db.session.commit()
        logger.info(
            f"User {user_id} ({user.email}) coach_intensity set to "
            f"'{intensity}' by admin {request.current_user.id}"
        )
        return jsonify({'user': user.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update coach settings: {str(e)}")
        return safe_error('Failed to update coach settings', e, 500)


@admin_bp.route('/users/<int:user_id>/reset-subscriber', methods=['POST'])
@require_auth
def reset_user_subscriber(user_id):
    """Force-recreate this user's SignalWire Call Fabric subscriber.

    Recovery tool for "WebRTC endpoint registration failed" (-32603). When
    a subscriber's device binding gets stuck in SignalWire's registration
    cache, the SDK can't register a new device for that subscriber.
    Deleting the subscriber and minting a fresh one drops all stale
    bindings.

    Flow:
      1. Best-effort DELETE of the SignalWire subscriber via the Fabric
         REST API. 404 counts as success (already gone).
      2. Clear the user's signalwire_* fields locally.
      3. Mint a fresh subscriber right away (_create_permanent_subscriber),
         with a new subscriber_id, username and password. If that fails,
         /api/fabric/token creates one on the user's next sign-in.
      4. The user reloads their browser to pick up the new subscriber.
         When admins reset their own, the frontend chains a localStorage
         clear and a reload after the response.

    Platform admins only (role 'admin', no workspace).
    """
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]

    # Only admins can wipe subscribers, including their own.
    if getattr(request.current_user, 'role', None) != 'admin':
        return jsonify({'error': 'Admin role required'}), 403

    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404


    sw_delete_error = None
    deleted_subscriber_id = user.signalwire_subscriber_id

    # Step 1: try to delete the SignalWire subscriber. Best-effort: even if
    # SignalWire is unreachable, the local fields are still cleared so the
    # user can get a fresh subscriber on the next token request.
    if deleted_subscriber_id and sw_client.is_configured():
        try:
            sw_client.get_client().fabric.subscribers.delete(deleted_subscriber_id)
            logger.info(
                f"reset-subscriber: SignalWire subscriber "
                f"{deleted_subscriber_id} deleted for user {user_id}"
            )
        except sw_client.SignalWireRestError as e:
            if getattr(e, 'status_code', None) == 404:
                logger.info(
                    f"reset-subscriber: SW subscriber {deleted_subscriber_id} "
                    f"already gone (404): treating as success"
                )
            else:
                sw_delete_error = f"SignalWire delete failed: {e}"
                logger.warning(f"reset-subscriber: {sw_delete_error}")
        except Exception as e:
            sw_delete_error = f"SignalWire unreachable: {e}"
            logger.warning(f"reset-subscriber: {sw_delete_error}")

    # Step 2: clear the local fields, so step 3 (and /api/fabric/token)
    # sees a user with no subscriber.
    try:
        user.signalwire_subscriber_id = None
        user.signalwire_username = None
        user.signalwire_password_encrypted = None
        user.signalwire_address = None
        user.fabric_subscriber_created_at = None
        db.session.commit()
        logger.info(
            f"reset-subscriber: cleared local subscriber fields for "
            f"user {user_id} ({user.email}) by admin {request.current_user.id}"
        )
    except Exception as e:
        db.session.rollback()
        logger.error(f"reset-subscriber: local field clear failed: {e}")
        # No str(e) in the response: the exception is in the log line above.
        return jsonify({
            'error': 'Failed to clear local subscriber state',
            'sw_warning': sw_delete_error,
        }), 500

    # Step 3: mint a fresh subscriber now, so from the caller's side a stale
    # subscriber goes in and a working one comes out. If this fails, the
    # user is left with no subscriber yet and can sign in to retry (the
    # token endpoint creates one on first call). The failure is returned as
    # `recreate_error` so the UI can warn.
    sw_recreate_error = None
    new_subscriber_id = None
    try:
        from app.api.fabric import _create_permanent_subscriber
        _create_permanent_subscriber(user)
        new_subscriber_id = user.signalwire_subscriber_id
        logger.info(
            f"reset-subscriber: fresh SW subscriber minted for user {user_id}: "
            f"{new_subscriber_id} ({user.signalwire_address})"
        )
    except Exception as e:
        sw_recreate_error = f"Subscriber recreate failed: {e}"
        logger.error(f"reset-subscriber: {sw_recreate_error}", exc_info=True)
        # Don't fail the whole request: the delete and clear succeeded, so
        # the user is out of the stuck-binding state even if the immediate
        # recreate didn't go through. Signing back in retries it
        # (/api/fabric/token calls _create_permanent_subscriber).

    result = {
        'success': True,
        'message': (
            f'Subscriber reset for {user.email}.'
            + (
                ' Fresh subscriber created. Reload to pick it up.'
                if new_subscriber_id
                else ' Recreate failed; sign in again to retry.'
            )
        ),
        'deleted_subscriber_id': deleted_subscriber_id,
        'new_subscriber_id': new_subscriber_id,
        'user': user.to_dict(),
    }
    if sw_delete_error:
        # Soft warning: local state is cleared, but SignalWire may still
        # hold the orphaned subscriber.
        result['sw_warning'] = sw_delete_error
    if sw_recreate_error:
        result['recreate_error'] = sw_recreate_error

    return jsonify(result), 200


@admin_bp.route('/users/<int:user_id>/permissions', methods=['PUT'])
@require_auth
@require_full_admin
def update_user_permissions(user_id):
    """Replace a user's per-user permission overrides. Full-admin only.

    Capability grants are the other escalation surface: a visitor could
    raise their own ceiling past their role defaults (or a colleague's).

    Body: { "permissions": { "can_listen_ai_calls": true, ... } }

    - Keys must be in PERMISSION_FLAGS; unknown keys are rejected.
    - Values must be bool.
    - Missing keys = no override for that flag (falls through to role default).
    - Pass `{}` to clear all overrides and fall entirely back to role defaults.
    """
    from app.models.user import PERMISSION_FLAGS

    data = request.get_json() or {}
    permissions = data.get('permissions')

    if not isinstance(permissions, dict):
        return jsonify({'error': 'permissions must be an object'}), 400

    # Reject unknown keys explicitly so a typo doesn't silently set a no-op.
    unknown = [k for k in permissions.keys() if k not in PERMISSION_FLAGS]
    if unknown:
        return jsonify({
            'error': f'unknown permission flags: {unknown}',
            'valid_flags': list(PERMISSION_FLAGS),
        }), 400

    bad_values = [k for k, v in permissions.items() if not isinstance(v, bool)]
    if bad_values:
        return jsonify({
            'error': f'permission values must be bool; bad keys: {bad_values}'
        }), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404


    try:
        user.permissions = permissions
        db.session.commit()
        logger.info(
            f"User {user_id} ({user.email}) permission overrides set to {permissions} "
            f"by admin {request.current_user.id}"
        )
        return jsonify({'user': user.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to update user permissions: {str(e)}")
        return safe_error('Failed to update user permissions', e, 500)


@admin_bp.route('/users/<int:user_id>', methods=['DELETE'])
@require_auth
@require_full_admin
def delete_user(user_id):
    """Delete a user, their SignalWire subscriber, and clean up FK references.

    Full-admin only. Step 1 issues a real DELETE against the operator's
    SignalWire Fabric account (an external, irreversible side effect on
    install-wide state), and the local half cascades a user's calls away.
    Not a visitor action.
    """
    try:
        if request.current_user.id == user_id:
            return jsonify({'error': 'Cannot delete your own account'}), 400

        user = User.query.get(user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404


        user_email = user.email

        # Step 1: delete the SignalWire Call Fabric subscriber if one exists.
        # 404 counts as success (already gone).
        sw_delete_error = None
        if user.signalwire_subscriber_id and sw_client.is_configured():
            try:
                sw_client.get_client().fabric.subscribers.delete(user.signalwire_subscriber_id)
                logger.info(f"SignalWire subscriber {user.signalwire_subscriber_id} deleted")
            except sw_client.SignalWireRestError as e:
                if getattr(e, 'status_code', None) == 404:
                    logger.info(f"SignalWire subscriber {user.signalwire_subscriber_id} already gone (404)")
                else:
                    sw_delete_error = f"SignalWire subscriber delete failed: {e}"
                    logger.warning(sw_delete_error)
            except Exception as e:
                sw_delete_error = f"Failed to reach SignalWire: {e}"
                logger.warning(sw_delete_error)
            # Continue with local deletion regardless

        # Step 2: Nullify FK references that would break on delete
        from app.models.call_leg import CallLeg
        from app.models.conference import Conference

        Call.query.filter_by(assigned_agent_id=user_id).update({'assigned_agent_id': None})
        CallLeg.query.filter_by(user_id=user_id).update({'user_id': None})
        Conference.query.filter_by(owner_user_id=user_id).update({'owner_user_id': None})
        SystemConfig.query.filter_by(updated_by=user_id).update({'updated_by': None})

        # Step 3: Delete the user (cascade handles calls via user_id FK)
        db.session.delete(user)
        db.session.commit()

        result = {
            'success': True,
            'message': f'User "{user_email}" deleted'
        }
        if sw_delete_error:
            result['sw_warning'] = sw_delete_error

        logger.info(f"User {user_id} ({user_email}) deleted by admin {request.current_user.id}")
        return jsonify(result), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f"Failed to delete user {user_id}: {str(e)}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Failed to delete user', e, 500)


# =============================================================================
# Phone Number Management
# =============================================================================
# Canonical routing per the SignalWire REST docs (phone-numbers update):
#
#   call_handler='relay_script'  +  call_relay_script_url=<our URL>
#
# `relay_script` is the documented handler for external SWML: "The URL must
# respond with a valid SWML script." SignalWire derives a Fabric
# `swml_webhook` resource from the URL server-side (see
# `calling_handler_resource_id` in the response, which is response-only and
# not writable).
#
# `laml_webhooks` is deliberately not used: it's Twilio-compatible cXML and
# materializes as a `cxml_webhook` resource in Fabric, the wrong resource
# type for a call center returning SWML.

VALID_PHONE_TARGET_MODES = ('ai_triage', 'ai_specialist', 'human_direct')


def _compute_phone_routing_url(base_url: str, target_mode: str, target_queue_slug):
    """Pick the SWML webhook URL for a phone number based on its routing mode.
    Raises ValueError for invalid combinations (queue-mode missing a queue)."""
    if target_mode == 'ai_specialist':
        if not target_queue_slug:
            raise ValueError("target_queue_slug required for ai_specialist mode")
        return f"{base_url}/api/swml/ai-specialist/{target_queue_slug}"
    if target_mode == 'human_direct':
        if not target_queue_slug:
            raise ValueError("target_queue_slug required for human_direct mode")
        return f"{base_url}/api/queues/{target_queue_slug}/direct-inbound"
    return f"{base_url}/api/swml/initial-call"


def _parse_phone_routing_from_url(url, base_url):
    """Reverse of _compute_phone_routing_url. Returns
    ``{'target_mode', 'target_queue_slug'}`` or None when the URL isn't one
    we manage (numbers pointing at an external SWML / cXML script).

    Strict: only matches when ``url`` starts with the current ``base_url``.
    Use this for "is this number assigned to us right now" decisions. URL
    drift (ngrok rotation, a dev/prod host change) makes the same logical
    assignment fail this check; pair with :func:`_parse_phone_routing_loose`
    to recover the routing intent.
    """
    if not url or not base_url:
        return None
    base_trim = base_url.rstrip('/')
    if not url.startswith(base_trim):
        return None
    return _parse_phone_routing_loose(url)


def _parse_phone_routing_loose(url):
    """Host-agnostic variant of :func:`_parse_phone_routing_from_url`.

    Extracts our routing intent from the path alone, whatever host the URL
    points at. Used for URL-drift detection: if a phone number on
    SignalWire's side has a URL whose path matches one of our SWML routes
    but whose host doesn't match the current ``base_url``, this returns the
    mode/queue to re-bind to, and the caller flags the row as drifted.

    Returns None when the path doesn't look like one of our routes (true
    external assignment, e.g. a customer pointing at their own script).
    """
    if not url:
        return None
    # Drop the scheme and host to match on the path alone.
    path = url
    for prefix in ('https://', 'http://'):
        if path.startswith(prefix):
            rest = path[len(prefix):]
            slash = rest.find('/')
            path = rest[slash:] if slash >= 0 else '/'
            break
    if '?' in path:
        path = path.split('?', 1)[0]
    path = path.rstrip('/')

    if path == '/api/swml/initial-call':
        return {'target_mode': 'ai_triage', 'target_queue_slug': None}
    if path.startswith('/api/swml/ai-specialist/'):
        slug = path[len('/api/swml/ai-specialist/'):]
        if slug:
            return {'target_mode': 'ai_specialist', 'target_queue_slug': slug}
    if path.startswith('/api/queues/') and path.endswith('/direct-inbound'):
        slug = path[len('/api/queues/'):-len('/direct-inbound')]
        if slug:
            return {'target_mode': 'human_direct', 'target_queue_slug': slug}
    return None


@admin_bp.route('/phone-numbers', methods=['GET'])
@require_auth
def list_phone_numbers():
    """List SignalWire phone numbers and flag which are routed to this app.

    Workspace admins get a read-only view: the shared entry numbers (the
    landing-card list) and their own verified-number status, never the
    install's real DIDs/SIDs (no re-route surface; the POST below stays
    platform-only). Platform admins (workspace NULL) get the full
    management tab.
    """
    if request.current_user.workspace_id is not None:
        from app.hosted import hooks
        vs = hooks.verify_status(request.current_user.workspace_id)
        return jsonify({
            'read_only': True,
            'phone_numbers': [],
            'webhook_url': '',
            'is_configured': True,
            'entry_numbers': hooks.runtime_extras().get('demo_phone_numbers') or [],
            'verified': vs.get('verified', False),
            'verified_masked': vs.get('masked_number'),
        })

    if not sw_client.is_configured():
        return jsonify({'error': 'SignalWire credentials not configured'}), 500

    base_url = get_base_url()
    webhook_url = f"{base_url}/api/swml/initial-call" if base_url else None

    try:
        client = sw_client.get_client()
        from app.services.sw_paging import list_all
        raw_numbers = list(list_all(client.phone_numbers, label='phone_numbers'))

        phone_numbers = []
        for n in raw_numbers:
            # The relay_script handler stores the URL in
            # call_relay_script_url. call_request_url is honoured too, so a
            # number assigned through laml_webhooks still shows as assigned.
            current_url = n.get('call_relay_script_url') or n.get('call_request_url') or ''

            # Strict parse: is this number routed to us at the current
            # base_url?
            routing = _parse_phone_routing_from_url(current_url, base_url) if base_url else None

            # Loose parse: does the URL's path look like one of our SWML
            # routes whatever the host? If so but strict failed, the number
            # was assigned to us under a previous base_url (ngrok rotation,
            # a dev/prod move) and has drifted. The routing intent is
            # recovered too, so the UI can offer a one-click re-sync.
            loose = _parse_phone_routing_loose(current_url) if current_url else None
            is_drifted = bool(loose) and routing is None

            phone_numbers.append({
                'sid': n.get('id'),
                'phone_number': n.get('number') or n.get('phone_number', ''),
                'friendly_name': n.get('name') or '',
                'voice_url': current_url,
                'call_handler': n.get('call_handler') or '',
                'status_callback': n.get('call_status_callback_url') or '',
                'is_assigned': routing is not None,
                'target_mode': routing['target_mode'] if routing else None,
                'target_queue_slug': routing['target_queue_slug'] if routing else None,
                # Drift fields, set only when the number points at one of
                # our routes under a non-current host. The UI shows a "URL
                # drifted" chip and a Re-sync button that re-binds to
                # (drifted_target_mode, drifted_target_queue_slug).
                'is_drifted': is_drifted,
                'drifted_target_mode': loose['target_mode'] if is_drifted else None,
                'drifted_target_queue_slug': loose['target_queue_slug'] if is_drifted else None,
            })

        return jsonify({
            'phone_numbers': phone_numbers,
            'webhook_url': webhook_url or '',
            'is_configured': bool(base_url),
        }), 200

    except sw_client.SignalWireRestError as e:
        logger.error(f"SignalWire API error listing phone numbers: {e}")
        return safe_error('SignalWire API error', e, 502)
    except Exception as e:
        logger.error(f"Failed to list phone numbers: {e}")
        return safe_error('Failed to list phone numbers', e, 500)


@admin_bp.route('/phone-numbers/<string:number_sid>', methods=['POST'])
@require_auth
def update_phone_number(number_sid):
    """Route/unroute a phone number to a specific SWML entry point.

    Body for ``assign``:
      ``{action: 'assign', target_mode?: str, target_queue_slug?: str}``
      Defaults: ``target_mode='ai_triage'``, no queue.

    Body for ``unassign``: ``{action: 'unassign'}``.
    """
    platform_only = _require_platform_admin()
    if platform_only:
        return jsonify(platform_only[0]), platform_only[1]

    data = request.get_json() or {}
    action = data.get('action')

    if action not in ('assign', 'unassign'):
        return jsonify({'error': 'action must be "assign" or "unassign"'}), 400

    base_url = get_base_url()
    # Both assign and unassign need a base_url. Assign points at a routing
    # SWML; unassign points at /api/swml/out-of-service (SignalWire rejects
    # an empty call_relay_script_url with 422).
    if not base_url:
        return jsonify({'error': 'PUBLIC_URL not configured. Cannot update phone number routing.'}), 400

    client = sw_client.get_client()

    try:
        if action == 'assign':
            target_mode = data.get('target_mode') or 'ai_triage'
            target_queue_slug = data.get('target_queue_slug')

            if target_mode not in VALID_PHONE_TARGET_MODES:
                return jsonify({
                    'error': f"target_mode must be one of: {', '.join(VALID_PHONE_TARGET_MODES)}"
                }), 400

            if target_mode in ('ai_specialist', 'human_direct'):
                if not target_queue_slug:
                    return jsonify({
                        'error': f"target_queue_slug is required for target_mode='{target_mode}'"
                    }), 400
                queue = Queue.query.filter_by(slug=target_queue_slug, is_active=True).first()
                if not queue:
                    return jsonify({
                        'error': f"Queue '{target_queue_slug}' not found or inactive"
                    }), 400
                if target_mode == 'ai_specialist' and not queue.ai_agent_route:
                    return jsonify({
                        'error': (
                            f"Queue '{target_queue_slug}' has no AI agent route configured. "
                            f"Pick another queue or use human_direct mode."
                        )
                    }), 400

            try:
                webhook_url = _compute_phone_routing_url(base_url, target_mode, target_queue_slug)
            except ValueError as ve:
                return jsonify({'error': str(ve)}), 400

            from app.services.fabric_sync import update_swml_webhook_for_phone
            # No status callback: neither of the number's status fields
            # reports calls answered by SWML (see fabric_sync).
            updated = client.phone_numbers.update(
                number_sid,
                call_handler='relay_script',
                call_relay_script_url=webhook_url,
            )

            # The Calling Handler (swml_webhook Fabric resource) holds its
            # own copy of the URL; update it too.
            handler_id = (updated or {}).get('calling_handler_resource_id')
            swml_wh_result = update_swml_webhook_for_phone(
                calling_handler_resource_id=handler_id,
                primary_request_url=webhook_url,
            )
            logger.info(
                f"Routed phone {number_sid} → mode={target_mode} "
                f"queue={target_queue_slug or '-'} url={webhook_url} "
                f"swml_webhook={handler_id} → {swml_wh_result.get('ok')}"
            )
            return jsonify({
                'success': True,
                'phone_number': {
                    'sid': number_sid,
                    'is_assigned': True,
                    'target_mode': target_mode,
                    'target_queue_slug': target_queue_slug,
                    'voice_url': webhook_url,
                },
                'message': 'Phone number routed',
            }), 200

        # Unassign. SignalWire rejects an empty call_relay_script_url with
        # 422 ("Call relay script url must be set"), so point the number at
        # a dedicated "out of service" SWML endpoint that plays a rejection
        # message and hangs up. _parse_phone_routing_from_url doesn't match
        # this path, so the number reads as is_assigned=False in the admin
        # UI.
        oos_url = f"{base_url}/api/swml/out-of-service"
        from app.services.fabric_sync import update_swml_webhook_for_phone
        updated = client.phone_numbers.update(
            number_sid,
            call_handler='relay_script',
            call_relay_script_url=oos_url,
        )
        # Also sync the Calling Handler (see the assign branch above).
        handler_id = (updated or {}).get('calling_handler_resource_id')
        update_swml_webhook_for_phone(
            calling_handler_resource_id=handler_id,
            primary_request_url=oos_url,
        )
        logger.info(f"Unrouted phone {number_sid} → out-of-service SWML")
        return jsonify({
            'success': True,
            'phone_number': {
                'sid': number_sid,
                'is_assigned': False,
                'target_mode': None,
                'target_queue_slug': None,
            },
            'message': 'Phone number unrouted from call center',
        }), 200

    except sw_client.SignalWireRestError as e:
        logger.error(f"Failed to update phone number {number_sid}: {e}")
        return safe_error('SignalWire API error', e, 502)
    except Exception as e:
        logger.error(f"Failed to update phone number {number_sid}: {e}")
        return safe_error('Failed to update phone number', e, 500)


@admin_bp.route('/webhook-url', methods=['GET'])
@require_auth
def get_webhook_url():
    """Return the backend's webhook URL that phone numbers should point to."""
    base_url = get_base_url()
    return jsonify({
        'webhook_url': f"{base_url}/api/swml/initial-call" if base_url else '',
        'is_configured': bool(base_url),
    }), 200


# =============================================================================
# Webhook Event Log
# =============================================================================

# Soft cap on page size to keep the payload small; the UI paginates on top.
_WEBHOOK_PAGE_LIMIT_DEFAULT = 50
_WEBHOOK_PAGE_LIMIT_MAX = 200


@admin_bp.route('/webhook-events', methods=['GET'])
@require_full_admin
def list_webhook_events():
    """List webhook events with optional filtering.

    @require_full_admin: raw webhook bodies are the least-filtered data in
    the product (every tenant's transcripts, numbers and global_data, and in
    older rows the install's own callback credentials). Hosted-demo
    visitors sit on the admin surface, so the coarse before_request gate is
    not enough here.

    Query params:
        event_type: Substring match against event_type (case-insensitive).
        call_id:    Filter to a specific Call.id.
        processed:  'true' / 'false' to filter by processed flag.
        page:       1-indexed page number (default 1).
        per_page:   Items per page, capped at _WEBHOOK_PAGE_LIMIT_MAX.

    Returns total + page metadata so the UI can paginate. The events
    are returned newest-first to match how a developer would scan a
    log in real time.
    """
    event_type_filter = (request.args.get('event_type') or '').strip()
    call_id_filter = request.args.get('call_id', type=int)
    processed_arg = request.args.get('processed')
    page = max(1, request.args.get('page', default=1, type=int) or 1)
    per_page = min(
        _WEBHOOK_PAGE_LIMIT_MAX,
        max(1, request.args.get('per_page', default=_WEBHOOK_PAGE_LIMIT_DEFAULT, type=int) or _WEBHOOK_PAGE_LIMIT_DEFAULT),
    )

    query = db.session.query(WebhookEvent)

    if event_type_filter:
        query = query.filter(WebhookEvent.event_type.ilike(f"%{event_type_filter}%"))
    if call_id_filter:
        query = query.filter(WebhookEvent.call_id == call_id_filter)
    if processed_arg in ('true', 'false'):
        query = query.filter(WebhookEvent.processed == (processed_arg == 'true'))

    total = query.count()
    events = (
        query.order_by(WebhookEvent.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return jsonify({
        'events': [e.to_dict() for e in events],
        'page': page,
        'per_page': per_page,
        'total': total,
        'has_more': (page * per_page) < total,
    }), 200


@admin_bp.route('/webhook-events/event-types', methods=['GET'])
@require_full_admin
def list_webhook_event_types():
    """Return distinct event_type values for the dropdown filter.

    Capped at 200 to bound the response. If a deployment has more distinct
    types than that, the UI's free-text filter still works.
    """
    rows = (
        db.session.query(WebhookEvent.event_type)
        .distinct()
        .order_by(WebhookEvent.event_type.asc())
        .limit(200)
        .all()
    )
    return jsonify({'event_types': [r[0] for r in rows if r[0]]}), 200

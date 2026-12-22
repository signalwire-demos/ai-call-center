"""
Call Fabric API endpoints for browser-based calling.
Handles subscriber token generation and subscriber management via the
canonical signalwire-sdk REST client.
"""

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required
from app.utils.jwt_utils import current_user_id
from app.utils.errors import safe_error
import logging

from app.services import signalwire_client as sw_client

logger = logging.getLogger(__name__)

fabric_bp = Blueprint('fabric', __name__)



_DUPLICATE_EMAIL_CODES = {'value_not_unique', 'not_unique_within_project'}


def _is_duplicate_email_error(err: sw_client.SignalWireRestError) -> bool:
    """Detect SignalWire's 'email already in use' error shape."""
    body = getattr(err, 'body', None) or {}
    if not isinstance(body, dict):
        return False
    for e in body.get('errors', []) or []:
        if e.get('code') in _DUPLICATE_EMAIL_CODES and e.get('attribute') == 'email':
            return True
    return False


def _flatten_subscriber(item):
    """A Fabric subscriber resource with its subscriber fields lifted to the
    top level.

    SignalWire returns subscribers (from list AND from create) as a Fabric
    resource wrapper: ``{id, display_name, type: 'subscriber', subscriber:
    {id, email, first_name, ...}}``. The top-level ``id`` is the resource id
    (what addresses and updates take); the email and names are only in the
    nested ``subscriber``.
    """
    nested = item.get('subscriber') if isinstance(item.get('subscriber'), dict) else {}
    flat = {**item}
    for k in ('email', 'username', 'first_name', 'last_name'):
        if nested.get(k) and not flat.get(k):
            flat[k] = nested.get(k)
    return flat


def _find_subscriber_by_email(email):
    """Return the subscriber resource dict for a given email, or None,
    flattened (``_flatten_subscriber``): the top-level `email` is always
    null, so we match against the nested field.
    """
    try:
        resp = sw_client.get_client().fabric.subscribers.list(page_size=100)
    except sw_client.SignalWireRestError as e:
        logger.error(f"Failed to list subscribers: {e}")
        return None
    items = resp.get('data', []) if isinstance(resp, dict) else resp
    for item in items:
        flat = _flatten_subscriber(item)
        if flat.get('email') == email:
            return flat
    return None


def _update_subscriber_password(subscriber_id, new_password):
    """Rotate an existing subscriber's password. True on success."""
    try:
        sw_client.get_client().fabric.subscribers.update(
            subscriber_id, password=new_password,
        )
        return True
    except sw_client.SignalWireRestError as e:
        logger.error(f"Failed to update subscriber password: {e}")
        return False


# Both the REST client and compose freeze credentials at process start:
# signalwire_client.get_client() caches its RestClient for the life of the
# worker, and an edited .env reaches a container only when it is recreated.
# "Reload the page" therefore cannot fix a credential mistake; say what does.
_CREDENTIAL_GUIDANCE = (
    'SignalWire refused to {what}. Check SIGNALWIRE_PROJECT_ID and '
    'SIGNALWIRE_API_TOKEN in .env (the token needs Fabric permissions), '
    'then recreate the backend so it picks them up: '
    '`docker compose up -d --force-recreate backend`.'
)


class SubscriberProvisionError(Exception):
    """SignalWire refused or failed a Fabric subscriber operation.

    Raised only for failures that originate upstream (a SignalWire REST
    error, or the platform reporting a subscriber it then cannot return), so
    the token endpoint can answer 502 with credential guidance while local
    faults (encryption, DB commit, malformed data) keep their 500 path.
    """


def _create_permanent_subscriber(user):
    """Create (or link to existing) a Fabric subscriber for the given user.

    Returns dict with id/username/password/address. Raises on failure.
    """
    import secrets
    from datetime import datetime

    password = secrets.token_urlsafe(32)

    payload = {
        "email": user.email,
        "password": password,
        "first_name": user.name.split()[0] if user.name else 'Agent',
        "last_name": user.name.split()[-1] if user.name and len(user.name.split()) > 1 else '',
        "display_name": user.name or f"Agent {user.id}",
        "job_title": "Call Center Agent",
        "metadata": {
            "user_id": user.id,
            "role": user.role,
            "department": "general",
        },
    }

    try:
        client = sw_client.get_client()
    except (ValueError, TypeError) as e:
        # RestClient refuses blank/malformed credentials at construction.
        raise SubscriberProvisionError(f"SignalWire client not configured: {e}") from e
    try:
        # Create returns the same wrapper shape as the list. Unflattened, the
        # username lookup below finds nothing and the new agent's softphone
        # fails with "Subscriber data missing username/email field".
        subscriber_data = _flatten_subscriber(client.fabric.subscribers.create(**payload))
    except sw_client.SignalWireRestError as e:
        if _is_duplicate_email_error(e):
            logger.info(f"Subscriber with email {user.email} already exists, linking...")
            existing = _find_subscriber_by_email(user.email)
            if not existing:
                raise SubscriberProvisionError("Subscriber exists but could not be found")
            if not _update_subscriber_password(existing.get('id'), password):
                raise SubscriberProvisionError("Failed to update existing subscriber password")
            subscriber_data = existing
            logger.info(f"Linked to existing subscriber: {existing.get('id')}")
        else:
            logger.error(f"Failed to create subscriber: {e}")
            raise SubscriberProvisionError(f"Failed to create subscriber: {e}") from e

    # The subscriber's token reference. SignalWire may use different field
    # names for it; the email works as the reference for tokens.
    username = (
        subscriber_data.get('username') or
        subscriber_data.get('name') or
        subscriber_data.get('alias') or
        subscriber_data.get('reference') or
        subscriber_data.get('email')  # Email works as reference for tokens
    )

    if not username:
        logger.error(f"Could not determine username from subscriber data: {subscriber_data}")
        raise Exception("Subscriber data missing username/email field")

    # Ask SignalWire for the subscriber's real Fabric address. The platform
    # creates one address per subscriber, slugged from its display_name
    # (e.g. "System Administrator" becomes "/private/system-administrator"),
    # and an address it did not create fails silently as a connect target.
    # Treat the format as opaque and read back what it made.
    subscriber_id = subscriber_data.get('id')
    fabric_address = f"/private/agent-{user.id}"  # Placeholder if the lookup fails.
    try:
        addrs_resp = sw_client.get_client().fabric.subscribers.list_addresses(subscriber_id)
        addr_list = addrs_resp.get('data', []) if isinstance(addrs_resp, dict) else addrs_resp
        if addr_list:
            first = addr_list[0]
            # `name` is the slug; build the /private/<name> form. If the
            # platform ever returns multi-channel addresses, the audio
            # channel string under `channels.audio` is the most precise.
            real_name = first.get('name')
            if real_name:
                fabric_address = f"/private/{real_name}"
            logger.info(
                f"Subscriber {subscriber_id}: real Fabric address resolved "
                f"to {fabric_address}"
            )
        else:
            logger.warning(
                f"Subscriber {subscriber_id} has no addresses yet: falling "
                f"back to fabricated agent-{user.id}. Re-run subscriber sync "
                f"after the platform materializes one."
            )
    except Exception as e:
        logger.error(
            f"Failed to list addresses for subscriber {subscriber_id}; "
            f"using fabricated /private/agent-{user.id}: {e}"
        )

    user.signalwire_subscriber_id = subscriber_id
    user.signalwire_username = username  # Keep original for token generation
    user.set_subscriber_password(password)  # Encrypted storage
    user.signalwire_address = fabric_address
    user.fabric_subscriber_created_at = datetime.utcnow()

    logger.info(f"Subscriber fabric address: {user.signalwire_address} (token ref: {username})")

    from app import db
    db.session.commit()

    logger.info(f"Created/linked permanent subscriber for user {user.id}: {subscriber_data.get('id')}")

    return {
        'id': subscriber_data.get('id'),
        'username': subscriber_data.get('username'),
        'password': password,
        'address': user.signalwire_address
    }


@fabric_bp.route('/token', methods=['POST'])
@jwt_required()
def get_subscriber_token():
    """
    Generate a Call Fabric subscriber token for the authenticated user.

    Two credential paths:
      - Tenancy mode, workspace-bound user (hosted-demo visitor): lease a
        seat from the shared subscriber pool (services/seat_lease) and mint
        against the seat's credentials. Seats are the concurrency cap: an
        exhausted pool answers 503 ``no_seats_available`` while the rest of
        the workspace stays usable.
      - Otherwise (clone-and-own users, platform users): the per-user path,
        which creates a permanent subscriber on first use and mints against
        the columns on the user row.
    """
    try:
        user_id = current_user_id()
        from app.models import User
        user = User.query.filter_by(id=user_id).first()

        if not user:
            return jsonify({'error': 'User not found'}), 404

        # Blank SIGNALWIRE_* values make RestClient() raise ValueError, which
        # would surface below as a generic 500. On a fresh install that is
        # the most common state of all, so name it before touching the API.
        if not sw_client.is_configured():
            return jsonify({
                'error': (
                    'SignalWire is not configured: SIGNALWIRE_SPACE, '
                    'SIGNALWIRE_PROJECT_ID and SIGNALWIRE_API_TOKEN must all be '
                    'set in .env. Fill them in, then recreate the backend: '
                    '`docker compose up -d --force-recreate backend`.'
                ),
                'code': 'signalwire_not_configured',
            }), 502

        from app.utils.demo_config import tenancy_mode_active
        if tenancy_mode_active() and user.workspace_id is not None:
            from app.hosted import hooks
            seat = hooks.acquire_seat(user)
            if seat is None:
                return jsonify({
                    'error': 'All live demo seats are busy right now. Please try again shortly.',
                    'code': 'no_seats_available',
                }), 503
            reference = seat.signalwire_username
            password = seat.get_subscriber_password()
            if not reference or not password:
                logger.error(f"Seat {seat.id} has subscriber ID but missing credentials")
                return jsonify({'error': 'Invalid subscriber credentials'}), 500
            subscriber_id = seat.signalwire_subscriber_id
            address = seat.signalwire_address
        else:
            if not user.signalwire_subscriber_id:
                logger.info(f"User {user_id} has no subscriber, creating one...")
                try:
                    subscriber = _create_permanent_subscriber(user)
                except SubscriberProvisionError as e:
                    # The likeliest cause on a fresh install is a wrong
                    # SIGNALWIRE_PROJECT_ID / SIGNALWIRE_API_TOKEN (SignalWire
                    # answers 401) or a token without Fabric scope. That is
                    # upstream configuration, not a server fault: say so, and
                    # answer 502 so it is not mistaken for a crash. Local
                    # faults (encryption, commit, malformed payloads) are not
                    # caught here and fall through to the 500 below.
                    logger.error(f"Failed to create subscriber: {e}")
                    return jsonify({
                        'error': _CREDENTIAL_GUIDANCE.format(
                            what='create a Call Fabric subscriber for this user'),
                        'code': 'signalwire_subscriber_create_failed',
                    }), 502
            else:
                logger.info(f"User {user_id} has existing subscriber: {user.signalwire_subscriber_id}")

            # Get permanent credentials
            reference = user.signalwire_username
            password = user.get_subscriber_password()

            if not reference or not password:
                logger.error(f"User {user_id} has subscriber ID but missing credentials")
                return jsonify({'error': 'Invalid subscriber credentials'}), 500
            subscriber_id = user.signalwire_subscriber_id
            address = user.signalwire_address

        # Mint the token with the seat's or the user's credentials.
        try:
            token_data = sw_client.get_client().fabric.tokens.create_subscriber_token(
                reference=reference,
                password=password,
            )
        except sw_client.SignalWireRestError as e:
            logger.error(f"Failed to get subscriber token: {e}")
            return jsonify({
                'error': _CREDENTIAL_GUIDANCE.format(what='mint a Call Fabric token') + (
                    " If the credentials are right, reset this user's "
                    "subscriber from Settings > User Management."),
                'code': 'signalwire_token_failed',
            }), 502

        logger.info(f"Generated token for permanent subscriber: {reference}")

        return jsonify({
            'token': token_data.get('token'),
            'expires_at': token_data.get('expires_at'),
            'reference': reference,
            'subscriber_id': subscriber_id,
            'address': address
        })

    except Exception as e:
        logger.error(f"Error generating subscriber token: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Error generating subscriber token', e, 500)


@fabric_bp.route('/subscriber/create', methods=['POST'])
@jwt_required()
def create_subscriber():
    """
    Manually create a permanent subscriber for the authenticated user.
    Optional: /token creates the subscriber on first use.
    """
    try:
        user_id = current_user_id()
        from app.models import User
        user = User.query.filter_by(id=user_id).first()

        if not user:
            return jsonify({'error': 'User not found'}), 404

        # Check if already has subscriber
        if user.signalwire_subscriber_id:
            return jsonify({
                'message': 'Subscriber already exists',
                'subscriber_id': user.signalwire_subscriber_id,
                'username': user.signalwire_username,
                'address': user.signalwire_address
            }), 200

        # Create permanent subscriber
        subscriber = _create_permanent_subscriber(user)

        return jsonify({
            'message': 'Subscriber created successfully',
            'subscriber_id': subscriber['id'],
            'username': subscriber['username'],
            'address': subscriber['address']
        }), 201

    except Exception as e:
        logger.error(f"Error creating subscriber: {e}")
        import traceback
        logger.error(traceback.format_exc())
        return safe_error('Error creating subscriber', e, 500)


@fabric_bp.route('/subscribers', methods=['GET'])
@jwt_required()
def list_subscribers():
    """List all subscribers (agents) in the space, with their real Fabric addresses.

    SignalWire slugs addresses from ``display_name`` (e.g. "System
    Administrator" becomes ``/private/system-administrator``), not from the
    username, and a connect verb aimed at an address the platform did not
    create fails silently. So the address comes from the User table, where
    the create path stored it as ``user.signalwire_address``. A subscriber
    with no matching User row (the DB and SignalWire have drifted) gets a
    per-subscriber ``list_addresses`` call instead.
    """
    from app.models import User
    from app.models.user import SUPERVISORY_ROLES
    # This returns every subscriber's email, Fabric address and metadata, so
    # it is limited to the supervisory roles (which include the hosted
    # 'visitor' role). A plain agent has no reason to enumerate the roster.
    _requester = User.find_by_id(current_user_id())
    if not _requester or (_requester.role or '') not in SUPERVISORY_ROLES:
        return jsonify({'error': 'Insufficient permissions'}), 403
    try:
        try:
            resp = sw_client.get_client().fabric.subscribers.list(page_size=100)
        except sw_client.SignalWireRestError as e:
            logger.error(f"Failed to list subscribers: {e}")
            return jsonify({'error': 'Failed to list subscribers'}), 500

        subscribers = resp.get('data', []) if isinstance(resp, dict) else resp

        # Build a lookup of subscriber_id -> signalwire_address from our DB
        # so we don't pay N+1 list_addresses calls in the happy path.
        sw_ids = [sub.get('id') for sub in subscribers if sub.get('id')]
        addr_by_sw_id = {}
        if sw_ids:
            users = User.query.filter(User.signalwire_subscriber_id.in_(sw_ids)).all()
            addr_by_sw_id = {
                u.signalwire_subscriber_id: u.signalwire_address
                for u in users
                if u.signalwire_address
            }

        client = sw_client.get_client()
        agents = []
        for sub in subscribers:
            if sub.get('metadata', {}).get('role') not in ['agent', 'supervisor']:
                continue
            sub_id = sub.get('id')
            address = addr_by_sw_id.get(sub_id)
            if not address and sub_id:
                # No User row for this subscriber: ask list_addresses. Slower,
                # and only needed when our DB and SignalWire have drifted.
                try:
                    addrs_resp = client.fabric.subscribers.list_addresses(sub_id)
                    addr_list = addrs_resp.get('data', []) if isinstance(addrs_resp, dict) else addrs_resp
                    if addr_list:
                        real_name = addr_list[0].get('name')
                        if real_name:
                            address = f"/private/{real_name}"
                except Exception as e:
                    logger.warning(
                        f"list_subscribers: list_addresses fallback failed "
                        f"for {sub_id}: {e}"
                    )
            if not address:
                # Omit the entry rather than emit a made-up address that
                # would fail silently when SWML runs.
                logger.warning(
                    f"list_subscribers: skipping {sub_id}: no resolvable "
                    f"Fabric address (DB lookup miss + list_addresses fallback failed)"
                )
                continue
            agents.append({
                'id': sub_id,
                'name': sub.get('display_name'),
                'email': sub.get('email'),
                'address': address,
                'status': sub.get('status', 'offline'),
                'metadata': sub.get('metadata', {}),
            })

        return jsonify({'agents': agents})

    except Exception as e:
        logger.error(f"Error listing subscribers: {e}")
        return safe_error('Error listing subscribers', e, 500)

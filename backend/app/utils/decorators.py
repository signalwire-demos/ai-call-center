from functools import wraps
from flask import request, jsonify, g
from app.models import User
from app.utils.jwt_utils import verify_token


def authenticate_request():
    """Resolve the request's ``Authorization: Bearer <token>`` to an active
    user. Returns ``(user, None)``, or ``(None, (response, 401))`` saying
    what was wrong. Every HTTP route that takes an access token goes
    through here, so the checks cannot drift apart.

    On success the user is on ``request.current_user`` and the request is
    scoped to their workspace: the user row is the authoritative binding.
    NULL (a platform-level user) leaves queries unscoped by design; a
    workspace id turns on the do_orm_execute filter for the rest of the
    request (see app/tenancy.py).
    """
    auth_header = request.headers.get('Authorization')
    if not auth_header:
        return None, (jsonify({'error': 'No authorization header'}), 401)

    # Exactly a scheme and one credential: anything after the token is
    # refused, not ignored.
    parts = auth_header.split()
    if len(parts) != 2:
        return None, (jsonify({'error': 'Invalid authorization header format'}), 401)
    token = parts[1]

    user_id = verify_token(token)
    if not user_id:
        return None, (jsonify({'error': 'Invalid or expired token'}), 401)

    user = User.find_by_id(user_id)
    if not user or not user.is_active:
        return None, (jsonify({'error': 'User not found or inactive'}), 401)

    request.current_user = user
    g.workspace_id = user.workspace_id
    return user, None


def require_auth(f):
    """Decorator to require authentication for a route."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        _user, refusal = authenticate_request()
        if refusal:
            return refusal
        return f(*args, **kwargs)

    return decorated_function


def require_role(*allowed_roles):
    """Decorator to require specific user roles. Goes below @require_auth.

    Usage:
        @require_auth
        @require_role('supervisor', 'admin')
        def protected_endpoint():
            ...
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not hasattr(request, 'current_user') or not request.current_user:
                return jsonify({'error': 'Authentication required'}), 401
            if request.current_user.role not in allowed_roles:
                return jsonify({
                    'error': 'Insufficient permissions',
                    'required_roles': list(allowed_roles),
                    'current_role': request.current_user.role
                }), 403
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def require_full_admin(f):
    """Refuse hosted-demo visitors on admin-management routes.

    The /api/admin/* blueprint gate admits both 'admin' and 'visitor' (see
    ``ADMIN_SURFACE_ROLES``) because a hosted visitor genuinely needs most of
    that surface to drive the demo: queues, knowledge base, agent routing,
    the webhook log. This decorator marks the subset they must not reach:
    anything that manages *users or credentials*, fires a server-side fetch at
    an operator-supplied URL, or bulk-deletes rows.

    Stack it under the route decorator on those handlers. Works with or without
    ``@require_auth``: the blueprint's ``before_request`` has already
    populated ``request.current_user`` by the time this runs.

    Deliberately a separate check from ``_require_platform_admin``: that one
    protects install-wide SignalWire state from *any* workspace-bound admin
    (clone-and-own included), this one protects a single workspace from its own
    anonymous owner.
    """
    from app.models.user import FULL_ADMIN_ROLES

    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = getattr(request, 'current_user', None)
        if user is None:
            return jsonify({'error': 'Authentication required'}), 401
        if (user.role or '') not in FULL_ADMIN_ROLES:
            return jsonify({
                'error': 'This action is not available in the hosted demo.',
                'code': 'admin_only',
                'current_role': user.role,
            }), 403
        return f(*args, **kwargs)

    return decorated_function


def require_permission(*required_flags):
    """Decorator requiring one or more capability flags. Goes below @require_auth.

    All listed flags must evaluate truthy for the current user (role defaults
    merged with per-user overrides). See User.effective_permissions().

    Usage:
        @require_auth
        @require_permission('can_listen_ai_calls')
        def monitor_ai_call():
            ...
    """
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if not hasattr(request, 'current_user') or not request.current_user:
                return jsonify({'error': 'Authentication required'}), 401
            missing = [
                flag for flag in required_flags
                if not request.current_user.has_permission(flag)
            ]
            if missing:
                return jsonify({
                    'error': 'Missing required permissions',
                    'required_permissions': list(required_flags),
                    'missing_permissions': missing,
                }), 403
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def validate_json(*expected_args):
    """Decorator to validate JSON request body."""
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if not request.is_json:
                return jsonify({'error': 'Content-Type must be application/json'}), 400

            data = request.get_json()
            if not data:
                return jsonify({'error': 'No JSON data provided'}), 400

            missing = [arg for arg in expected_args if arg not in data]
            if missing:
                return jsonify({'error': f'Missing required fields: {", ".join(missing)}'}), 400

            return f(*args, **kwargs)
        return wrapper
    return decorator
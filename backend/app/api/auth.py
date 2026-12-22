import os
from flask import request, jsonify
from app import db
from app.utils.errors import safe_error
from app.api import auth_bp
from app.models import User
from app.utils.jwt_utils import (
    decode_token,
    extra_claims_for_refresh,
    generate_tokens,
    verify_token,
)
from app.utils.decorators import authenticate_request, validate_json
from app.utils.demo_config import block_in_demo_mode, public_registration_enabled
from app.utils.rate_limit import rate_limit
import re


def _public_registration_enabled() -> bool:
    """Registration gate - see :func:`app.utils.demo_config.public_registration_enabled`.

    Lives there (not here) so ``GET /api/config/runtime`` can report the same
    answer the register endpoint enforces, and the login page can hide its
    signup link instead of sending people to a 403.
    """
    return public_registration_enabled()


@auth_bp.route('/register', methods=['POST'])
@block_in_demo_mode
@rate_limit('register', limit=5, window_seconds=60)
@validate_json('email', 'password')
def register():
    """Register a new user.

    Gated behind ALLOW_PUBLIC_REGISTRATION (default off). When disabled,
    returns 403 pointing the caller at /api/admin/users (the admin-managed
    creation path).
    """
    if not _public_registration_enabled():
        return jsonify({
            'error': 'Public registration is disabled',
            'detail': (
                'User accounts are created by an admin via /api/admin/users. '
                'Set ALLOW_PUBLIC_REGISTRATION=true in .env to enable this '
                'endpoint (recommended only behind your own captcha + rate-limit '
                'layer).'
            ),
        }), 403

    data = request.get_json()
    email = data.get('email').lower().strip()
    password = data.get('password')

    # Validate email format
    if not re.match(r'^[\w\.-]+@[\w\.-]+\.\w+$', email):
        return jsonify({'error': 'Invalid email format'}), 400

    # A public endpoint needs more than a length check: 12+ characters
    # with a letter and a digit or symbol.
    if len(password) < 12:
        return jsonify({'error': 'Password must be at least 12 characters long'}), 400
    from app.models.user import PASSWORD_MAX_BYTES
    if len(password.encode('utf-8')) > PASSWORD_MAX_BYTES:
        return jsonify({'error': f'Password must be at most {PASSWORD_MAX_BYTES} bytes'}), 400
    if not (re.search(r'[A-Za-z]', password) and re.search(r'\d|[^A-Za-z0-9]', password)):
        return jsonify({
            'error': 'Password must contain at least one letter and one digit or symbol',
        }), 400

    # Check if user exists
    if User.find_by_email(email):
        return jsonify({'error': 'Email already registered'}), 409

    # Create new user
    user = User(email=email)
    user.set_password(password)

    try:
        db.session.add(user)
        db.session.commit()

        # Generate tokens
        tokens = generate_tokens(user.id)

        return jsonify({
            'message': 'User registered successfully',
            'user': user.to_dict(),
            **tokens
        }), 201

    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Failed to register user'}), 500


@auth_bp.route('/login', methods=['POST'])
@rate_limit('login', limit=10, window_seconds=60)
@validate_json('email', 'password')
def login():
    """Login a user.

    Rate-limited per client IP. The hosted demo leaves this endpoint
    reachable (admins sign into the demo instance too), so it needs
    brute-force protection on the public internet.
    """
    data = request.get_json()
    email = data.get('email').lower().strip()
    password = data.get('password')

    # In hosted tenancy mode only platform users (workspace NULL, the
    # operator admin) may log in with a password. Visitor users have
    # unusable passwords, but colleague rows a visitor creates could carry
    # real ones, and email is only unique per workspace, so an unscoped
    # lookup could land on another tenant's row.
    from app.utils.demo_config import tenancy_mode_active
    query = User.query.filter_by(email=email)
    if tenancy_mode_active():
        query = query.filter(User.workspace_id.is_(None))
    user = query.first()
    if not user or not user.check_password(password):
        return jsonify({'error': 'Invalid email or password'}), 401

    # Check if user is active
    if not user.is_active:
        return jsonify({'error': 'Account is deactivated'}), 403

    # Generate tokens. wsid scopes queries for workspace-bound users;
    # platform users (workspace NULL) carry no wsid and stay unscoped.
    extra_claims = None
    if user.workspace_id is not None and user.workspace is not None:
        extra_claims = {'wsid': user.workspace.public_id}
    tokens = generate_tokens(user.id, extra_claims=extra_claims)

    return jsonify({
        'message': 'Login successful',
        'user': user.to_dict(),
        **tokens
    }), 200


@auth_bp.route('/refresh', methods=['POST'])
@validate_json('refresh_token')
def refresh():
    """Refresh access token using refresh token."""
    data = request.get_json()
    refresh_token = data.get('refresh_token')

    # Verify refresh token
    user_id = verify_token(refresh_token, token_type='refresh')
    if not user_id:
        return jsonify({'error': 'Invalid or expired refresh token'}), 401

    # Get user
    user = User.find_by_id(user_id)
    if not user or not user.is_active:
        return jsonify({'error': 'User not found or inactive'}), 401

    # Re-attach identity-scope claims (persona/epoch) from the validated
    # refresh payload. A bare re-mint would drop them, and the new access
    # token would skip the persona lease checks for its whole lifetime.
    payload = decode_token(refresh_token)
    if 'error' in payload:
        # Expired or invalidated since verify_token above: refuse rather
        # than mint a token without the claims.
        return jsonify({'error': 'Invalid or expired refresh token'}), 401
    tokens = generate_tokens(user.id, extra_claims=extra_claims_for_refresh(payload))

    return jsonify({
        'message': 'Token refreshed successfully',
        **tokens
    }), 200


@auth_bp.route('/me', methods=['GET'])
def get_current_user():
    """Get current user information."""
    user, refusal = authenticate_request()
    if refusal:
        return refusal

    return jsonify({
        'user': user.to_dict()
    }), 200


@auth_bp.route('/me/languages', methods=['PUT'])
def update_my_languages():
    """Self-serve: set the languages I speak (BCP-47 codes).

    Used by the routing layer to prefer language-matched agents.
    """
    user, refusal = authenticate_request()
    if refusal:
        return refusal

    data = request.get_json() or {}
    languages = data.get('languages')

    if not isinstance(languages, list) or not languages:
        return jsonify({'error': 'languages must be a non-empty list of BCP-47 strings'}), 400
    if not all(isinstance(l, str) and l for l in languages):
        return jsonify({'error': 'languages must contain non-empty strings'}), 400

    try:
        user.languages = languages
        db.session.commit()
        return jsonify({'user': user.to_dict()}), 200
    except Exception as e:
        db.session.rollback()
        return safe_error('Failed to update languages', e)
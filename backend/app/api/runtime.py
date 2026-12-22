"""Public runtime config the frontend reads on boot (no auth)."""
from flask import Blueprint, jsonify, request

from app.utils.demo_config import runtime_config

runtime_bp = Blueprint('runtime', __name__)


@runtime_bp.route('/config/runtime', methods=['GET'])
def get_runtime_config():
    """Unauthenticated by design - the login page needs it before any
    session exists. Never include secrets here.

    In hosted mode the extension can bind the request's session cookie to
    a workspace so that workspace's branding is served; read-only, so
    loading the landing page never extends a workspace's life.
    """
    from app.hosted import hooks
    ws_id = None
    try:
        ws_id = hooks.peek_workspace_id(request)
    except Exception:
        ws_id = None
    if ws_id is not None:
        from app.tenancy import workspace_context
        with workspace_context(ws_id):
            return jsonify(runtime_config())
    return jsonify(runtime_config())

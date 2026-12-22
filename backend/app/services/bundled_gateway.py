"""The bundled DemoShop gateway's login, kept equal on both sides.

The DemoShop gateway (``demo-mcp/``, compose service ``demo-mcp-gateway``)
checks HTTP Basic credentials from ``DEMO_MCP_USER`` / ``DEMO_MCP_PASSWORD``.
The External Tools connection that points at it keeps its own copy, which is
what the agents send. A migration seeds that copy once, so a ``.env`` that
sets the pair (``.env.example`` sets the user to mcpservice; production
requires a password), or a later change to it, would leave the gateway
refusing every DemoShop tool call.

At boot, every connection that points at the bundled gateway gets the login
the gateway checks. Compose gives the backend the same ``DEMO_MCP_*`` values
as the gateway; without a password the rows are left alone.
"""
import logging
import os

logger = logging.getLogger(__name__)

BUNDLED_GATEWAY_URL = 'http://demo-mcp-gateway:8100'


def bundled_gateway_login():
    """``(user, password)`` the bundled gateway checks, or None when the
    backend wasn't given the password. The user default is the gateway's own
    (``demo-mcp/gateway-config.json``)."""
    password = os.getenv('DEMO_MCP_PASSWORD') or ''
    if not password:
        return None
    return (os.getenv('DEMO_MCP_USER') or 'demo', password)


def sync_bundled_gateway_login():
    """Give every Basic-auth connection to the bundled gateway the login it
    checks, in every workspace. Returns how many rows changed."""
    login = bundled_gateway_login()
    if login is None:
        return 0
    from app import db
    from app.models import McpGatewayConfig
    from app.utils.secrets_box import decrypt_secret, encrypt_secret

    user, password = login
    changed = 0
    for row in McpGatewayConfig.query.filter_by(auth_type='basic').all():
        if (row.gateway_url or '').rstrip('/') != BUNDLED_GATEWAY_URL:
            continue
        if row.auth_user == user and decrypt_secret(row.auth_password_encrypted) == password:
            continue
        row.auth_user = user
        row.auth_password_encrypted = encrypt_secret(password)
        changed += 1
    if changed:
        db.session.commit()
        # Warning level: gunicorn's default config drops info.
        logger.warning('[bundled_gateway] %d DemoShop connection(s) now use the '
                       "gateway's login (DEMO_MCP_USER / DEMO_MCP_PASSWORD)", changed)
    return changed

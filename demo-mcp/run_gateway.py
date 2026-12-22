#!/usr/bin/env python3
"""Launch the SignalWire SDK's mcp-gateway with two upstream defects patched.

Both bugs live in the pip-installed SDK
(``signalwire/mcp_gateway/gateway_service.py``), not in this repo, so they are
corrected here at startup rather than by editing site-packages. This file
mirrors the SDK's own ``main()`` (build ``MCPGateway(config)``, call
``run()``) and only adds the two fixes. When the SDK fixes them, delete it
and put ``exec mcp-gateway -c ...`` back in entrypoint.sh.

1. ``/health`` is registered with no rate-limit exemption, so it draws on
   ``default_limits``. Our gateway-config.json allows "1000 per day" and
   "200 per hour"; the Dockerfile HEALTHCHECK polls every 30s, which is
   2880 requests/day. Unpatched, the container exhausts the bucket partway
   through each UTC day and reports unhealthy until the window rolls. The
   endpoint is exempted rather than the cap raised: raising the cap would
   only move the wall, leaving the liveness probe drawing on the same per-IP
   budget as the endpoints the cap exists for.

2. ``@app.errorhandler(Exception)`` catches ``werkzeug.HTTPException`` too and
   flattens it to ``500 {"error": "Internal server error"}``, so every 429,
   404 and 405 looks like a server fault (and (1) looks like a crash instead
   of a rate limit). Flask resolves handlers by walking the exception MRO and
   prefers the most specific registration, so an ``HTTPException`` handler
   wins over the SDK's broad ``Exception`` one regardless of registration
   order. Only the body and content type are rewritten, so ``Retry-After``,
   ``Allow`` and ``WWW-Authenticate`` survive untouched.

Serialisation uses stdlib ``json`` rather than ``app.json.dumps``: the latter
only exists on Flask >= 2.2, the SDK declares ``Flask>=2.0.0``, and nothing
here pins it. The payload is three plain fields and needs no app-aware
encoder.
"""
import argparse
import json
import sys

from werkzeug.exceptions import HTTPException

from signalwire.mcp_gateway.gateway_service import MCPGateway

HEALTH_RULE = '/health'


def find_health_view(app):
    """Resolve the health view through its URL rule, not its endpoint name.

    Matching on the endpoint name would break if the SDK renamed the function
    while keeping the route, a cosmetic upstream change that must not stop
    this gateway from starting. The URL is the part the Dockerfile HEALTHCHECK
    actually depends on, so it is the part worth matching.
    """
    for rule in app.url_map.iter_rules():
        if rule.rule == HEALTH_RULE:
            return app.view_functions.get(rule.endpoint)
    return None


def exempt_health_from_rate_limits(gateway) -> bool:
    """Take the liveness probe out of the per-IP request budget."""
    view = find_health_view(gateway.app)
    if view is None:
        return False
    gateway.limiter.exempt(view)
    return True


def install_http_exception_handler(gateway) -> None:
    """Report HTTP errors with their own status instead of 500."""

    @gateway.app.errorhandler(HTTPException)
    def handle_http_exception(error):
        response = error.get_response()
        response.data = json.dumps({
            'error': error.name,
            'description': error.description,
            'status': error.code,
        })
        response.content_type = 'application/json'
        return response


def build_gateway(config_path: str):
    gateway = MCPGateway(config_path)
    install_http_exception_handler(gateway)
    if not exempt_health_from_rate_limits(gateway):
        # Not fatal on purpose. If the SDK drops or moves the route, the
        # right failure is a gateway that still answers tool calls while its
        # healthcheck misbehaves, not one that refuses to boot and takes
        # the demo's External Tools with it. Loud enough to find in the logs,
        # because a silent miss lets defect (1) return on an SDK upgrade.
        print(
            '[demo-mcp] WARNING: no %s route found on the SDK gateway, so the '
            'rate-limit exemption was NOT applied. The Docker HEALTHCHECK '
            'polls that exact URL, so it will now 404 immediately and the '
            'container will report unhealthy from the start. Tool calls are '
            'unaffected. Re-check run_gateway.py against the installed SDK.'
            % HEALTH_RULE,
            file=sys.stderr, flush=True,
        )
        return gateway
    print('[demo-mcp] %s exempted from rate limits; '
          'HTTP errors keep their own status' % HEALTH_RULE, flush=True)
    return gateway


def main() -> int:
    parser = argparse.ArgumentParser(description='mcp-gateway launcher')
    parser.add_argument('-c', '--config', default='config.json',
                        help='Path to the gateway configuration file')
    args = parser.parse_args()

    build_gateway(args.config).run()
    return 0


if __name__ == '__main__':
    sys.exit(main())

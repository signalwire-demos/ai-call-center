#!/usr/bin/env python3
"""Integration check for run_gateway.py, run against the real SDK gateway.

    docker compose exec demo-mcp-gateway python /app/test_run_gateway.py

Not a unit test with a stubbed gateway object, on purpose. Both defects this
guards are properties of the SDK's own Flask app (which URL it exposes for
health, and which exception handlers it registers), so a fake would keep
passing after an SDK upgrade moved either one. That is the failure mode worth
catching: the bug returning silently on a `pip install -U`.

Plain script rather than pytest because this image installs neither pytest nor
a dev extra, and adding one to ship a demo gateway is not worth it. Exits
non-zero on failure so it can be wired into CI or a build smoke step as-is.
"""
import sys

CONFIG = '/app/gateway-config.json'

# Comfortably past both configured caps ("1000 per day", "200 per hour"), so
# an unexempted /health cannot pass this by luck.
HEALTH_CALLS = 1200

failures = []


def check(label, condition, detail=''):
    if condition:
        print('  ok   %s' % label)
    else:
        print('  FAIL %s %s' % (label, detail))
        failures.append(label)


def main() -> int:
    sys.path.insert(0, '/app')
    from run_gateway import build_gateway, find_health_view

    gateway = build_gateway(CONFIG)

    # Registered up front: Flask refuses new routes once a request has been
    # handled, and the health hammering below counts as one. The SDK does not
    # enable Flask-Limiter's rate-limit headers, so a real 429 from it may
    # carry no Retry-After at all. Raising one directly proves the handler
    # keeps the header when it is present, which is the part of the contract
    # this file owns.
    from werkzeug.exceptions import TooManyRequests

    @gateway.app.route('/__throttled_probe')
    def _throttled_probe():
        raise TooManyRequests(retry_after=42)

    client = gateway.app.test_client()

    print('health endpoint is exempt from the shared request budget:')
    codes = {}
    for _ in range(HEALTH_CALLS):
        code = client.get('/health').status_code
        codes[code] = codes.get(code, 0) + 1
    check('%d /health calls all returned 200' % HEALTH_CALLS,
          codes == {200: HEALTH_CALLS}, 'got %r' % codes)

    print('HTTP errors keep their own status instead of becoming 500:')
    not_found = client.get('/definitely-not-a-route')
    check('unknown route -> 404', not_found.status_code == 404,
          'got %d' % not_found.status_code)
    check('404 body names the error',
          (not_found.get_json() or {}).get('status') == 404,
          'got %r' % not_found.get_json())

    wrong_method = client.post('/health')
    check('wrong method -> 405', wrong_method.status_code == 405,
          'got %d' % wrong_method.status_code)
    # Rewriting the body must not cost the headers werkzeug set. Allow is the
    # one a client needs on a 405, and it is set by the same machinery that
    # sets Retry-After on a 429.
    check('405 keeps its Allow header',
          bool(wrong_method.headers.get('Allow')),
          'headers=%r' % dict(wrong_method.headers))

    print('a 429 keeps its status AND its Retry-After:')
    throttled = client.get('/__throttled_probe')
    check('synthetic 429 -> 429', throttled.status_code == 429,
          'got %d' % throttled.status_code)
    check('429 keeps Retry-After: 42',
          throttled.headers.get('Retry-After') == '42',
          'got %r' % throttled.headers.get('Retry-After'))
    check('429 body is our JSON shape',
          (throttled.get_json() or {}).get('status') == 429,
          'got %r' % throttled.get_json())

    print('the SDK still exposes the route we exempt:')
    check('a view is registered for /health',
          find_health_view(gateway.app) is not None)

    if failures:
        print('\n%d check(s) FAILED: %s' % (len(failures), ', '.join(failures)))
        return 1
    print('\nall checks passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())

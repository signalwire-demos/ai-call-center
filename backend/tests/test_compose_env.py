"""Every setting .env.example documents for the backend reaches the backend.

docker-compose passes each variable to a container by name; one the backend
reads but compose never passes is silently ignored. For example, the README
has a stranger create the agent-conference resource and set its address in
AGENT_CONFERENCE_RESOURCE; if compose didn't pass it, any address but the
default would leave every agent unable to join a call.

Reads the repo's compose file, so it runs on a checkout (python -m pytest
backend/tests/test_compose_env.py); inside the backend container only
backend/ is mounted and it skips.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / 'docker-compose.yml'
PROD_COMPOSE = ROOT / 'docker-compose.prod.yml'
# Deliberately not passed by the production compose file.
NOT_IN_PRODUCTION = {
    'TESTING_HARNESS_ENABLED',  # places real calls and grades them; dev only
}
ENV_EXAMPLE = ROOT / '.env.example'
BACKEND_APP = ROOT / 'backend' / 'app'

pytestmark = pytest.mark.skipif(not COMPOSE.exists(), reason='needs the repo checkout (compose file)')

_READ = re.compile(r"""os\.(?:getenv|environ\.get)\(\s*['"]([A-Z][A-Z0-9_]+)['"]|os\.environ\[\s*['"]([A-Z][A-Z0-9_]+)['"]""")


def _documented():
    names = set()
    for line in ENV_EXAMPLE.read_text(encoding='utf-8').splitlines():
        match = re.match(r'^([A-Z][A-Z0-9_]+)=', line.strip())
        if match:
            names.add(match.group(1))
    return names


def _read_by_backend():
    names = set()
    for path in BACKEND_APP.rglob('*.py'):
        for match in _READ.finditer(path.read_text(encoding='utf-8')):
            names.add(match.group(1) or match.group(2))
    return names


def _environment(service, compose=COMPOSE):
    import yaml
    env = yaml.safe_load(compose.read_text(encoding='utf-8'))['services'][service].get('environment') or {}
    if isinstance(env, list):
        return dict(item.split('=', 1) if '=' in item else (item, None) for item in env)
    return env


def _passed_to(service, compose=COMPOSE):
    return set(_environment(service, compose))


def test_every_documented_backend_setting_reaches_the_backend():
    missing = (_documented() & _read_by_backend()) - _passed_to('backend')
    assert not missing, f'documented and read by the backend but never passed by compose: {sorted(missing)}'


def test_the_production_compose_passes_them_too():
    # A setting docker-compose.prod.yml doesn't pass does nothing in
    # production, however it is set in .env.
    missing = (_documented() & _read_by_backend()) - _passed_to('backend', PROD_COMPOSE) - NOT_IN_PRODUCTION
    assert not missing, f'documented and read by the backend but not passed by the production compose: {sorted(missing)}'


@pytest.mark.parametrize('compose', [COMPOSE, PROD_COMPOSE], ids=lambda p: p.name)
def test_the_backend_gets_the_demoshop_login_the_gateway_checks(compose):
    # The backend sets this pair on the bundled External Tools connection; a
    # different default on either side and every DemoShop tool call is a 401.
    backend, gateway = _environment('backend', compose), _environment('demo-mcp-gateway', compose)
    for name in ('DEMO_MCP_USER', 'DEMO_MCP_PASSWORD'):
        assert backend.get(name) == gateway.get(name), name


def test_the_template_does_not_ship_a_placeholder_conference_address():
    # Passed through, a placeholder would break every agent's join for
    # anyone who hasn't created the resource yet; the default works when the
    # resource is named as the README says.
    value = next(line.split('=', 1)[1].strip() for line in ENV_EXAMPLE.read_text(encoding='utf-8').splitlines()
                 if line.startswith('AGENT_CONFERENCE_RESOURCE='))
    assert value == '/public/agent-conference-swml'


def _read_anywhere():
    """Every variable name some code or config in the repo mentions (docs and
    the template itself excluded)."""
    text = []
    for pattern in ('*.py', '*.ts', '*.tsx', '*.js', '*.yml', '*.yaml', '*.conf', '*.sh', 'Dockerfile*', 'Makefile'):
        for path in ROOT.rglob(pattern):
            parts = path.relative_to(ROOT).parts
            # Hidden dirs hold worktrees and scratch copies, not this checkout.
            if any(part.startswith('.') for part in parts[:-1]) or                     set(parts) & {'node_modules', 'venv', 'dist', 'private', '__pycache__'} or                     path.name == Path(__file__).name:
                continue
            try:
                text.append(path.read_text(encoding='utf-8', errors='ignore'))
            except OSError:
                pass
    return '\n'.join(text)


def test_every_documented_setting_is_read_by_something():
    # .env.example listed variables nothing reads (REDIS_PASSWORD looked like
    # it secured Redis; ENABLE_CALL_RECORDING looked like it turned recording
    # off): a stranger set them and nothing changed.
    code = _read_anywhere()
    unread = sorted(name for name in _documented() if not re.search(rf'\b{name}\b', code))
    assert not unread, f'documented in .env.example but read by nothing: {unread}'

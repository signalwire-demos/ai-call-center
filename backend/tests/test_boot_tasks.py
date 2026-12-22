"""Only the server starts the background tasks.

wsgi.py (what gunicorn loads) asks for them; create_app() alone does not
start them. Otherwise a script (reset_password.py, create_admin.py), the
flask CLI, or a ``docker exec`` that builds the app to look something up
would run a second watchdog, re-sync the account's webhook URLs to whatever
its own environment says, and leave Redis singleton locks behind when it
exits.

The load runs in a subprocess, with every starter replaced by a recorder, so
a broken test can't start a real Fabric sync.
"""
import inspect
import json
import os
import subprocess
import sys

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PROBE = r"""
import json, sys
sys.path.insert(0, %(backend)r)
started = []
def record(name):
    return lambda *a, **k: started.append(name)
import app.services.callcenter_socketio as cc
import app.services.agent_sockets as sockets
import app.services.call_watchdog as watchdog
import app.services.fabric_sync as fabric_sync
import app.services.workspace_provision as provision
import app.services.knowledge_seed as knowledge_seed
import app.services.kb_index as kb_index
cc.start_queue_monitor = record('queue_monitor')
sockets.start_heartbeat = record('socket_heartbeat')
watchdog.start = record('watchdog')
fabric_sync.sync_all = record('fabric_sync')
provision.ensure_default_workspace = record('default_workspace')
knowledge_seed.seed_template_knowledge = record('knowledge_seed')
kb_index.start_template_indexing = record('kb_indexing')
from app import create_app
create_app()
print('STARTED=' + json.dumps(started))
"""


def test_create_app_starts_nothing_unless_asked():
    from app import create_app
    assert inspect.signature(create_app).parameters['boot_tasks'].default is False


def test_the_server_entry_asks_for_the_background_tasks(monkeypatch):
    """Loading wsgi.py, the module gunicorn serves (``wsgi:app``), asks
    create_app for the background tasks and serves the app it gets back.
    create_app is replaced by a recorder, so nothing starts."""
    import runpy

    import app as app_package

    real = app_package.create_app
    served = object()
    asked = []

    def recorder(*args, **kwargs):
        bound = inspect.signature(real).bind(*args, **kwargs)
        bound.apply_defaults()
        asked.append(bound.arguments)
        return served

    monkeypatch.setattr(app_package, 'create_app', recorder)
    entry = runpy.run_path(os.path.join(BACKEND, 'wsgi.py'), run_name='wsgi_under_test')

    assert [arguments['boot_tasks'] for arguments in asked] == [True]
    assert entry['app'] is served


@pytest.mark.skipif(not os.getenv('DATABASE_URL'), reason='loads the real app: needs its database')
def test_a_script_loading_the_app_starts_no_background_task():
    env = {k: v for k, v in os.environ.items() if k != 'SKIP_BOOT_TASKS'}
    result = subprocess.run([sys.executable, '-c', PROBE % {'backend': BACKEND}],
                            capture_output=True, text=True, timeout=120, env=env, cwd=BACKEND)
    line = next((ln for ln in result.stdout.splitlines() if ln.startswith('STARTED=')), None)
    assert line is not None, result.stderr[-2000:]
    assert json.loads(line[len('STARTED='):]) == []

"""The hosted seam (app/hosted.py) in the public build.

The workspace-bound branch of GET /api/admin/phone-numbers runs in the public
build, and ``install_extension`` treats only the extension's own absence as
"extension absent": any other ImportError is raised, or a hosted deployment
whose extension failed to import would silently start as the public build
(no visitor protections).
"""
import sys
import types
from pathlib import Path

import pytest
from flask import Flask, request

from app import hosted
from app.api import admin as admin_api


def test_workspace_admin_phone_numbers_is_read_only_view(monkeypatch):
    app = Flask(__name__)
    app.config.update(TESTING=True)
    with app.test_request_context('/api/admin/phone-numbers'):
        request.current_user = types.SimpleNamespace(workspace_id=7)
        # Bypass require_auth (token/DB): the branch under test is the body.
        resp = admin_api.list_phone_numbers.__wrapped__()
    body = resp.get_json()
    assert body['read_only'] is True
    assert body['phone_numbers'] == []
    assert body['entry_numbers'] == []          # public default: no demo numbers
    assert body['verified'] is False            # public default verify_status


def test_install_extension_absent_package_is_public_build(monkeypatch):
    monkeypatch.delitem(sys.modules, 'callcenter_demo', raising=False)
    monkeypatch.setattr(sys, 'path', [p for p in sys.path if 'callcenter_demo' not in p])
    # Make sure the name cannot be found even if the overlay is mounted.
    monkeypatch.setitem(sys.modules, 'callcenter_demo', None)
    assert hosted.install_extension(Flask(__name__)) is False


def test_install_extension_broken_import_propagates(monkeypatch, tmp_path):
    pkg = tmp_path / 'callcenter_demo'
    pkg.mkdir()
    (pkg / '__init__.py').write_text('import this_dependency_does_not_exist\n')
    monkeypatch.delitem(sys.modules, 'callcenter_demo', raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError) as excinfo:
        hosted.install_extension(Flask(__name__))
    assert excinfo.value.name == 'this_dependency_does_not_exist'
    monkeypatch.delitem(sys.modules, 'callcenter_demo', raising=False)


def test_install_extension_empty_folder_is_public_build(monkeypatch, tmp_path):
    """The empty mount point the operator overlay leaves under ./backend
    imports as a namespace package with no install(); booting must not crash
    (it is what switching the overlay off leaves)."""
    (tmp_path / 'callcenter_demo').mkdir()
    monkeypatch.delitem(sys.modules, 'callcenter_demo', raising=False)
    # The real add-on, when the demo overlay mounts it next to app/, would be
    # found before the empty folder: leave only the empty one importable.
    monkeypatch.setattr(sys, 'path', [str(tmp_path)] + [
        p for p in sys.path if not (Path(p or '.') / 'callcenter_demo' / '__init__.py').exists()])
    assert hosted.install_extension(Flask(__name__)) is False
    monkeypatch.delitem(sys.modules, 'callcenter_demo', raising=False)

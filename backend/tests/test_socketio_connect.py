"""Socket.IO CONNECT must actually run its handler, not just complete a handshake.

Flask 3.1 made ``RequestContext.session`` a read-only property.
Flask-SocketIO 5.5.1 assigns ``ctx.session`` in ``_handle_event``, so with
Flask 3.1.3 every CONNECT raises::

    AttributeError: property 'session' of 'RequestContext' object has no setter

Nothing surfaces it. python-socketio's ``run_handler`` swallows the exception
as a logged "message handler error", the HTTP layer stays 200, and the
engine.io handshake still returns a sid, so a transport-level probe
(``GET /socket.io/?EIO=4&transport=polling``) passes while every room join
silently fails and all realtime is dead app-wide: no ``call_update``, no
``queue_update``, no ``demo_phone_verified``.

A handshake proves the transport, not that the connect handler ran, so these
tests assert on handler side effects.
"""
import re

import flask
import pytest
from flask import Flask
from flask_socketio import SocketIO, emit


@pytest.fixture()
def sio_app():
    app = Flask(__name__)
    app.config.update(SECRET_KEY='test-secret', TESTING=True)
    sio = SocketIO(app, async_mode='threading')
    calls = {'connects': 0, 'errors': []}

    @sio.on('connect')
    def _on_connect(auth=None):
        # manage_session defaults True, which is the path that touches
        # ctx.session / ctx._session, the line that raises on a bad pairing.
        try:
            flask.session['touched'] = True
            calls['connects'] += 1
        except Exception as exc:  # noqa: BLE001
            calls['errors'].append(repr(exc))
            raise

    @sio.on('ping_me')
    def _on_ping(data=None):
        emit('pong_back', {'ok': True})

    return app, sio, calls


def test_connect_handler_actually_runs(sio_app):
    """CONNECT can complete at transport level while the handler blows up, so
    assert the handler body ran to completion."""
    app, sio, calls = sio_app
    client = sio.test_client(app)

    assert client.is_connected(), 'socket did not connect'
    assert not calls['errors'], f"connect handler raised: {calls['errors']}"
    assert calls['connects'] == 1, (
        'connect handler did not complete: this is the Flask 3.1 / '
        'Flask-SocketIO ctx.session incompatibility'
    )
    client.disconnect()


def test_session_write_in_connect_does_not_raise(sio_app):
    """Narrowest form: writing flask.session inside a CONNECT handler is what
    assigns ctx.session and hits the missing setter."""
    app, sio, calls = sio_app
    client = sio.test_client(app)
    assert calls['errors'] == []
    client.disconnect()


def test_events_round_trip_after_connect(sio_app):
    """A failed CONNECT also breaks everything downstream, so prove an event
    survives the round trip rather than only checking connection state."""
    app, sio, _ = sio_app
    client = sio.test_client(app)
    client.emit('ping_me', {})
    received = client.get_received()
    assert any(r['name'] == 'pong_back' for r in received), (
        f'no pong_back in {[r["name"] for r in received]}'
    )
    client.disconnect()


def test_flask_socketio_does_not_assign_readonly_session_attr():
    """Guard the dependency pin itself.

    Flask >= 3.1.3 exposes ``RequestContext._session``; a Flask-SocketIO that
    only knows how to assign the public ``session`` attribute cannot work with
    it. Fails loudly if requirements.txt ever moves back to such a version.
    The tests above prove a real connect on whatever is installed; this one
    names the pairing to pin.
    """
    from importlib.metadata import version

    def installed(package):
        return tuple(int(part) for part in re.findall(r'\d+', version(package))[:3])

    if installed('flask') >= (3, 1, 3):
        assert installed('flask-socketio') >= (5, 6, 1), (
            'Flask-SocketIO assigns ctx.session, which Flask >= 3.1.3 makes '
            'read-only. Pin Flask-SocketIO >= 5.6.1.'
        )

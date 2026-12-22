"""Exception text must not reach the browser.

The frontend renders ``data.error`` verbatim in a toast, so a reply built by
interpolating the exception (``f'Failed to take call: {str(e)}'``) puts
whatever a library wrote on screen: a SQLAlchemy error carries the failing
statement, a requests error carries the URL it called (which in this
codebase can carry basic-auth credentials).

``safe_error`` splits the two audiences: the exception and its traceback go to
the log under a short reference, the client gets the sentence the handler
already wrote with that reference appended. "It said Failed to take call (ref
3f9a1c02)" is one grep from the real error, whereas a truncated psycopg2
message in a toast is not. It is appended to ``error`` rather than sent as a
sibling field because the frontend interceptor only reads ``data.error``; a
separate key would be correct and invisible.
"""
import logging

import pytest
from flask import Flask

from app.utils.errors import register_error_handlers, safe_error


@pytest.fixture()
def app():
    app = Flask(__name__)
    app.config.update(TESTING=True)
    return app


SECRET = 'psycopg2 could not connect to postgres://wh_user:hunter2@db:5432'


# ------------------------------------------------------------- safe_error

def test_the_caller_gets_the_message_and_a_reference(app):
    with app.test_request_context():
        response, status = safe_error('Failed to take call', RuntimeError(SECRET))
        body = response.get_json()

    assert status == 500
    assert len(body['ref']) == 8
    # The ref is appended to `error`, not left as a sibling field: the
    # frontend interceptor only ever reads data.error, so a separate key
    # would be correct and invisible.
    assert body['error'] == f"Failed to take call (ref {body['ref']})"


def test_the_exception_text_never_reaches_the_caller(app):
    with app.test_request_context():
        response, _ = safe_error('Failed to take call', RuntimeError(SECRET))
        body = response.get_json()

    serialised = str(body)
    assert 'hunter2' not in serialised
    assert 'psycopg2' not in serialised
    assert SECRET not in serialised


def test_the_exception_does_reach_the_log_with_the_same_reference(app, caplog):
    with app.test_request_context(), caplog.at_level(logging.ERROR):
        response, _ = safe_error('Failed to take call', RuntimeError(SECRET))
        ref = response.get_json()['ref']

    logged = caplog.text
    assert ref in logged, 'the reference is useless if it is not in the log'
    assert SECRET in logged


def test_each_call_gets_its_own_reference(app):
    with app.test_request_context():
        first, _ = safe_error('boom', RuntimeError('a'))
        second, _ = safe_error('boom', RuntimeError('b'))

    assert first.get_json()['ref'] != second.get_json()['ref']


def test_the_status_is_the_callers_to_choose(app):
    with app.test_request_context():
        _, status = safe_error('Nope', RuntimeError('x'), 502)
    assert status == 502


def test_it_works_with_no_exception_at_all(app):
    with app.test_request_context():
        response, status = safe_error('Just broken')
    body = response.get_json()
    assert status == 500
    assert body['error'].startswith('Just broken (ref ')


# ------------------------------------------------- the app-level handlers

def _wired(app):
    register_error_handlers(app)

    @app.route('/boom')
    def _boom():
        raise RuntimeError(SECRET)

    return app.test_client()


def test_an_unhandled_exception_becomes_a_generic_500(app):
    """Registered on 500, not on Exception, so PROPAGATE_EXCEPTIONS still
    applies. Turning it off here is what a deployed app looks like."""
    app.config.update(PROPAGATE_EXCEPTIONS=False)
    client = _wired(app)
    response = client.get('/boom')

    assert response.status_code == 500
    body = response.get_json()
    assert body is not None, 'must stay JSON; a frontend cannot parse an HTML error page'
    assert 'hunter2' not in str(body)
    assert body['ref']


def test_a_real_failure_still_propagates_under_testing(app):
    """The reason this is an errorhandler(500) and not errorhandler(Exception).

    An Exception handler is found before Flask applies PROPAGATE_EXCEPTIONS,
    so it swallows the error in TESTING and DEBUG too, turning a genuine test
    failure into a tidy 500 and hiding it. This test fails loudly if someone
    widens the registration.
    """
    client = _wired(app)
    with pytest.raises(RuntimeError):
        client.get('/boom')


def test_a_405_keeps_the_headers_werkzeug_set(app):
    """Only the body is replaced. Rebuilding the response from scratch drops
    Allow, Retry-After and WWW-Authenticate."""
    client = _wired(app)
    response = client.post('/boom')
    assert response.headers.get('Allow')


def test_a_404_keeps_its_own_status(app):
    """Flattening HTTP errors into 500 (as the bundled MCP gateway does)
    makes a rate limit indistinguishable from a crash."""
    client = _wired(app)
    response = client.get('/no-such-route')

    assert response.status_code == 404
    assert response.get_json()['status'] == 404


def test_a_405_keeps_its_own_status(app):
    client = _wired(app)
    response = client.post('/boom')

    assert response.status_code == 405
    assert response.get_json()['status'] == 405

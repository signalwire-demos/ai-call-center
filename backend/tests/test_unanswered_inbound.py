"""An inbound call whose answer document could not be built is closed.

The route records the call as answered by the AI, then builds the document
that answers it. When that fails, SignalWire gets an error and nothing
answers, so the call is closed rather than left in Active Calls as an AI
call until the watchdog's three-hour cap.
"""
import pytest

from app import db
from app.api import swml
from app.services import call_watchdog

from test_end_reason_classification import _make_call, app  # noqa: F401  (fixture)


def _run(app, view, sid, marked=None):
    from flask import g
    with app.test_request_context('/api/swml/initial-call', method='POST',
                                  json={'call': {'call_id': sid}}):
        if marked is not None:
            g.marked_answered_call_id = marked
        return swml._closes_the_call_if_no_answer_is_sent(view)()


def test_a_call_that_got_no_answer_document_is_closed_as_failed(app, monkeypatch):
    call = _make_call(status='ai_active')
    db.session.commit()
    sid = call.signalwire_call_sid
    closed = []
    monkeypatch.setattr(call_watchdog, 'reap_call',
                        lambda c, **kw: closed.append((c.id, kw)))

    def view():
        raise RuntimeError('no public URL')

    call_id = call.id
    with pytest.raises(RuntimeError):
        _run(app, view, sid, marked=call_id)
    assert closed == [(call_id, {'final_status': 'failed', 'end_leg': False})]


def test_a_request_that_fails_does_not_close_a_call_another_request_is_answering(app, monkeypatch):
    """Two requests for one call can overlap. The one that fails never
    marked the call answered itself, so the call is the other's."""
    call = _make_call(status='ai_active')
    db.session.commit()
    sid = call.signalwire_call_sid
    closed = []
    monkeypatch.setattr(call_watchdog, 'reap_call', lambda c, **kw: closed.append(c.id))

    def view():
        raise RuntimeError('duplicate call id')

    with pytest.raises(RuntimeError):
        _run(app, view, sid)
    assert closed == []


def test_a_call_that_was_answered_is_left_alone(app, monkeypatch):
    call = _make_call(status='ai_active')
    db.session.commit()
    sid = call.signalwire_call_sid
    closed = []
    monkeypatch.setattr(call_watchdog, 'reap_call', lambda c, **kw: closed.append(c.id))
    assert _run(app, lambda: 'document', sid) == 'document'
    assert closed == []


def test_an_error_before_the_call_was_marked_answered_closes_nothing(app, monkeypatch):
    call = _make_call(status='waiting')
    db.session.commit()
    sid = call.signalwire_call_sid
    closed = []
    monkeypatch.setattr(call_watchdog, 'reap_call', lambda c, **kw: closed.append(c.id))

    def view():
        raise RuntimeError('early')

    with pytest.raises(RuntimeError):
        _run(app, view, sid)
    assert closed == []

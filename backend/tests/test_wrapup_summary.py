"""The end-of-call summary SignalWire sends for a human leg goes into the
call's wrap-up notes: once per session end, and only from a final event.
"""
from app import db
from app.models import Call

from test_call_record import rec_app  # noqa: F401  (fixture)


def _summary(text, ended=1730000000):
    channel = {'call_id': 'caller-leg-1'}
    if ended is not None:
        channel['call_end_date'] = ended
    return {'call_info': {'call_id': 'caller-leg-1'}, 'channel_data': channel,
            'conversation_summary': text}


def _fold(data):
    from app.api.webhooks import _apply_ai_wrapup_summary, _extract_conversation_summary
    _apply_ai_wrapup_summary(data, _extract_conversation_summary(data))


def _notes(rec_app):
    db.session.expire_all()
    return Call.query.get(rec_app.call.id).agent_notes


def test_an_event_with_no_end_date_is_not_the_final(rec_app):
    # Read as final, an interim summary would be written as the wrap-up.
    _fold(_summary('Partial summary so far.', ended=None))
    assert not _notes(rec_app)
    _fold(_summary('Partial summary so far.', ended=0))
    assert not _notes(rec_app)


def test_a_final_sent_again_reworded_replaces_the_first(rec_app):
    _fold(_summary('Caller asked about a refund; agent approved it.'))
    _fold(_summary('The agent approved the refund the caller asked about.'))
    assert _notes(rec_app) == 'The agent approved the refund the caller asked about.'


def test_a_later_sessions_final_is_added(rec_app):
    _fold(_summary('First agent took the order details.', ended=1730000000))
    _fold(_summary('Second agent confirmed the shipping date.', ended=1730000600))
    notes = _notes(rec_app)
    assert 'First agent took the order details.' in notes
    assert 'Second agent confirmed the shipping date.' in notes


def test_the_same_final_twice_is_folded_once(rec_app):
    _fold(_summary('Caller asked about a refund.'))
    _fold(_summary('Caller asked about a refund.'))
    assert _notes(rec_app) == 'Caller asked about a refund.'


def test_correcting_one_session_leaves_another_that_contains_it(rec_app):
    # Replacing by text changed session B too when B's summary held A's.
    _fold(_summary('Refund approved.', ended=1730000000))
    _fold(_summary('Refund approved. Replacement shipped.', ended=1730000600))
    _fold(_summary('Refund declined.', ended=1730000000))
    notes = _notes(rec_app)
    assert notes.startswith('Refund declined.')
    assert notes.endswith('Refund approved. Replacement shipped.')


def test_the_ai_triage_note_stays_ahead_of_the_summaries(rec_app):
    rec_app.call.agent_notes = 'Caller wants a refund (AI triage).'
    db.session.commit()
    _fold(_summary('Agent approved the refund.'))
    _fold(_summary('The agent approved the refund.'))
    assert _notes(rec_app) == ('Caller wants a refund (AI triage).\n\n'
                               'After handoff to a human agent: The agent approved the refund.')


def test_notes_added_after_a_summary_are_kept(rec_app):
    # A post-prompt added an assessment after the first summary; the next
    # fold rebuilt from the earlier notes and dropped it.
    _fold(_summary('Agent approved the refund.'))
    call = Call.query.get(rec_app.call.id)
    call.agent_notes += '\n\nAI assessment: customer satisfied.'
    db.session.commit()
    _fold(_summary('The agent approved the refund.'))
    notes = _notes(rec_app)
    assert 'AI assessment: customer satisfied.' in notes
    # The summary kept its session: corrected, not added beside the old one.
    assert 'Agent approved the refund.' not in notes
    assert notes.count('approved the refund') == 1
    # A replay changes nothing.
    _fold(_summary('The agent approved the refund.'))
    assert _notes(rec_app) == notes


def test_a_summary_appended_while_redis_was_away_is_kept(rec_app, monkeypatch):
    from app.services import redis_service
    _fold(_summary('Session one.', ended=1730000000))
    working = redis_service.get_redis_client
    monkeypatch.setattr(redis_service, 'get_redis_client', lambda: None)
    _fold(_summary('Session two.', ended=1730000600))
    monkeypatch.setattr(redis_service, 'get_redis_client', working)
    _fold(_summary('Session three.', ended=1730001200))
    notes = _notes(rec_app)
    assert all(part in notes for part in ('Session one.', 'Session two.', 'Session three.'))

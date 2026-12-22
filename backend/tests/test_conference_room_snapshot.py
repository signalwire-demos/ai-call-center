"""Who a page joining a call's conference room is told is on it.

The page lists under "On the call" the people its room's join and leave
events name, and the caller and the agent usually joined before it (a backup
joining, for one). So joining the room answers with who is on the call
already.
"""
from datetime import datetime
from types import SimpleNamespace

from app import db
from app.models import Conference, ConferenceParticipant
from app.services import socketio_events

from test_call_offers import offer_app  # noqa: F401  (fixture)
from test_caller_presence import CONF, SID


def _conference(env):
    conference = Conference(conference_name=CONF, conference_type='interaction',
                            owner_user_id=env.dana.id, status='active', call_id=SID)
    db.session.add(conference)
    db.session.flush()
    db.session.add_all([
        ConferenceParticipant(conference_id=conference.id, call_id=env.call.id, participant_type='customer',
                              participant_id=SID, call_sid=SID, status='active', joined_at=datetime.utcnow()),
        ConferenceParticipant(conference_id=conference.id, participant_type='agent',
                              participant_id=str(env.dana.id), call_sid='dana-leg', status='active',
                              joined_at=datetime.utcnow()),
        # Somebody who was on it and has gone.
        ConferenceParticipant(conference_id=conference.id, participant_type='supervisor',
                              participant_id='77', call_sid='old-leg', status='left',
                              joined_at=datetime.utcnow()),
    ])
    db.session.commit()
    return conference


def _join_room_as(monkeypatch, user, on_join_room=None):
    sent = []
    monkeypatch.setattr(socketio_events, 'request', SimpleNamespace(sid='sid-kim'))
    monkeypatch.setattr(socketio_events, 'verify_token', lambda _t: user.id)
    monkeypatch.setattr(socketio_events, 'join_room', on_join_room or (lambda *_a, **_k: None))
    monkeypatch.setattr(socketio_events, 'emit', lambda event, data=None, **_k: sent.append((event, data)))
    socketio_events.handle_join_conference({'conference_name': CONF, 'token': 't'})
    return sent


def test_joining_the_room_lists_who_is_on_the_call_already(offer_app, monkeypatch):
    _conference(offer_app)
    [(event, data)] = _join_room_as(monkeypatch, offer_app.kim)
    assert event == 'joined_conference'
    on_call = {(p['participantType'], p['participantId']) for p in data['participants']}
    assert on_call == {('customer', SID), ('agent', str(offer_app.dana.id))}
    by_type = {p['participantType']: p for p in data['participants']}
    assert by_type['agent']['displayName'] == 'Dana'
    assert by_type['agent']['status'] == 'active'


def test_a_page_back_after_its_call_ended_is_told_so(offer_app, monkeypatch):
    # Its socket was down when the caller hung up, so it missed call_ended
    # and its agent's line stayed in the empty conference.
    from app.models import Call
    _conference(offer_app)
    call = Call.query.get(offer_app.call.id)
    call.update_status('ended')
    db.session.commit()

    sent = _join_room_as(monkeypatch, offer_app.kim)

    assert [event for event, _ in sent] == ['joined_conference', 'call_ended']
    assert sent[1][1]['conference_name'] == CONF


def test_a_page_back_on_a_live_call_hears_nothing_more(offer_app, monkeypatch):
    _conference(offer_app)
    assert [event for event, _ in _join_room_as(monkeypatch, offer_app.kim)] == ['joined_conference']


def test_someone_joining_as_the_page_enters_the_room_is_not_missed(offer_app, monkeypatch):
    """The list is read after the page is in the room: a join committed in
    between is in the list, and one after it is announced to the room."""
    conference = _conference(offer_app)

    def kim_joins_the_room(*_a, **_k):
        db.session.add(ConferenceParticipant(
            conference_id=conference.id, participant_type='backup', participant_id=str(offer_app.kim.id),
            call_sid='kim-leg', status='active', joined_at=datetime.utcnow()))
        db.session.commit()

    [(_event, data)] = _join_room_as(monkeypatch, offer_app.kim, on_join_room=kim_joins_the_room)
    assert ('backup', str(offer_app.kim.id)) in {
        (p['participantType'], p['participantId']) for p in data['participants']}


def test_a_room_with_no_conference_yet_lists_nobody(offer_app, monkeypatch):
    """A platform user's page may ask for a room before its conference
    exists (it is checked only for workspace-bound users)."""
    offer_app.kim.workspace_id = None
    db.session.commit()
    [(event, data)] = _join_room_as(monkeypatch, offer_app.kim)
    assert event == 'joined_conference'
    assert data['participants'] == []


def test_another_workspaces_user_is_told_nothing(offer_app, monkeypatch):
    _conference(offer_app)
    from app.models import User, Workspace
    other = Workspace(name='Other WS')
    db.session.add(other)
    db.session.flush()
    stranger = User(workspace_id=other.id, email='s@example.test', password_hash='x', name='S', role='agent')
    db.session.add(stranger)
    db.session.commit()
    sent = _join_room_as(monkeypatch, stranger)
    assert [event for event, _data in sent] == ['error']

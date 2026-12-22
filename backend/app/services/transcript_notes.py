"""Typed actions in a call's transcript.

Speech reaches the transcript through the transcriber. What an agent or
supervisor TYPES into a call does not: a Say message (call_control.
play_into_call; its audio is transcribed too, but as whatever the
recognizer heard, with no sign it was typed), a message to the AI agent
(ai_control.inject_system_message). Hold and its end (call_control.hold_call / unhold_call) mark
the transcript the same way; the hold row's text is the announcement the
caller hears, so the recurring prompt can be told from the agent speaking.
Each is saved as a transcript row of its own kind and pushed to the call
room like a live line.

Rows: ``speaker`` is the kind, ``keywords`` carries who did it
(``{'by': name, 'by_user_id': id}``).
"""
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# 'dtmf' rows can exist in older data; nothing writes them now.
NOTE_KINDS = ('say', 'ai_instruction', 'hold', 'unhold')


def add_note(call, kind: str, text: str, user) -> None:
    """Record a typed action on ``call``. Best-effort: a failure is logged
    and never fails the action itself."""
    if kind not in NOTE_KINDS or call is None or not text:
        return
    from app import db, socketio
    from app.models import Transcription

    by = (getattr(user, 'name', None) or getattr(user, 'email', None) or '') if user else ''
    by_user_id = getattr(user, 'id', None) if user else None
    try:
        # The same lock the utterance webhook takes, so a note and a spoken
        # line landing together are numbered one after the other.
        from app.models import Call
        db.session.query(Call.id).filter_by(id=call.id).with_for_update().first()
        last = (db.session.query(Transcription)
                .filter_by(call_id=call.id)
                .order_by(Transcription.sequence_number.desc())
                .first())
        sequence = ((last.sequence_number or 0) + 1) if last else 1
        row = Transcription(
            call_id=call.id,
            workspace_id=getattr(call, 'workspace_id', None),
            transcript=text,
            is_final=True,
            sequence_number=sequence,
            speaker=kind,
            keywords={'by': by, 'by_user_id': by_user_id},
        )
        db.session.add(row)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"transcript note ({kind}) failed for call {getattr(call, 'id', None)}: {e}")
        return

    if call.signalwire_call_sid:
        try:
            socketio.emit('transcription', {
                'id': row.id,
                'call_sid': call.signalwire_call_sid,
                'text': text,
                'is_final': True,
                'sequence': sequence,
                'role': kind,
                'speaker': kind,
                'by': by,
                'by_user_id': by_user_id,
                'timestamp': (row.created_at or datetime.utcnow()).isoformat(),
            }, room=call.signalwire_call_sid)
        except Exception as e:
            logger.warning(f"transcript note ({kind}) emit failed: {e}")

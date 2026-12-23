"""When a caller is to be called back.

The AI passes on what the caller said as a day and a clock time ("tomorrow",
"15:00") or a wait ("in an hour"). The date, the time zone and the words that
confirm it are worked out here: a model asked for a date gets it wrong when
it does not know today's, and the caller has to hear the time we stored.

The clock is the workspace's (Settings > Call Handling > Time zone).
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

WEEKDAYS = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
DAYS = ('today', 'tomorrow') + WEEKDAYS
MAX_WAIT_MINUTES = 7 * 24 * 60


class CannotSchedule(ValueError):
    """``code``: NEEDS_TIME, PAST, INVALID, NO_NUMBER or CAPPED."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def workspace_zone(workspace_id=None) -> str:
    from app.services.call_handling_settings import get_settings
    return get_settings(workspace_id)['time_zone']


def resolve(day=None, clock=None, in_minutes=None, *, zone: str,
            now: Optional[datetime] = None) -> Optional[datetime]:
    """The UTC time (naive, as the database stores it) a caller asked for, or
    None when they named none. ``clock`` is "HH:MM", 24-hour."""
    now = (now or datetime.utcnow()).replace(tzinfo=timezone.utc)
    day = str(day or '').strip().lower()
    clock = str(clock or '').strip()

    if in_minutes not in (None, '', 0, '0'):
        try:
            minutes = int(in_minutes)
        except (TypeError, ValueError):
            raise CannotSchedule('INVALID')
        if not 0 < minutes <= MAX_WAIT_MINUTES:
            raise CannotSchedule('INVALID')
        due = now + timedelta(minutes=minutes)
        # Up to the next five minutes: nobody asks for 3:42.
        due += timedelta(minutes=-due.minute % 5)
        return due.replace(second=0, microsecond=0, tzinfo=None)

    if not day and not clock:
        return None
    if day and day not in DAYS:
        raise CannotSchedule('INVALID')
    if not clock:
        raise CannotSchedule('NEEDS_TIME')
    try:
        at = datetime.strptime(clock, '%H:%M').time()
    except ValueError:
        raise CannotSchedule('INVALID')

    tz = ZoneInfo(zone)
    local_now = now.astimezone(tz)
    ahead = 0
    if day == 'tomorrow':
        ahead = 1
    elif day in WEEKDAYS:
        ahead = (WEEKDAYS.index(day) - local_now.weekday()) % 7

    def on(days):
        """That wall time as a moment. The hour the clocks go back happens
        twice: the first that is still to come. One they skip moves forward an
        hour, and the caller hears the moved time."""
        wall = datetime.combine(local_now.date() + timedelta(days=days), at, tz)
        first, second = (wall.replace(fold=f).astimezone(timezone.utc) for f in (0, 1))
        return second if first <= now < second else first

    due = on(ahead)
    if due <= now:
        if day == 'today':
            raise CannotSchedule('PAST')
        # A bare time that has gone by is tomorrow's; today's weekday, named,
        # is next week's.
        due = on(ahead + (7 if day else 1))
    return due.replace(tzinfo=None)


_DAY_WORDS = {
    'en': ('today', 'tomorrow', ('on Monday', 'on Tuesday', 'on Wednesday', 'on Thursday',
                                 'on Friday', 'on Saturday', 'on Sunday')),
    'es': ('hoy', 'mañana', ('el lunes', 'el martes', 'el miércoles', 'el jueves',
                             'el viernes', 'el sábado', 'el domingo')),
    'fr': ("aujourd'hui", 'demain', ('lundi', 'mardi', 'mercredi', 'jeudi',
                                     'vendredi', 'samedi', 'dimanche')),
}
_ZONE_WORDS = {
    'America/New_York': ('Eastern time', 'hora del este', "heure de l'Est"),
    'America/Chicago': ('Central time', 'hora del centro', 'heure du Centre'),
    'America/Denver': ('Mountain time', 'hora de la montaña', 'heure des Rocheuses'),
    'America/Phoenix': ('Arizona time', 'hora de Arizona', "heure de l'Arizona"),
    'America/Los_Angeles': ('Pacific time', 'hora del Pacífico', 'heure du Pacifique'),
    'UTC': ('UTC', 'hora UTC', 'heure UTC'),
}


def spoken(due: datetime, *, zone: str, language: str = 'en',
           now: Optional[datetime] = None) -> str:
    """``due`` (UTC) as said to the caller: "tomorrow at 3 PM Eastern time"."""
    family = (language or 'en').split('-')[0].lower()
    family = family if family in _DAY_WORDS else 'en'
    tz = ZoneInfo(zone)
    local = due.replace(tzinfo=timezone.utc).astimezone(tz)
    today = (now or datetime.utcnow()).replace(tzinfo=timezone.utc).astimezone(tz).date()
    ahead = (local.date() - today).days
    today_word, tomorrow_word, weekdays = _DAY_WORDS[family]
    day = today_word if ahead == 0 else tomorrow_word if ahead == 1 else weekdays[local.weekday()]
    city = zone.rsplit('/', 1)[-1].replace('_', ' ')
    names = _ZONE_WORDS.get(zone, (f'{city} time', f'hora de {city}', f'heure de {city}'))
    if family == 'en':
        minutes = f':{local.minute:02d}' if local.minute else ''
        clock = f"{local.hour % 12 or 12}{minutes} {'AM' if local.hour < 12 else 'PM'}"
        # A week out the weekday alone would be heard as today.
        day = f'next {day[3:]}' if ahead >= 7 else day
        return f'{day} at {clock} {names[0]}'
    if family == 'es':
        day = f'{day} de la próxima semana' if ahead >= 7 else day
        article = 'la' if local.hour == 1 else 'las'
        return f'{day} a {article} {local.hour}:{local.minute:02d}, {names[1]}'
    day = f'{day} de la semaine prochaine' if ahead >= 7 else day
    minutes = f' {local.minute:02d}' if local.minute else ''
    hours = 'heure' if local.hour < 2 else 'heures'
    return f'{day} à {local.hour} {hours}{minutes}, {names[2]}'


def _row_for(call):
    """The callback this call is about, else one already open for this caller
    that nobody has claimed, else None. Locked until the caller commits, so an
    agent claiming it meanwhile waits and then finds the new time."""
    from app import db
    from app.models import Callback
    now = datetime.utcnow()
    # The call is a callback being placed: that row, whoever claimed it.
    placed = (call.ai_context_dict or {}).get('callback_id')
    if placed:
        row = db.session.query(Callback).filter_by(
            id=placed, workspace_id=call.workspace_id, completed_at=None).with_for_update().first()
        if row is not None:
            return row, True
    open_rows = db.session.query(Callback).filter(
        Callback.workspace_id == call.workspace_id,
        Callback.completed_at.is_(None),
        Callback.claimed_at.is_(None),
        Callback.expires_at > now,
    ).with_for_update()
    row = open_rows.filter(Callback.call_id == call.id).first()
    if row is None and call.contact_id:
        row = (open_rows.filter(Callback.contact_id == call.contact_id)
               .order_by(Callback.requested_at.desc()).first())
    return row, False


def schedule_for_call(call, due, *, reason=None, caller_name=None, queue_id=None):
    """Put ``call``'s caller on the callback list for ``due`` (UTC; None for
    as soon as someone is free) and commit. One caller, one open callback:
    asked again, the time moves rather than a second row appearing."""
    from app import db
    from app.api.callbacks import _emit_callback_event
    from app.hosted import hooks
    from app.models import Callback

    number = (call.customer_number or '').strip()
    if not (number.startswith('+') or number.isdigit()):
        raise CannotSchedule('NO_NUMBER')

    row, placed = _row_for(call)
    event = 'rescheduled'
    if row is None:
        if hooks.cap_denial('callbacks'):
            raise CannotSchedule('CAPPED')
        row = Callback.create_from_call(call, queue_id=queue_id, reason=reason)
        row.phone_number = number
        db.session.add(row)
        event = 'created'
    elif reason and not (placed and row.reason):
        # On a callback we placed, the reason is already the caller's own.
        row.reason = reason
    if caller_name and not row.caller_name:
        row.caller_name = caller_name
    row.schedule(due)
    db.session.commit()
    logger.info('Callback %s %s for %s from call %s', row.id, event, due or 'next free agent', call.id)
    _emit_callback_event(event, row)
    return row


def announce_due(now: Optional[datetime] = None) -> int:
    """Tell each workspace's agents about scheduled callbacks that have come
    due, once each. Runs on the watchdog's pass, across workspaces."""
    from sqlalchemy import DateTime, bindparam, text

    from app import db
    from app.api.callbacks import _emit_callback_event
    from app.models import Callback

    now = now or datetime.utcnow()
    ids = [r[0] for r in db.session.execute(
        text(
            "UPDATE callbacks SET due_announced_at = :now "
            "WHERE scheduled_for <= :now AND due_announced_at IS NULL "
            "AND completed_at IS NULL AND claimed_at IS NULL AND expires_at > :now "
            "RETURNING id"
        ).bindparams(bindparam('now', type_=DateTime)), {'now': now},
    ).fetchall()]
    db.session.commit()
    if ids:
        rows = (db.session.query(Callback).execution_options(workspace_bypass=True)
                .filter(Callback.id.in_(ids)).all())
        for row in rows:
            _emit_callback_event('due', row)
    return len(ids)

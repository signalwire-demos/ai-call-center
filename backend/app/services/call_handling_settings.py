"""Call handling settings: how calls are connected, per workspace.

Stored in SystemConfig as ``call_handling.<field>`` rows (workspace row first,
then the global row, then the defaults below). Settings > Call Handling.
"""

import logging
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_BOOL_FIELDS = ('agent_whisper',)

FIELDS = (
    'agent_whisper',  # read the AI's summary to the agent before they join the caller
    'time_zone',  # IANA name; the clock callback times are agreed in
)


def defaults() -> Dict[str, Any]:
    """Values for a workspace that never saved any."""
    return {
        # On by default. The caller waits while it plays (10-25 s), and the
        # same details are on the agent's screen, so a workspace may turn
        # it off.
        'agent_whisper': True,
        # Read back to the caller with every time ("3 PM Eastern time"), so
        # a workspace that never set it still says which clock it means.
        'time_zone': 'America/New_York',
    }


def _is_time_zone(value: Any) -> bool:
    try:
        return bool(value) and isinstance(value, str) and ZoneInfo(value) is not None
    except (KeyError, ValueError, OSError):   # unknown, or not a zone name at all
        return False


def _parse(field: str, raw: str, fallback: Any) -> Any:
    """A stored string back to its type; the fallback when it no longer fits."""
    if field in _BOOL_FIELDS:
        return raw == 'true' if raw in ('true', 'false') else fallback
    if field == 'time_zone':
        return raw if _is_time_zone(raw) else fallback
    return fallback


def get_settings(workspace_id: Optional[int] = None) -> Dict[str, Any]:
    """The workspace's settings: saved values over the defaults."""
    from app.models.system_config import SystemConfig
    settings = defaults()
    for field in FIELDS:
        raw = SystemConfig.get(f'call_handling.{field}', None, workspace_id=workspace_id)
        if raw is not None:
            settings[field] = _parse(field, raw, settings[field])
    return settings


def validate(data: Dict[str, Any]) -> Tuple[Dict[str, str], List[str]]:
    """Check an update. Returns ``(values to store as strings, errors)``;
    fields not in ``data`` are left alone."""
    store: Dict[str, str] = {}
    errors: List[str] = []
    for field in FIELDS:
        if field not in data:
            continue
        value = data[field]
        if field in _BOOL_FIELDS:
            if not isinstance(value, bool):
                errors.append(f'{field} must be true or false')
            else:
                store[field] = 'true' if value else 'false'
        elif field == 'time_zone':
            if _is_time_zone(value):
                store[field] = value
            else:
                errors.append('time_zone must be a time zone name, such as America/New_York')
    return store, errors


def update_settings(data: Dict[str, Any], user_id=None) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate and save; nothing is saved when anything is invalid. Returns
    ``(settings after the save, errors)``."""
    from app.models.system_config import SystemConfig
    store, errors = validate(data or {})
    if errors:
        return None, errors
    for field, value in store.items():
        SystemConfig.set(f'call_handling.{field}', value, user_id=user_id)
    return get_settings(), []

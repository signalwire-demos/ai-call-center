"""Agent Assist settings: how the AI coach (SignalWire ai_sidecar) and the
Assist rail behave, per workspace.

Stored in SystemConfig as ``assist.<field>`` rows (workspace row first, then
the global row, then the defaults below). The COACH_* environment variables
are the deployment's defaults; a workspace's saved value overrides them.

These are the logistical settings. What the coach knows and can do (its
tools and scope) is set per sidecar: see assist_sidecars.py.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

MODES = ('off', 'on_request', 'auto')
RAIL_DISPLAYS = ('expanded', 'collapsed')
_MODEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$')

# field -> (min, max) for the millisecond settings
_MS_RANGES = {
    'react_after_ms': (500, 10000),
    'min_gap_ms': (0, 60000),
}

FIELDS = (
    'default_mode',            # coach mode applied when an agent's call connects
    'agents_can_change_mode',  # agents may switch the mode during a call
    'react_to_agent',          # in Auto, also look at the call when the agent finishes speaking
    'any_language',            # Assist's recogniser follows whatever language is spoken
    'rail_display',            # how the rail starts: expanded or collapsed
    'kb_search',               # knowledge base search in the rail
    'react_after_ms',          # extra silence after a finished line before the coach evaluates
    'min_gap_ms',              # minimum time between two evaluations
    'model',                   # the coach's model
)


def defaults() -> Dict[str, Any]:
    """Values for a workspace that never saved any. Calls start with the
    coach off, since the sidecar is billed per minute. A hosted build that
    runs the coach for its visitors can start them in another mode: there
    the point is to be seen."""
    from app.hosted import hooks
    from app.services.coach import sidecar_model, sidecar_tick_params
    tick = sidecar_tick_params()
    hosted_mode = hooks.assist_default_mode()
    return {
        'default_mode': hosted_mode if hosted_mode in MODES else 'off',
        'agents_can_change_mode': True,
        # The sidecar only evaluates on the customer's turns; this has the
        # backend ask it to after the agent's too (coach.react_to_agent_line).
        'react_to_agent': False,
        # Assist's speech recogniser is normally set to the call's language
        # and hears nothing of any other. ``multi`` has it follow whatever is
        # spoken, which is what lets Assist see that a caller is speaking
        # Spanish and offer to translate. Off by default: the value works
        # (measured 2026-12-23) but is not in SignalWire's ai_sidecar docs.
        'any_language': False,
        'rail_display': 'expanded',
        'kb_search': True,
        'react_after_ms': tick['idle_timeout_ms'],
        'min_gap_ms': tick['min_interval_ms'],
        'model': sidecar_model(),
    }


def _parse(field: str, raw: str, fallback: Any) -> Any:
    """A stored string back to its type; the fallback when it no longer fits."""
    if field in ('agents_can_change_mode', 'kb_search', 'react_to_agent', 'any_language'):
        return raw == 'true' if raw in ('true', 'false') else fallback
    if field in _MS_RANGES:
        low, high = _MS_RANGES[field]
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return fallback
        return value if low <= value <= high else fallback
    if field == 'default_mode':
        return raw if raw in MODES else fallback
    if field == 'rail_display':
        return raw if raw in RAIL_DISPLAYS else fallback
    if field == 'model':
        return raw if _MODEL_RE.match(raw or '') else fallback
    return fallback


def get_settings(workspace_id: Optional[int] = None) -> Dict[str, Any]:
    """The workspace's settings: saved values over the defaults."""
    from app.models.system_config import SystemConfig
    settings = defaults()
    for field in FIELDS:
        raw = SystemConfig.get(f'assist.{field}', None, workspace_id=workspace_id)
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
        if field == 'default_mode':
            if value not in MODES:
                errors.append(f'default_mode must be one of {", ".join(MODES)}')
            else:
                store[field] = value
        elif field == 'rail_display':
            if value not in RAIL_DISPLAYS:
                errors.append(f'rail_display must be one of {", ".join(RAIL_DISPLAYS)}')
            else:
                store[field] = value
        elif field in ('agents_can_change_mode', 'kb_search', 'react_to_agent', 'any_language'):
            if not isinstance(value, bool):
                errors.append(f'{field} must be true or false')
            else:
                store[field] = 'true' if value else 'false'
        elif field in _MS_RANGES:
            low, high = _MS_RANGES[field]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                errors.append(f'{field} must be a whole number from {low} to {high}')
            else:
                store[field] = str(value)
        elif field == 'model':
            text = value.strip() if isinstance(value, str) else ''
            if not _MODEL_RE.match(text):
                errors.append('model must be a model name such as gpt-4.1-mini')
            else:
                store[field] = text
    return store, errors


def update_settings(data: Dict[str, Any], user_id=None) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Validate and save; nothing is saved when anything is invalid. Returns
    ``(settings after the save, errors)``."""
    from app.models.system_config import SystemConfig
    store, errors = validate(data or {})
    if errors:
        return None, errors
    for field, value in store.items():
        SystemConfig.set(f'assist.{field}', value, user_id=user_id)
    return get_settings(), []


def for_agent(settings: Dict[str, Any],
              workspace_id: Optional[int] = None) -> Dict[str, Any]:
    """The part the Assist rail needs (not the model or timings).

    ``rail_display_saved`` says whether an admin chose how the rail starts.
    A rail with no assistant in it starts collapsed unless they did; the
    default alone ("expanded") cannot tell the two apart."""
    from app.models.system_config import SystemConfig
    saved = SystemConfig.get('assist.rail_display', None, workspace_id=workspace_id)
    return {
        'default_mode': settings['default_mode'],
        'agents_can_change_mode': settings['agents_can_change_mode'],
        'rail_display': settings['rail_display'],
        'rail_display_saved': saved in RAIL_DISPLAYS,
        'kb_search': settings['kb_search'],
    }

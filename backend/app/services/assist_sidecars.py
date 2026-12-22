"""Sidecars: which version of Agent Assist a call gets, and saving them.

An admin creates sidecars in Settings > Agent Assist. Each has a scope and a
choice per tool. A call uses the sidecar its queue picked, else the
workspace's default, else none (Assist as it comes).
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TOOL_MODES = ('off', 'auto', 'confirm')
MAX_SCOPE_CHARS = 2000
MAX_NAME_CHARS = 80
MAX_SIDECARS = 20


def _workspace(workspace_id) -> int:
    from app.tenancy import DEFAULT_WORKSPACE_ID
    return workspace_id or DEFAULT_WORKSPACE_ID


def _rows(workspace_id) -> list:
    from app.models.assist_sidecar import AssistSidecar
    return AssistSidecar.query.filter_by(
        workspace_id=_workspace(workspace_id),
    ).order_by(AssistSidecar.id).all()


def resolve_for_call(call, queue_slug: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The sidecar this call uses, as a dict, or None. Never raises: a call
    whose sidecar cannot be read gets Assist as it comes."""
    try:
        rows = _rows(getattr(call, 'workspace_id', None))
    except Exception as exc:
        logger.warning('[Assist sidecars] could not read them: %s', exc)
        return None
    slug = queue_slug or getattr(call, 'queue_id', None)
    if slug:
        for row in rows:
            if slug in (row.queue_slugs or []):
                return row.to_dict()
    for row in rows:
        if row.is_default:
            return row.to_dict()
    return None


def scope_prompt(sidecar: Optional[Dict[str, Any]]) -> str:
    """The admin's scope as a section of the sidecar's prompt. Empty when
    there is none."""
    scope = ((sidecar or {}).get('scope') or '').strip()
    if not scope:
        return ''
    return (
        "YOUR SCOPE ON THESE CALLS, set by this company's admin. Follow it "
        "over your general habits, within the ground rules above:\n" + scope
    )


def validate(data: Dict[str, Any], *, known_queues: List[str]) -> Tuple[Dict[str, Any], List[str]]:
    """Check what an admin sent. Returns ``(clean values, errors)``; only
    the fields present in ``data`` are returned."""
    clean: Dict[str, Any] = {}
    errors: List[str] = []
    if 'name' in data:
        name = data['name'].strip() if isinstance(data['name'], str) else ''
        if not name:
            errors.append('Give the sidecar a name.')
        elif len(name) > MAX_NAME_CHARS:
            errors.append(f'The name can be up to {MAX_NAME_CHARS} characters.')
        else:
            clean['name'] = name
    if 'scope' in data:
        scope = data['scope'] if isinstance(data['scope'], str) else ''
        if len(scope) > MAX_SCOPE_CHARS:
            errors.append(f'The scope can be up to {MAX_SCOPE_CHARS} characters.')
        else:
            clean['scope'] = scope.strip()
    if 'tools' in data:
        tools = data['tools']
        if not isinstance(tools, dict) or any(
                not isinstance(k, str) or v not in TOOL_MODES for k, v in tools.items()):
            errors.append(f"Each tool is one of: {', '.join(TOOL_MODES)}.")
        elif len(tools) > 100:
            errors.append('Too many tools.')
        else:
            clean['tools'] = {k[:120]: v for k, v in tools.items()}
    if 'queue_slugs' in data:
        slugs = data['queue_slugs']
        if not isinstance(slugs, list) or any(not isinstance(s, str) for s in slugs):
            errors.append('queue_slugs must be a list of queue slugs.')
        else:
            unknown = [s for s in slugs if s not in known_queues]
            if unknown:
                errors.append(f"No such queue: {', '.join(unknown)}.")
            else:
                clean['queue_slugs'] = list(dict.fromkeys(slugs))
    if 'is_default' in data:
        if not isinstance(data['is_default'], bool):
            errors.append('is_default must be true or false.')
        else:
            clean['is_default'] = data['is_default']
    return clean, errors


def save(workspace_id, data: Dict[str, Any], *, sidecar_id: Optional[int] = None,
         known_queues: List[str]) -> Tuple[Optional[Dict[str, Any]], List[str], int]:
    """Create or change a sidecar. Returns ``(sidecar, errors, status)``.

    A queue uses one sidecar and a workspace has one default, so taking
    either here takes it from whichever sidecar had it.
    """
    from app import db
    from app.models.assist_sidecar import AssistSidecar

    rows = _rows(workspace_id)
    row = None
    if sidecar_id is not None:
        row = next((r for r in rows if r.id == sidecar_id), None)
        if row is None:
            return None, ['That sidecar no longer exists.'], 404
    elif len(rows) >= MAX_SIDECARS:
        return None, [f'A workspace can have up to {MAX_SIDECARS} sidecars.'], 400

    clean, errors = validate(data or {}, known_queues=known_queues)
    if row is None and 'name' not in clean and not errors:
        errors.append('Give the sidecar a name.')
    name = clean.get('name')
    if name and any(r.name.lower() == name.lower() and r is not row for r in rows):
        errors.append('Another sidecar already has that name.')
    if errors:
        return None, errors, 400

    if row is None:
        row = AssistSidecar(workspace_id=_workspace(workspace_id), name=clean['name'],
                            scope='', tools={}, queue_slugs=[], is_default=False)
        db.session.add(row)
    for field in ('name', 'scope', 'tools', 'queue_slugs', 'is_default'):
        if field in clean:
            setattr(row, field, clean[field])
    for other in rows:
        if other is row:
            continue
        if clean.get('is_default'):
            other.is_default = False
        if clean.get('queue_slugs'):
            kept = [s for s in (other.queue_slugs or []) if s not in clean['queue_slugs']]
            if kept != list(other.queue_slugs or []):
                other.queue_slugs = kept
    db.session.commit()
    return row.to_dict(), [], 200


def delete(workspace_id, sidecar_id: int) -> bool:
    from app import db
    row = next((r for r in _rows(workspace_id) if r.id == sidecar_id), None)
    if row is None:
        return False
    db.session.delete(row)
    db.session.commit()
    return True


def list_all(workspace_id) -> List[Dict[str, Any]]:
    return [row.to_dict() for row in _rows(workspace_id)]

"""Workspace-scoped Socket.IO rooms + Redis key prefixes.

One room per workspace, ``ws:{workspace_id}``, auto-joined server-side at
connect/authenticate from the token's user row, so the page's socket gets
it for free. Floor-wide emits target the producing row's workspace room; in
clone-and-own (single implicit workspace, platform-level users) everything
resolves to the one constant room ``ws:1``, which is the whole floor.

Tenant-owned Redis keys get the matching ``ws:{id}:`` prefix
(``ws:{id}:queue:{slug}``, ``ws:{id}:queue_agents:{slug}``,
``ws:{id}:round_robin:{slug}``, ``ws:{id}:outbound``) so slug-keyed queue
state can never collide across workspaces. Call-sid-keyed keys, agent-id
keys, locks and rate limits stay unprefixed: their identifiers are already
globally unique.

``workspace_session.py`` owns ``ws:epoch:{public_id}`` /
``ws:session:{public_id}`` / ``ws:touch:{public_id}``, keyed by the UUID
public_id, so they can't collide with the integer-id ``ws:{id}:*`` namespace
here, and the reaper's ``ws:{id}:*`` pattern delete can't touch them.
"""

from __future__ import annotations

from app.tenancy import DEFAULT_WORKSPACE_ID

# Redis set of socket sids per workspace, maintained by the connect/
# authenticate/disconnect handlers, consumed by the queue-monitor wallboard
# so it only computes stats for workspaces somebody is actually watching.
WS_CLIENTS_PREFIX = 'ws_clients:'


def _ws_int(workspace_id) -> int:
    """Normalize to a concrete workspace int id. ``None`` (platform users,
    legacy rows) maps to the default workspace: in clone-and-own that is
    the deployment's workspace; in hosted mode it is the template/quarantine
    workspace, which no visitor token can reach."""
    return int(workspace_id) if workspace_id else DEFAULT_WORKSPACE_ID


def workspace_room(workspace_id=None) -> str:
    """Socket.IO room name for a workspace."""
    return f'ws:{_ws_int(workspace_id)}'


def ws_key(workspace_id, suffix: str) -> str:
    """Tenant-owned Redis key: ``ws:{id}:{suffix}``."""
    return f'ws:{_ws_int(workspace_id)}:{suffix}'


def ws_clients_key(workspace_id) -> str:
    """Redis set holding the live socket sids of a workspace's clients."""
    return f'{WS_CLIENTS_PREFIX}{_ws_int(workspace_id)}'


def active_socket_workspace_ids(redis_client) -> list[int]:
    """Workspace ids that currently have at least one connected socket.

    Scans the ``ws_clients:{id}`` sets and counts only connections a
    running server process holds, dropping the rest: a process that stops
    runs no disconnect, and its connections kept every workspace they had
    been in "watched" for good (829 ids in one local set). Used by the 5s
    wallboard so idle workspaces cost nothing.
    """
    from app.services.agent_sockets import live_in
    ids: list[int] = []
    if redis_client is None:
        return ids
    for raw_key in redis_client.scan_iter(f'{WS_CLIENTS_PREFIX}*'):
        key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
        try:
            ws_id = int(key[len(WS_CLIENTS_PREFIX):])
        except (TypeError, ValueError):
            continue
        try:
            if live_in(key, redis_client) > 0:
                ids.append(ws_id)
        except Exception:
            continue
    return ids

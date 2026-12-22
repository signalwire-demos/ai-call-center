"""What in the SignalWire project still points where, relative to the public URL.

Feeds the Settings > Phone numbers "Deployment" card:

- ``managed_numbers``: numbers on one of this app's voice routes, and whether
  their host is the current public host.
- ``other_hosts``: every other non-SignalWire host that still appears in a
  phone-number URL or a webhook resource URL (previous tunnels, other apps on
  the same tunnel), with counts, so the operator can re-host from one of them.
- ``prune_candidates``: webhook resources this app can show it created and
  that nothing can reach any more.

Prune is narrow on purpose: a resource is a candidate only if all of these
hold:
  1. its type is swml_webhook or cxml_webhook (the types the app
     auto-materialises by pointing numbers at its routes);
  2. its primary_request_url path is one of the app's own routes;
  3. its host is not the current public host (it belongs to a previous URL);
  4. no phone number references it as calling or messaging handler;
  5. it has no named Fabric address. Every Fabric resource gets an
     auto-generated address when SignalWire creates it (type ``app``, named
     after the URL, ``https-<host>-api-swml-initial-call-xxxxx``, or
     ``untitled-xxxxx``); nothing dials those. An address somebody named
     (``agent-conference-swml``, which the app itself dials) is how a
     resource is reached without a number, and protects it.
Anything that fails a check, or whose address listing fails, is left alone.
The candidates are, by construction, resources that point at one of our own
routes on a host that is no longer ours: nothing that works today can be
using them.
"""
import logging
import re
from urllib.parse import urlsplit

from app.services import signalwire_client as sw_client
from app.services.fabric_lock import assert_held
from app.services.fabric_rehost import redact_url
from app.services.fabric_sync import is_managed_phone_path
from app.services.sw_paging import iter_pages, list_all
from app.utils.errors import operator_reason

logger = logging.getLogger(__name__)

WEBHOOK_TYPES = ('swml_webhook', 'cxml_webhook')
# Routes the app points Fabric webhook resources at, beyond the phone routes.
_OTHER_OWN_PATHS = ('/api/conferences/agent-conference', '/api/webhooks/sms-inbound')
_SIGNALWIRE_HOST = re.compile(r'(^|\.)signalwire\.com$', re.I)
# The address names SignalWire generates by itself when a resource is created.
_AUTO_ADDRESS = re.compile(r'^(https?-[a-z0-9-]+|untitled-[a-z0-9]+)$', re.I)


def is_auto_address(name: str | None) -> bool:
    return bool(name) and bool(_AUTO_ADDRESS.match(name.strip()))


def is_own_path(path: str) -> bool:
    path = (path or '').rstrip('/') or '/'
    return is_managed_phone_path(path) or path in _OTHER_OWN_PATHS


def _host(url: str | None) -> str | None:
    if not url or '://' not in url:
        return None
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if not host or _SIGNALWIRE_HOST.search(host):
        return None
    return f"{host}:{parts.port}" if parts.port else host


def _path(url: str | None) -> str:
    return urlsplit(url).path if url and '://' in url else ''


def build_inventory(current_host: str | None) -> dict:
    """Read-only walk of numbers and webhook resources. Raw URLs are not
    returned; names that are URLs are redacted."""
    if not sw_client.is_configured():
        raise RuntimeError('SignalWire credentials not configured')
    client = sw_client.get_client()
    current_host = (current_host or '').lower() or None

    managed_numbers: list[dict] = []
    other_hosts: dict[str, dict] = {}
    referenced: set[str] = set()

    def note_host(host, kind):
        if host and host != current_host:
            slot = other_hosts.setdefault(host, {'host': host, 'numbers': 0, 'resources': 0})
            slot[kind] += 1

    for n in list_all(client.phone_numbers, label='phone_numbers'):
        for key in ('calling_handler_resource_id', 'messaging_handler_resource_id'):
            if n.get(key):
                referenced.add(n[key])
        voice = n.get('call_relay_script_url') or n.get('call_request_url') or ''
        if is_managed_phone_path(_path(voice)):
            h = _host(voice)
            managed_numbers.append({
                'sid': n.get('id'), 'number': n.get('number'),
                'path': _path(voice), 'host': h, 'current': h == current_host,
            })
        seen_hosts = set()
        for field in ('call_relay_script_url', 'call_status_callback_url', 'message_request_url'):
            h = _host(n.get(field))
            if h and h not in seen_hosts:
                seen_hosts.add(h)
                note_host(h, 'numbers')

    prune_candidates: list[dict] = []
    for rtype in WEBHOOK_TYPES:
        resource = getattr(client.fabric, rtype + 's')
        for r in list_all(resource, label=rtype):
            inner = r.get(rtype) or {}
            primary = inner.get('primary_request_url') or ''
            seen_hosts = set()
            for field in ('primary_request_url', 'fallback_request_url', 'status_callback_url'):
                h = _host(inner.get(field))
                if h and h not in seen_hosts:
                    seen_hosts.add(h)
                    note_host(h, 'resources')
            h = _host(primary)
            # Without a known current host nothing can be called stale.
            if not (current_host and is_own_path(_path(primary)) and h and h != current_host):
                continue
            if r.get('id') in referenced:
                continue
            try:
                # Every page: a named address on page two protects the
                # resource just as much as one on page one.
                addrs = list(iter_pages(resource.list_addresses(r['id']), resource._http,
                                        label=f'{rtype} addresses'))
            except Exception as exc:
                logger.warning("[inventory] list_addresses(%s) failed (%s); keeping it", r.get('id'), exc)
                continue
            if any(not is_auto_address(a.get('name')) for a in addrs):
                continue   # somebody named it: reachable on purpose
            name = r.get('display_name') or inner.get('name') or ''
            prune_candidates.append({
                'id': r.get('id'), 'type': rtype,
                'name': redact_url(name) if '://' in name else name,
                'path': _path(primary), 'host': h,
            })

    return {
        'current_host': current_host,
        'managed_numbers': managed_numbers,
        'other_hosts': sorted(other_hosts.values(), key=lambda s: (-s['numbers'] - s['resources'], s['host'])),
        'prune_candidates': prune_candidates,
    }


def prune_stale_resources(current_host: str | None, *, dry_run: bool = True, ids: list[str] | None = None) -> dict:
    """Delete prune candidates (recomputed now, never taken from the client).
    ``ids`` narrows the set; unknown ids are reported, not deleted."""
    inventory = build_inventory(current_host)
    candidates = {c['id']: c for c in inventory['prune_candidates']}
    if ids is not None:
        wanted = set(ids)
        selected = [candidates[i] for i in ids if i in candidates]
        not_candidates = sorted(wanted - set(candidates))
    else:
        selected = list(candidates.values())
        not_candidates = []
    deleted, errors = [], []
    if not dry_run and selected:
        client = sw_client.get_client()
        for c in selected:
            try:
                assert_held()
                client.fabric.resources.delete(c['id'])
                deleted.append(c['id'])
            except Exception as exc:
                errors.append({'id': c['id'], 'error': operator_reason(exc)})
                logger.error("[inventory] delete %s failed: %s", c['id'], exc)
    return {'ok': not errors, 'dry_run': dry_run, 'candidates': selected,
            'not_candidates': not_candidates, 'deleted': deleted, 'errors': errors}

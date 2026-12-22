"""Re-host: swap one public host for another across the URLs SignalWire stores.

The managed sync (``fabric_sync``) knows the call center's own routes and
re-points them at EXTERNAL_URL. This is the generic tool for everything else on
the same tunnel (other projects' numbers, experiments, legacy resources): any
stored URL whose host is ``from_host`` gets ``to_host`` instead, keeping the
scheme, embedded credentials, path and query exactly as they were. It never
re-signs anything; that is the managed sync's job.

Scope is an explicit field map, not "every URL-shaped string":

- phone numbers: call_relay_script_url, call_status_callback_url,
  message_request_url
- swml_webhook / cxml_webhook resources: primary_request_url,
  fallback_request_url, status_callback_url

Everything is planned first; ``apply`` writes exactly the planned changes.
Responses are redacted (credentials, signed tokens): raw URLs never leave the
server.
"""
import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.services import signalwire_client as sw_client
from app.services.fabric_lock import assert_held
from app.services.sw_paging import list_all
from app.utils.errors import operator_reason
from app.utils.url_utils import WEBHOOK_TOKEN_PARAM

logger = logging.getLogger(__name__)

PHONE_FIELDS = ('call_relay_script_url', 'call_status_callback_url', 'message_request_url')
WEBHOOK_FIELDS = ('primary_request_url', 'fallback_request_url', 'status_callback_url')
WEBHOOK_TYPES = ('swml_webhook', 'cxml_webhook')

# host[:port]: DNS labels (or an IPv4 literal), optional port. No scheme, path,
# userinfo or IPv6 literal: keep the input space small and unambiguous.
_HOST_RE = re.compile(
    r'^(?=.{1,253}(?::\d{1,5})?$)'
    r'(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)'
    r'(?:\.(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?))*'
    r'(?::\d{1,5})?$'
)
# The app's own signed-URL parameter (WEBHOOK_URL_AUTH=token stores a
# non-expiring token under it on every persistent webhook URL) plus the usual
# suspects.
_SENSITIVE_QUERY_KEYS = re.compile(
    r'^(' + re.escape(WEBHOOK_TOKEN_PARAM) + r')$|(token|sig|signature|auth|key|secret|password)', re.I)


class RehostInputError(ValueError):
    pass


def normalize_host(value: str, *, name: str) -> str:
    """Accept ``host`` or ``host:port`` (also tolerates a pasted origin like
    ``https://host``); return lowercase ``host[:port]`` or raise."""
    raw = (value or '').strip()
    if '://' in raw:
        parts = urlsplit(raw)
        if parts.path not in ('', '/') or parts.query or parts.fragment or parts.username:
            raise RehostInputError(f"{name}: give a host (or origin) only, no path, query or credentials")
        raw = parts.netloc
    if not raw or not _HOST_RE.match(raw):
        raise RehostInputError(f"{name}: not a valid host[:port]")
    host, sep, port = raw.rpartition(':')
    if sep and not (1 <= int(port) <= 65535):
        raise RehostInputError(f"{name}: port out of range")
    return raw.lower()


def _host_of(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ''
    if parts.port:
        return f"{host}:{parts.port}".lower()
    return host.lower()


def swap_host(url: str, from_host: str, to_host: str) -> str | None:
    """New URL if ``url``'s host is ``from_host``, else None. Scheme, userinfo,
    path, query and fragment are preserved; ``to_host`` replaces host+port."""
    if not url or '://' not in url:
        return None
    parts = urlsplit(url)
    if _host_of(url) != from_host:
        return None
    userinfo = ''
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo += ':' + parts.password
        userinfo += '@'
    return urlunsplit((parts.scheme, userinfo + to_host, parts.path, parts.query, parts.fragment))


def redact_url(url: str | None) -> str | None:
    """Display form: ``user:pass@`` becomes ``***:***@``; sensitive query values
    become ``***``. Never used for the write path."""
    if not url:
        return url
    parts = urlsplit(url)
    netloc = parts.netloc
    if '@' in netloc:
        netloc = '***:***@' + netloc.rsplit('@', 1)[1]
    query = parts.query
    if query:
        pairs = [(k, '***' if _SENSITIVE_QUERY_KEYS.search(k) else v) for k, v in parse_qsl(query, keep_blank_values=True)]
        query = urlencode(pairs)
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def plan_rehost(from_host: str, to_host: str) -> list[dict]:
    """Every change a rehost would make. Raw URLs; redact before returning to a client."""
    if not sw_client.is_configured():
        raise RuntimeError('SignalWire credentials not configured')
    if from_host == to_host:
        return []
    client = sw_client.get_client()
    changes: list[dict] = []

    for n in list_all(client.phone_numbers, label='phone_numbers'):
        for field in PHONE_FIELDS:
            new = swap_host(n.get(field) or '', from_host, to_host)
            if new:
                changes.append({
                    'kind': 'phone_number', 'id': n.get('id'),
                    'name': n.get('number'), 'field': field,
                    'before': n.get(field), 'after': new,
                })

    for rtype in WEBHOOK_TYPES:
        resource = getattr(client.fabric, rtype + 's')
        for r in list_all(resource, label=rtype):
            inner = r.get(rtype) or {}
            for field in WEBHOOK_FIELDS:
                new = swap_host(inner.get(field) or '', from_host, to_host)
                if new:
                    changes.append({
                        'kind': rtype, 'id': r.get('id'),
                        'name': r.get('display_name') or inner.get('name'), 'field': field,
                        'before': inner.get(field), 'after': new,
                    })
    return changes


MAX_RESOURCE_NAME = 50
_NAME_TOO_LONG = re.compile(r'name is too long', re.I)


def short_name_for(fields: dict, current_name: str | None) -> str:
    """A name SignalWire accepts for an auto-created webhook resource whose
    current name is the URL it was created with (credentials and all).
    Our own routes get the friendly route name; anything else keeps the
    redacted URL, cut to the limit."""
    from app.services.fabric_sync import _friendly_name_for_route
    primary = fields.get('primary_request_url') or ''
    friendly = _friendly_name_for_route(primary) if primary else None
    if friendly:
        return friendly[:MAX_RESOURCE_NAME]
    base = redact_url(current_name) if current_name and '://' in current_name else (current_name or '')
    base = (base or redact_url(primary) or 'webhook').strip()
    return base[:MAX_RESOURCE_NAME]


def apply_rehost(changes: list[dict]) -> dict:
    """Write the planned changes, one update per resource (all its fields at once)."""
    client = sw_client.get_client()
    grouped: dict[tuple[str, str], dict] = {}
    names: dict[tuple[str, str], str | None] = {}
    for c in changes:
        grouped.setdefault((c['kind'], c['id']), {})[c['field']] = c['after']
        names.setdefault((c['kind'], c['id']), c.get('name'))
    applied, errors = [], []
    for (kind, rid), fields in grouped.items():
        try:
            assert_held()
            if kind == 'phone_number':
                client.phone_numbers.update(rid, **fields)
            else:
                resource = getattr(client.fabric, kind + 's')
                try:
                    resource.update(rid, **fields)
                except Exception as first:
                    # SignalWire re-validates the stored name on PATCH; the
                    # auto-created ones are the full original URL and exceed
                    # the limit. Give it a short name and try once more.
                    if not _NAME_TOO_LONG.search(str(first)):
                        raise
                    renamed = short_name_for(fields, names.get((kind, rid)))
                    assert_held()   # the lease may have lapsed during the first PATCH
                    resource.update(rid, name=renamed, **fields)
                    fields = {**fields, 'name': renamed}
            applied.append({'kind': kind, 'id': rid, 'fields': sorted(fields)})
        except Exception as e:
            errors.append({'kind': kind, 'id': rid, 'error': operator_reason(e)})
            logger.error("[rehost] %s %s failed: %s", kind, rid, e)
    return {'ok': not errors, 'applied': applied, 'errors': errors}


def _redact_name(name):
    """Auto-created webhook resources are named after their URL, credentials
    included; a name that looks like a URL gets the same treatment."""
    if isinstance(name, str) and '://' in name:
        return redact_url(name)
    return name


def redacted(changes: list[dict]) -> list[dict]:
    return [{**c, 'name': _redact_name(c.get('name')),
             'before': redact_url(c['before']), 'after': redact_url(c['after'])} for c in changes]

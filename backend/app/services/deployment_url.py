"""The deployment's public URL as a runtime setting.

Where SignalWire reaches this stack comes from the containers' environment,
where a tunnel rotation means editing .env and recreating services. The live
value can also be set at runtime and stored in SystemConfig (global row);
``url_utils.get_base_url()`` prefers that over the environment.

``set_public_url`` is the one operation an operator runs after a rotation:
validate, persist, re-point everything this app manages at the new origin,
and (by default) re-host whatever else still pointed at the previous host.
All of it under the fabric URL mutation lock, with the previous URL captured
server-side while holding it, so a concurrent boot sync or second PUT cannot
race it. ``sync_on_boot`` does the same at startup for a rotation made by
editing .env, keyed on the URL the last sync used.

``detect_ngrok_url`` reads ngrok's local API on the Docker host and is a
suggestion only; nothing applies it automatically.
"""
import logging
import os
from urllib.parse import urlsplit, urlunsplit

from app.services import fabric_rehost
from app.services.fabric_lock import FabricLockLost, assert_held, fabric_url_mutation
from app.utils import url_utils
from app.utils.errors import operator_reason

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1')


class PublicUrlError(ValueError):
    pass


def normalize_public_origin(value) -> str:
    """A bare HTTPS origin: ``https://host[:port]``. No credentials, path,
    query or fragment. Plain http is accepted only for loopback hosts."""
    raw = (value or '').strip() if isinstance(value, str) else ''
    if not raw:
        raise PublicUrlError('url is required')
    parts = urlsplit(raw)
    if parts.scheme not in ('https', 'http'):
        raise PublicUrlError('url must start with https://')
    if parts.username is not None or parts.password is not None:
        raise PublicUrlError('url must not contain credentials')
    if parts.path not in ('', '/') or parts.query or parts.fragment:
        raise PublicUrlError('url must be a bare origin with no path, query or fragment')
    try:
        host = fabric_rehost.normalize_host(parts.netloc, name='url')
    except fabric_rehost.RehostInputError as exc:
        raise PublicUrlError(str(exc)) from exc
    hostname = host.rsplit(':', 1)[0] if ':' in host else host
    if parts.scheme == 'http' and hostname not in _LOCAL_HOSTS and not hostname.endswith('.localhost'):
        raise PublicUrlError('url must use https (http is only allowed for localhost)')
    return f"{parts.scheme}://{host}"


def _host_of(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return fabric_rehost.normalize_host(urlsplit(url).netloc, name='url')
    except fabric_rehost.RehostInputError:
        return None


NGROK_AGENT_PORTS = 4  # 4040 .. 4043: each extra ngrok agent takes the next port


def _ngrok_api_bases() -> list[str]:
    """NGROK_API_URL (default http://host.docker.internal:4040) plus the next few
    ports: a second ngrok agent on the same machine opens its API on 4041, and
    an operator who started a new tunnel usually still has the old one running."""
    base = (os.getenv('NGROK_API_URL') or 'http://host.docker.internal:4040').rstrip('/')
    parts = urlsplit(base)
    if not parts.port:
        return [base]
    # Replace only the port: keep scheme, credentials, IPv6 brackets and any
    # path prefix the operator configured.
    userinfo, _, hostport = parts.netloc.rpartition('@')
    host = hostport.rsplit(':', 1)[0]            # '[::1]' stays bracketed
    prefix = f"{userinfo}@" if userinfo else ''
    return [
        urlunsplit(parts._replace(netloc=f"{prefix}{host}:{parts.port + i}")).rstrip('/')
        for i in range(NGROK_AGENT_PORTS)
    ]


def detect_ngrok_urls(timeout: float = 1.0) -> list[str]:
    """Every https tunnel any local ngrok agent reports, in agent order, de-duplicated.

    Best effort: an agent that does not answer contributes nothing, never an
    error. ngrok's agent API rejects requests whose Host is not localhost (a
    DNS-rebinding guard); from inside a container the URL's host is
    host.docker.internal, so the Host it expects is presented explicitly.
    """
    import requests
    found: list[str] = []
    for base in _ngrok_api_bases():
        try:
            resp = requests.get(f"{base}/api/tunnels", timeout=timeout, headers={'Host': 'localhost'})
            if not resp.ok:
                continue
            tunnels = (resp.json() or {}).get('tunnels') or []
        except Exception:
            continue
        for t in tunnels:
            url = (t or {}).get('public_url') or ''
            if not url.startswith('https://'):
                continue
            try:
                origin = normalize_public_origin(url)
            except PublicUrlError:
                continue
            if origin not in found:
                found.append(origin)
    return found


def detect_ngrok_url(timeout: float = 1.0) -> str | None:
    """First detected https tunnel, or None (kept for callers that want one)."""
    urls = detect_ngrok_urls(timeout)
    return urls[0] if urls else None


def public_url_status(*, detect: bool = True) -> dict:
    configured = url_utils.configured_public_url()
    env_url = url_utils.env_public_url()
    current = configured or env_url
    stored, _seen = url_utils._read_stored_public_url()
    try:
        from app.models.system_config import SystemConfig
        pending = sorted(_read_pending_rehost(SystemConfig))
    except Exception:
        pending = []
    return {
        # Previous hosts whose re-host did not complete; the next PUT retries them.
        'pending_rehost_from': pending,
        'url': current,
        'source': 'config' if configured else ('env' if env_url else None),
        'configured_url': configured,
        # A runtime value that no longer applies because .env changed after it
        # was set. Shown so the operator understands why env is in force.
        'stale_configured_url': stored if (stored and not configured) else None,
        'env_url': env_url,
        'detected_ngrok_urls': (detected := (detect_ngrok_urls() if detect else [])),
        'detected_ngrok_url': detected[0] if detected else None,
    }


def set_public_url(url: str, *, user_id=None, rehost_previous: bool = True) -> dict:
    """Persist ``url`` (already normalized), then re-point and re-host.

    Runs under the fabric mutation lock. Raises FabricLockBusy if another
    URL change is in flight.
    """
    from app.models.system_config import SystemConfig
    from app.services.fabric_sync import sync_all

    G = SystemConfig.GLOBAL_WORKSPACE_ID
    with fabric_url_mutation(wait_seconds=20):
        # Fresh read: another worker may have changed it within our cache TTL.
        try:
            previous = url_utils.get_base_url(fresh=True)
        except RuntimeError:
            previous = None
        new_host = _host_of(url)
        prev_host = _host_of(previous)

        # Hosts owed a re-host: the one being replaced plus any left over from
        # an earlier PUT whose re-host failed or was interrupted. Recorded in
        # the same transition as the URL itself, while the lease is fresh, so
        # nothing that fails later (sync, re-host, lease loss) can erase the
        # information the next PUT needs to finish the job.
        pending = _read_pending_rehost(SystemConfig)
        if rehost_previous and prev_host:
            pending.add(prev_host)
        pending.discard(new_host)

        # The URL, the env it was set against and the owed set are one
        # transaction, written only as the lease holder: a worker that
        # stalled and lost its lease must not overwrite an owed set a newer
        # PUT has recorded, and no partial state (URL committed, owed set
        # not, or the reverse) can exist for a retry to misread.
        assert_held()
        _commit_transition(SystemConfig, {
            url_utils.PUBLIC_URL_CONFIG_KEY: url,
            # Remember the env in force now, so a later .env change supersedes us.
            url_utils.PUBLIC_URL_ENV_SEEN_KEY: url_utils.env_public_url() or '',
            url_utils.PUBLIC_URL_PENDING_REHOST_KEY: ','.join(sorted(pending)),
            # So the next boot doesn't take this rotation for a new one.
            url_utils.PUBLIC_URL_LAST_SYNCED_KEY: url,
        }, user_id)
        url_utils.invalidate_public_url_cache()
        logger.warning("[deployment] public URL %s -> %s (owed re-hosts: %s)", previous, url, sorted(pending))

        sync = sync_all(url)

        rehost = None
        if pending and new_host:
            rehost = _rehost_from(sorted(pending), new_host)
            done = {r['from_host'] for r in rehost['runs'] if r.get('ok')}
            try:
                # Another worker may have rotated again while a slow re-host
                # ran and recorded its own owed hosts; only the lease holder
                # may replace the set. Skipping the write is safe: the hosts
                # stay owed and the next PUT re-runs the (idempotent) re-host.
                assert_held()
                _write_pending_rehost(SystemConfig, pending - done, user_id)
            except FabricLockLost as exc:
                logger.error("[deployment] lease lost after re-host; owed hosts left as recorded: %s", exc)
                rehost['ok'] = False
                rehost['error'] = 'lock lost after re-host; owed hosts kept for retry'
                rehost['pending_after'] = sorted(pending)

    ok = all(r.get('ok') or r.get('skipped') for r in sync.values()) and (rehost is None or rehost.get('ok', False))
    return {'ok': ok, 'previous_url': previous, 'url': url, 'sync': sync, 'rehost': rehost}


def sync_on_boot(url: str) -> dict:
    """Boot's sync: re-point everything this app manages at ``url`` and,
    when the host differs from the one the last sync used, re-host whatever
    still points at that previous host, as the PUT does. A rotation done the
    documented .env way (edit, ``docker compose up -d``) only ever reaches
    this, and without it the numbers' status callbacks, webhook login
    included, stayed on a tunnel host ngrok may hand to someone else.

    The caller holds the fabric mutation lock. The previous host joins the
    PUT's owed set in the same write that records ``url``, so a re-host that
    fails here is finished by the next boot or PUT. Returns sync_all's result
    plus ``rehost`` (None when nothing was owed).
    """
    from app.models.system_config import SystemConfig
    from app.services.fabric_sync import sync_all

    new_host = _host_of(url)
    if not new_host:
        return {**sync_all(url), 'rehost': None}
    try:
        last = SystemConfig.get(url_utils.PUBLIC_URL_LAST_SYNCED_KEY, None,
                                workspace_id=SystemConfig.GLOBAL_WORKSPACE_ID)
        pending = _read_pending_rehost(SystemConfig)
    except Exception as exc:
        # No settings table yet (first boot before migrations): plain sync.
        logger.warning("[deployment] boot sync without re-host bookkeeping: %s", exc)
        return {**sync_all(url), 'rehost': None}

    last_host = _host_of(last)
    if last_host:
        pending.add(last_host)
    pending.discard(new_host)
    assert_held()
    _commit_transition(SystemConfig, {
        url_utils.PUBLIC_URL_LAST_SYNCED_KEY: url,
        url_utils.PUBLIC_URL_PENDING_REHOST_KEY: ','.join(sorted(pending)),
    }, None)
    if last_host and last_host != new_host:
        logger.warning("[deployment] public host changed since the last sync: %s -> %s", last_host, new_host)

    sync = sync_all(url)

    rehost = None
    if pending:
        rehost = _rehost_from(sorted(pending), new_host)
        done = {r['from_host'] for r in rehost['runs'] if r.get('ok')}
        try:
            assert_held()
            _write_pending_rehost(SystemConfig, pending - done, None)
        except FabricLockLost as exc:
            logger.error("[deployment] lease lost after the boot re-host; owed hosts left as recorded: %s", exc)
            rehost['ok'] = False
            rehost['error'] = 'lock lost after re-host; owed hosts kept for retry'
            rehost['pending_after'] = sorted(pending)
    return {**sync, 'rehost': rehost}


def _commit_transition(SystemConfig, rows: dict, user_id) -> None:
    """Write several global SystemConfig rows in one commit (SystemConfig.set
    commits per row, which must not happen here)."""
    from datetime import datetime
    from app import db
    G = SystemConfig.GLOBAL_WORKSPACE_ID
    for key, value in rows.items():
        row = SystemConfig._row(G, key)
        if row is not None:
            row.value = value
            row.updated_at = datetime.utcnow()
            row.updated_by = user_id
        else:
            db.session.add(SystemConfig(workspace_id=G, key=key, value=value, updated_by=user_id))
    db.session.commit()


def _read_pending_rehost(SystemConfig) -> set[str]:
    raw = SystemConfig.get(url_utils.PUBLIC_URL_PENDING_REHOST_KEY, '',
                           workspace_id=SystemConfig.GLOBAL_WORKSPACE_ID) or ''
    return {h.strip() for h in raw.split(',') if h.strip()}


def _write_pending_rehost(SystemConfig, hosts: set[str], user_id) -> None:
    SystemConfig.set(url_utils.PUBLIC_URL_PENDING_REHOST_KEY, ','.join(sorted(hosts)),
                     user_id=user_id, workspace_id=SystemConfig.GLOBAL_WORKSPACE_ID)


def _rehost_from(from_hosts: list[str], to_host: str) -> dict:
    """One re-host run per previous host; the summary is ok only if all are."""
    runs = []
    for from_host in from_hosts:
        try:
            changes = fabric_rehost.plan_rehost(from_host, to_host)
            applied = fabric_rehost.apply_rehost(changes) if changes else {'ok': True, 'applied': [], 'errors': []}
            runs.append({'from_host': from_host, 'to_host': to_host, 'change_count': len(changes),
                         'changes': fabric_rehost.redacted(changes), **applied})
        except Exception as exc:
            logger.error("[deployment] rehost %s -> %s failed: %s", from_host, to_host, exc)
            runs.append({'from_host': from_host, 'to_host': to_host, 'ok': False, 'error': operator_reason(exc),
                         'change_count': 0, 'changes': [], 'applied': [], 'errors': []})
    return {'ok': all(r.get('ok') for r in runs), 'to_host': to_host, 'runs': runs,
            'pending_after': [r['from_host'] for r in runs if not r.get('ok')]}

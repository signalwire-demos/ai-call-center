"""Walk every page of a SignalWire REST list.

The SDK's ``list()`` returns one page (``{'data': [...], 'links': {'next': ...}}``)
and does not iterate. Every inventory-style operation (webhook sync, rehost,
drift) must see all records or it silently fixes only the first 100.

``links.next`` is sometimes a full URL and sometimes a path-relative one; both
are handled. A repeated cursor or an over-long walk stops the iteration rather
than hanging a boot task.
"""
import logging
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, urlsplit

logger = logging.getLogger(__name__)

MAX_PAGES = 100  # 10,000 records at page_size=100; well past any real space


def iter_pages(first_page: dict | list | None, http, *, label: str = 'list') -> Iterator[dict]:
    """Yield every row starting from ``first_page`` (the SDK ``list()`` result).

    ``http`` is the resource's ``_http`` client (``client.phone_numbers._http``
    etc.), used to fetch the pages named by ``links.next``.
    """
    resp: Any = first_page
    seen: set[str] = set()
    pages = 1
    while True:
        rows = resp.get('data', []) if isinstance(resp, dict) else (resp or [])
        for row in rows:
            yield row
        nxt = (resp.get('links') or {}).get('next') if isinstance(resp, dict) else None
        if not nxt:
            return
        if nxt in seen:
            logger.warning("[sw_paging] %s: repeated pagination cursor; stopping", label)
            return
        if pages >= MAX_PAGES:
            logger.warning("[sw_paging] %s: stopped after %d pages", label, MAX_PAGES)
            return
        seen.add(nxt)
        pages += 1
        parts = urlsplit(nxt)
        resp = http.get(parts.path, params=dict(parse_qsl(parts.query)) or None)


def list_all(resource, *, label: str | None = None, **params) -> Iterator[dict]:
    """``for row in list_all(client.phone_numbers, page_size=100)``."""
    params.setdefault('page_size', 100)
    return iter_pages(resource.list(**params), resource._http,
                      label=label or getattr(resource, '_base_path', 'list'))

"""Keep numbers whose inbound-SMS handler is ours pointed at the current EXTERNAL_URL.

``/api/webhooks/sms-inbound`` is the messaging webhook a hosted deployment
uses for phone pairing (the handler body lives in the hosted extension; in the
public build the route acknowledges and does nothing). The sync never assigns
that handler to a number: it only re-hosts numbers an operator already pointed
at it, so a clone-and-own install with no such number is a no-op.

Managed = message handler is ``laml_webhooks`` and the stored URL's path is
``/api/webhooks/sms-inbound``. A number whose messaging moved to another
handler (relay topic, LaML application) is not ours even if the old URL is
still stored; one with messaging off stays off.
"""
import logging
from urllib.parse import urlsplit

from app.services import signalwire_client as sw_client
from app.services.fabric_lock import assert_held
from app.services.sw_paging import list_all
from app.utils.errors import operator_reason
from app.utils.url_utils import signed_webhook_url

logger = logging.getLogger(__name__)

SMS_INBOUND_PATH = '/api/webhooks/sms-inbound'
MANAGED_HANDLER = 'laml_webhooks'


def _is_managed(row: dict) -> bool:
    return (
        (row.get('message_handler') or '') == MANAGED_HANDLER
        and urlsplit(row.get('message_request_url') or '').path == SMS_INBOUND_PATH
    )


def sync_sms_inbound_webhook(external_url: str) -> dict:
    if not external_url:
        return {'ok': True, 'skipped': True, 'reason': 'EXTERNAL_URL not set'}
    if not sw_client.is_configured():
        return {'ok': True, 'skipped': True, 'reason': 'SignalWire credentials not configured'}

    desired = signed_webhook_url(
        f"{external_url.rstrip('/')}{SMS_INBOUND_PATH}", persistent=True,
    )
    synced, errors, unchanged, unmanaged = [], [], 0, 0
    try:
        client = sw_client.get_client()
        for n in list_all(client.phone_numbers, label='phone_numbers'):
            if not _is_managed(n):
                unmanaged += 1
                continue
            if (
                n.get('message_request_url') == desired
                and (n.get('message_request_method') or '').upper() == 'POST'
            ):
                unchanged += 1
                continue
            try:
                assert_held()
                client.phone_numbers.update(
                    n.get('id'),
                    message_handler=MANAGED_HANDLER,
                    message_request_url=desired,
                    message_request_method='POST',
                )
                synced.append(n.get('number'))
            except Exception as e:
                errors.append({'number': n.get('number'), 'error': operator_reason(e)})
    except Exception as e:
        logger.error(f"[sms_sync] phone-numbers list failed: {e}")
        return {'ok': False, 'error': f'Failed to list phone numbers: {e}',
                'synced': synced, 'errors': errors}
    return {'ok': not errors, 'synced': synced, 'unchanged': unchanged,
            'unmanaged': unmanaged, 'errors': errors}

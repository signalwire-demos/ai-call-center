"""DemoShop ``get_order`` says where a refund is.

A returned order carries its refund: the amount, whether it has been
issued, and when. With only "returned" on the record, the assistant guesses,
telling a caller the refund "will be processed once the returned item is
received" about an item sent back weeks ago.
"""

import os
import tempfile

import pytest

# Finds demo-mcp/ and stubs FastMCP (or skips the module when it is absent).
from test_shop_find_product import _call

import shop_mcp_server
import shop_seed


@pytest.fixture()
def shop(monkeypatch):
    """The seeded shop, in a scratch file."""
    path = os.path.join(tempfile.mkdtemp(), 'shop.db')
    monkeypatch.setattr(shop_seed, 'DB_PATH', path)
    monkeypatch.setattr(shop_mcp_server, 'DB_PATH', path)
    shop_seed.seed()
    yield shop_mcp_server
    os.unlink(path)


def test_a_returned_order_says_when_its_refund_went_out(shop):
    """Order 13 is a test caller's "refund has not arrived" order."""
    order = _call(shop.get_order)(13)

    assert order['status'] == 'returned'
    refund = order['return']
    assert refund['refund_status'] == 'issued'
    assert refund['refund_amount'] == order['total'] == '$34.99'
    assert refund['refunded_at'] > refund['opened_at']
    assert '$34.99 was issued on' in refund['summary']
    assert '3 to 5 business days' in refund['summary']


def test_every_seeded_return_has_a_refund(shop):
    for order_id in (5, 10, 13, 16, 19, 22):
        refund = _call(shop.get_order)(order_id)['return']
        assert refund['refund_status'] == 'issued', order_id
        assert refund['refund_amount'] != '$0.00', order_id


def test_an_order_that_was_not_returned_has_no_refund(shop):
    assert 'return' not in _call(shop.get_order)(11)


def test_a_return_opened_on_the_call_has_a_refund_still_to_come(shop):
    opened = _call(shop.start_return)(11, 'changed my mind')

    assert opened['ok'] and '$229.98' in opened['instructions']
    refund = _call(shop.get_order)(11)['return']
    assert refund['rma_number'] == opened['rma_number']
    assert refund['refund_status'] == 'pending' and refund['refunded_at'] is None
    assert 'has not been issued yet' in refund['summary']


def test_a_shop_from_before_refunds_is_reseeded(shop, monkeypatch):
    """The lookup reads the refund columns: an older file would crash it."""
    import sqlite3
    conn = sqlite3.connect(shop_seed.DB_PATH)
    conn.execute('ALTER TABLE returns DROP COLUMN refunded_at')
    conn.commit()
    conn.close()

    assert shop_seed.seed()['seeded'] is True
    assert _call(shop.get_order)(13)['return']['refund_status'] == 'issued'

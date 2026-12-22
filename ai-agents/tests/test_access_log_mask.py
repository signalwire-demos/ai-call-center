"""uvicorn's access log prints each request's full path. The agent URLs
SignalWire fetches carry the call-context token (?ctk=), which unlocks that
call's caller memory, so the log masks it.
"""
import logging
import logging.config
import os
import sys

import pytest

AGENTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)

main_agent = pytest.importorskip(
    'main_agent',
    reason='needs the signalwire SDK; runs in the agents image',
)


def _access_line(path):
    # The shape of uvicorn's access record.
    record = logging.LogRecord(
        'uvicorn.access', logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ('172.18.0.8:38204', 'POST', path, '1.1', 200), None,
    )
    logging.getLogger('uvicorn.access').filter(record)
    return record.getMessage()


def test_the_access_log_masks_the_call_token():
    line = _access_line('/receptionist?call_db_id=350&ctk=69a1b2c3.c0ffee&queue=sales')

    assert 'c0ffee' not in line
    assert '/receptionist?call_db_id=350&ctk=***&queue=sales' in line


def test_a_path_without_a_token_is_logged_as_is():
    assert '"POST /support-ai/swaig HTTP/1.1" 200' in _access_line('/support-ai/swaig')


def test_the_mask_survives_uvicorns_own_logging_setup():
    # uvicorn.run applies its dictConfig after this module is imported.
    uvicorn_config = pytest.importorskip('uvicorn.config')
    logging.config.dictConfig(uvicorn_config.LOGGING_CONFIG)

    assert 'c0ffee' not in _access_line('/sales-ai?call_db_id=1&ctk=1.c0ffee')

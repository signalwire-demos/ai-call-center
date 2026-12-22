"""The dashboard's word for a call's status.

An answered call reads as the AI's only when the AI has it; a person's call
is listed as theirs.
"""
import pytest


@pytest.mark.parametrize('module', ['app.api.calls', 'app.api.webhooks'])
@pytest.mark.parametrize('handler, shown', [('human', 'active'), ('ai', 'ai_active'), (None, 'ai_active')])
def test_an_answered_call_reads_as_whoever_has_it(module, handler, shown):
    import importlib
    mapper = importlib.import_module(module).map_to_dashboard_status
    assert mapper('answered', handler) == shown


def test_other_statuses_read_as_before():
    from app.api.calls import map_to_dashboard_status
    assert map_to_dashboard_status('ringing') == 'waiting'
    assert map_to_dashboard_status('ended', 'human') == 'completed'
    assert map_to_dashboard_status('active', 'human') == 'active'

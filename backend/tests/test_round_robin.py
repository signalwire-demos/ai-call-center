"""Round-robin gives each agent a turn, whoever is busy at the moment."""
from app.services.queue_service import QueueService


class _Redis:
    def __init__(self):
        self.kv = {}

    def get(self, key):
        return self.kv.get(key)

    def set(self, key, value, **_k):
        self.kv[key] = str(value)


def _qs():
    return QueueService(_Redis(), workspace_id=1)


def test_an_agent_is_not_skipped_when_the_one_before_goes_busy():
    """The cursor is not a position in the list of free agents: when A takes
    a call and leaves the list, position 1 of [B, C] would give the next call
    to C."""
    qs = _qs()
    assert qs._strategy_round_robin('sales', ['1', '2', '3']) == '1'
    assert qs._strategy_round_robin('sales', ['2', '3']) == '2'
    assert qs._strategy_round_robin('sales', ['1', '3']) == '3'
    assert qs._strategy_round_robin('sales', ['1', '2', '3']) == '1'


def test_everyone_free_takes_turns_in_order_and_ids_sort_as_numbers():
    qs = _qs()
    picks = [qs._strategy_round_robin('sales', ['10', '9', '2']) for _ in range(4)]
    assert picks == ['2', '9', '10', '2']


def test_a_cursor_left_by_the_old_position_scheme_still_works():
    qs = _qs()
    qs.redis.set(qs._ws_rr_key('sales'), 1)
    assert qs._strategy_round_robin('sales', ['5', '6']) == '5'

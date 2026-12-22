"""Which agents have a browser open (app/services/agent_sockets), and what
routing does about an agent without one.

A server restart closes connections without a disconnect, so connection ids
on record can outlive the browser. An agent whose browser is gone must not
look connected and stay Available, or every offer to them costs a caller
25 s.
"""
import json
import time
from datetime import datetime

import pytest

from app import db
from app.models import Call
from app.services import agent_presence, agent_sockets
from app.services.queue_service import QueueService

from test_queue_delegation import (  # noqa: F401  (fixtures)
    QUEUE_SLUG, app, make_workspace, redis, seed_agent, seed_queue,
)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """No tabs held by 'this process', a process long past its start, and
    background tasks recorded rather than run."""
    import app as app_pkg
    monkeypatch.setattr(agent_sockets, '_held', {})
    monkeypatch.setattr(agent_sockets, '_held_sets', {})
    monkeypatch.setattr(agent_sockets, 'STARTED_AT', 0.0)
    started = []
    monkeypatch.setattr(app_pkg.socketio, 'start_background_task', lambda fn, *a: started.append((fn, a)))
    return started


def _browserless(redis, agent):
    redis.delete(f'agent_synthetic:{agent.id}')


def _status(redis, agent):
    return (QueueService(redis).get_agent_status(str(agent.id)) or {}).get('status')


# ------------------------------------------------------------ the record

def test_a_tab_held_by_a_live_process_counts(redis):
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)
    assert agent_sockets.live_tabs(7) == 1


def test_tabs_whose_process_stopped_are_dropped(redis):
    """A process that stops runs no disconnect handler; its heartbeat stops."""
    agent_sockets.beat(redis)
    redis.set('socket_owner:ghost', 'a-process-that-stopped')
    redis.sadd('user:7:clients', 'ghost', 'from-before-owners-were-recorded')

    assert agent_sockets.live_tabs(7) == 0
    assert redis.smembers('user:7:clients') == set()


def test_a_synthetic_agent_counts_as_one_tab(redis):
    agent_sockets.mark_synthetic(7)
    assert agent_sockets.has_browser(7)


# ------------------------------------------------------------ routing

def test_dispatch_skips_an_agent_with_no_browser_and_takes_them_offline(app, redis):
    workspace = make_workspace()
    seed_queue(workspace)
    gone = seed_agent(workspace, redis, 'gone', ['en-US'])
    here = seed_agent(workspace, redis, 'here', ['en-US'])
    _browserless(redis, gone)

    qs = QueueService(redis, workspace_id=workspace.id)
    assert qs.get_available_agents(QUEUE_SLUG) == [str(here.id)]

    assert _status(redis, gone) == 'offline'
    assert str(gone.id) not in redis.smembers('agents:available')


def test_the_sweep_offlines_agents_at_their_desk_with_no_browser(app, redis):
    """But not one on a live call (their line's own events handle that), and
    never a status they chose."""
    workspace = make_workspace()
    seed_queue(workspace)
    waiting, wrapping, talking, resting = (
        seed_agent(workspace, redis, name, ['en-US']) for name in ('w', 'x', 't', 'r'))
    qs = QueueService(redis, workspace_id=workspace.id)
    call = Call(signalwire_call_sid='live-1', workspace_id=workspace.id, user_id=talking.id,
                assigned_agent_id=talking.id, destination='+15555550100', destination_type='phone',
                direction='inbound', status='active', created_at=datetime.utcnow())
    db.session.add(call)
    db.session.commit()
    qs.set_agent_status(str(waiting.id), 'available')
    qs.set_agent_status(str(wrapping.id), 'after-call')
    qs.set_agent_status(str(talking.id), 'busy', current_call_id='live-1')
    qs.set_agent_status(str(resting.id), 'break')
    for agent in (waiting, wrapping, talking, resting):
        _browserless(redis, agent)

    assert agent_presence.sweep_browserless(qs) == 2

    assert _status(redis, waiting) == 'offline'
    assert _status(redis, wrapping) == 'offline'
    assert _status(redis, talking) == 'busy'
    assert _status(redis, resting) == 'break'


def test_a_call_that_ends_for_an_agent_with_no_browser_leaves_them_offline(app, redis):
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'ed', ['en-US'])
    call = Call(signalwire_call_sid='ending-1', workspace_id=workspace.id, user_id=agent.id,
                assigned_agent_id=agent.id, destination='+15555550100', destination_type='phone',
                direction='inbound', status='active', created_at=datetime.utcnow())
    db.session.add(call)
    db.session.commit()
    qs = QueueService(redis, workspace_id=workspace.id)
    qs.set_agent_status(str(agent.id), 'busy', current_call_id='ending-1')
    _browserless(redis, agent)
    call.status, call.ended_at = 'ended', datetime.utcnow()  # as the call's end does first
    db.session.commit()

    assert agent_presence.release_from_call(agent.id, call, talking=True, qs=qs) == 'offline'
    assert _status(redis, agent) == 'offline'
    # What a browser coming back restores: the wrap-up they were owed.
    assert json.loads(redis.get(f'presence_demoted:{agent.id}'))['status'] == 'after-call'


# ------------------------------------------------- tabs coming back

def test_a_lapsed_heartbeat_does_not_lose_tabs_that_are_still_open(redis):
    """A check while the beat had lapsed (Redis unreachable for a minute)
    drops the process's connections; its next beat records them again."""
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)
    redis.delete(f'socket_worker:{agent_sockets.WORKER_ID}')
    assert agent_sockets.live_tabs(7) == 0

    assert agent_sockets.beat(redis) == {'7'}

    assert agent_sockets.live_tabs(7) == 1


def test_routing_passes_by_an_agent_in_the_disconnect_grace_without_demoting(app, redis):
    """A reload or a blip: no offers meanwhile, but no Offline either."""
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'reloading', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    qs.set_agent_status(str(agent.id), 'available')
    _browserless(redis, agent)
    redis.set(f'browser_gone:{agent.id}', str(time.time()))

    assert qs.get_available_agents(QUEUE_SLUG) == []
    assert _status(redis, agent) == 'available'
    assert agent_presence.sweep_browserless(qs) == 0


def test_wrap_up_taken_by_no_browser_comes_back_as_wrap_up(app, redis, _clock):
    """Restored as Available, a reloaded agent would be offered a call in the
    middle of their wrap-up."""
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'wrapping', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    qs.set_agent_status(str(agent.id), 'after-call', current_call_id='done-call')
    _browserless(redis, agent)

    assert agent_presence.demote_browserless(agent.id, qs=qs) == 'offline'
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-back', agent.id)

    assert agent_presence.browser_back(agent.id) == 'after-call'
    assert _status(redis, agent) == 'after-call'
    assert [fn.__name__ for fn, _ in _clock] == ['_end_wrap_up']


def _busy_then_back(redis, agent, qs, **busy):
    agent_presence.request_status(agent.id, 'busy', **busy)
    _browserless(redis, agent)
    assert agent_presence.demote_browserless(agent.id, qs=qs) == 'offline'
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-back', agent.id)
    return agent_presence.browser_back(agent.id)


def test_busy_only_for_a_leg_the_closed_tab_held_comes_back_available(app, redis, monkeypatch):
    """Busy for a backup ring or a Whisper the page joined: the leg went with
    the tab. Restored as Busy, nothing would free them and they would get no
    calls."""
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'observing', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    monkeypatch.setattr(agent_presence, '_queue_service', lambda: qs)

    assert _busy_then_back(redis, agent, qs, for_leg=True) == 'available'


def test_a_leg_still_up_when_only_the_socket_dropped_keeps_them_busy(app, redis, monkeypatch):
    """Only the page's socket went; its line into the conference didn't.
    Made Available, they would be offered calls in the middle of the Whisper."""
    from app import db
    from app.models import Conference, ConferenceParticipant
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'still-whispering', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    monkeypatch.setattr(agent_presence, '_queue_service', lambda: qs)
    conference = Conference(workspace_id=workspace.id, conference_name='interaction-whispered',
                            conference_type='interaction', status='active')
    db.session.add(conference)
    db.session.flush()
    db.session.add(ConferenceParticipant(workspace_id=workspace.id, conference_id=conference.id,
                                         participant_type='supervisor', participant_id=str(agent.id),
                                         call_sid='whisper-leg', status='active', joined_at=datetime.utcnow()))
    db.session.commit()

    assert _busy_then_back(redis, agent, qs, for_leg=True) == 'busy'


def test_a_busy_of_their_own_comes_back_busy(app, redis, monkeypatch):
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'chose-busy', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    monkeypatch.setattr(agent_presence, '_queue_service', lambda: qs)

    assert _busy_then_back(redis, agent, qs) == 'busy'


def test_a_busy_chosen_after_a_leg_comes_back_busy(app, redis, monkeypatch):
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'chose-busy-later', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    monkeypatch.setattr(agent_presence, '_queue_service', lambda: qs)
    agent_presence.request_status(agent.id, 'busy', for_leg=True)

    assert _busy_then_back(redis, agent, qs) == 'busy'


def _whispering(redis, monkeypatch, name, **busy):
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, name, ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    monkeypatch.setattr(agent_presence, '_queue_service', lambda: qs)
    agent_presence.request_status(agent.id, 'busy', **busy)
    return agent


def test_a_busy_for_a_leg_ends_in_wrap_up_when_the_leg_leaves(app, redis, monkeypatch, _clock):
    """Their tab closed mid-Whisper while another tab stayed open: no
    demotion, and nothing freed the Busy."""
    agent = _whispering(redis, monkeypatch, 'whispered', for_leg=True)

    assert agent_presence.leg_left(agent.id, 'whisper-leg') == 'after-call'
    assert _status(redis, agent) == 'after-call'
    assert [fn.__name__ for fn, _ in _clock] == ['_end_wrap_up']


def _in_conference(agent, leg_sid, name):
    from app import db
    from app.models import Conference, ConferenceParticipant
    conference = Conference(workspace_id=agent.workspace_id, conference_name=name,
                            conference_type='interaction', status='active')
    db.session.add(conference)
    db.session.flush()
    db.session.add(ConferenceParticipant(workspace_id=agent.workspace_id, conference_id=conference.id,
                                         participant_type='supervisor', participant_id=str(agent.id),
                                         call_sid=leg_sid, status='active', joined_at=datetime.utcnow()))
    db.session.commit()


def test_the_leaving_line_itself_does_not_keep_them_busy(app, redis, monkeypatch, _clock):
    # The leave event is handled before that line's participant row is
    # marked left: counted as a live leg, the Busy would never end.
    agent = _whispering(redis, monkeypatch, 'whisper-leaving', for_leg=True)
    _in_conference(agent, 'whisper-leg', 'interaction-whispered-1')

    assert agent_presence.leg_left(agent.id, 'whisper-leg') == 'after-call'


def test_another_line_still_in_a_call_keeps_them_busy(app, redis, monkeypatch, _clock):
    agent = _whispering(redis, monkeypatch, 'whisper-two-calls', for_leg=True)
    _in_conference(agent, 'whisper-leg', 'interaction-whispered-2')
    _in_conference(agent, 'barge-leg', 'interaction-barged')

    assert agent_presence.leg_left(agent.id, 'whisper-leg') is None
    assert _status(redis, agent) == 'busy'


def test_a_busy_of_their_own_is_left_when_a_leg_leaves(app, redis, monkeypatch):
    agent = _whispering(redis, monkeypatch, 'chose-busy-whispering')

    assert agent_presence.leg_left(agent.id, 'whisper-leg') is None
    assert _status(redis, agent) == 'busy'


def test_a_tab_that_connects_while_the_demotion_runs_is_restored(app, redis, monkeypatch):
    """Its connect found nothing to restore yet; the demotion looks again."""
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'racing', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    qs.set_agent_status(str(agent.id), 'available')
    answers = iter([False, True])
    monkeypatch.setattr(agent_sockets, 'has_browser', lambda _uid: next(answers))

    assert agent_presence.sweep_browserless(qs) == 0

    assert _status(redis, agent) == 'available'
    assert redis.get(f'presence_demoted:{agent.id}') is None


def test_the_sweep_waits_while_a_restarted_process_tabs_reconnect(app, redis, monkeypatch):
    workspace = make_workspace()
    seed_queue(workspace)
    agent = seed_agent(workspace, redis, 'returning', ['en-US'])
    qs = QueueService(redis, workspace_id=workspace.id)
    qs.set_agent_status(str(agent.id), 'available')
    _browserless(redis, agent)
    monkeypatch.setattr(agent_sockets, 'STARTED_AT', time.time())

    assert agent_presence.sweep_browserless(qs) == 0
    assert _status(redis, agent) == 'available'


# ------------------------------------------ closed tabs stay closed

def test_a_connection_that_closes_while_redis_is_down_is_not_recorded_again(redis, monkeypatch):
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)

    def _down(*_a, **_k):
        raise ConnectionError('redis down')

    with monkeypatch.context() as down:  # only this; the fixtures' patches stay
        down.setattr(redis, 'delete', _down)
        agent_sockets.forget('sid-1')

    # Its owner record is left behind, but the connection is off the list.
    assert redis.get('socket_owner:sid-1')
    assert agent_sockets.beat(redis) == set()
    assert agent_sockets.live_tabs(7) == 0


def test_a_forgotten_connection_is_not_written_back_by_a_beat(redis):
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)

    agent_sockets.forget('sid-1')
    agent_sockets.beat(redis)

    assert redis.smembers('user:7:clients') == set()
    assert agent_sockets.live_tabs(7) == 0


# ------------------------------------------- workspace client sets

def test_a_closed_connection_leaves_every_set_it_was_in(redis):
    """The process that held it knows which; nothing is searched for."""
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)
    agent_sockets.in_set('sid-1', 'ws_clients:3')
    agent_sockets.in_set('sid-1', 'ws_clients:9')   # an operator watching
    agent_sockets.connected('sid-2', 8)
    agent_sockets.in_set('sid-2', 'ws_clients:3')

    assert agent_sockets.forget('sid-1') == '7'

    assert redis.smembers('user:7:clients') == set()
    assert redis.smembers('ws_clients:3') == {'sid-2'}
    assert redis.smembers('ws_clients:9') == set()
    assert agent_sockets.forget('never-signed-in') is None


def test_leaving_a_workspace_set_is_not_undone_by_a_beat(redis):
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)
    agent_sockets.in_set('sid-1', 'ws_clients:9')

    agent_sockets.out_of_set('sid-1', 'ws_clients:9')
    agent_sockets.beat(redis)

    assert redis.smembers('ws_clients:9') == set()


def test_a_lapsed_heartbeat_does_not_lose_a_workspace_watcher(redis):
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)
    agent_sockets.in_set('sid-1', 'ws_clients:3')
    redis.delete(f'socket_worker:{agent_sockets.WORKER_ID}')
    assert agent_sockets.live_in('ws_clients:3') == 0

    agent_sockets.beat(redis)

    assert agent_sockets.live_in('ws_clients:3') == 1


def test_the_wallboard_skips_workspaces_whose_connections_are_gone(redis):
    """A server process that stops runs no disconnect: its connections kept
    their workspaces 'watched', and the 5 s wallboard ran for them for good."""
    from app.services.ws_rooms import active_socket_workspace_ids
    agent_sockets.beat(redis)
    agent_sockets.connected('sid-1', 7)
    agent_sockets.in_set('sid-1', 'ws_clients:3')
    redis.set('socket_owner:ghost', 'a-process-that-stopped')
    redis.sadd('ws_clients:4', 'ghost', 'no-owner-recorded')
    redis.sadd('ws_clients:3', 'ghost')

    assert active_socket_workspace_ids(redis) == [3]
    assert redis.smembers('ws_clients:3') == {'sid-1'}
    assert redis.smembers('ws_clients:4') == set()

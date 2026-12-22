"""Queue order: priority 1 is the most urgent.

The AI marks an urgent caller 2 and a low-urgency one 8, and the priority
routing strategy treats 3 and under as urgent, so the queue's score puts the
lower number first. The other way round, an urgent caller waits behind
everyone and a low-urgency one jumps the line, told they are first.
"""
import json

import pytest
from flask import Flask

from app import db
from app.models import Workspace
from app.services.queue_service import QueueService

from test_queue_delegation import FakeRedis as ZsetRedis


@pytest.fixture()
def service():
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
                      TESTING=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        ws = Workspace(name='Priority WS')
        db.session.add(ws)
        db.session.commit()
        yield QueueService(ZsetRedis(), workspace_id=ws.id)
        db.session.remove()
        db.drop_all()


def _line(service, queue='support'):
    return [json.loads(member)['call_id']
            for member in service.redis.zrange(service._ws_queue_key(queue), 0, -1)]


def test_the_most_urgent_caller_is_first_in_line(service):
    service.enqueue_call('low', 'support', priority=8)
    service.enqueue_call('medium', 'support', priority=5)
    service.enqueue_call('urgent', 'support', priority=2)

    assert _line(service) == ['urgent', 'medium', 'low']


def test_callers_of_the_same_priority_wait_in_arrival_order(service):
    service.enqueue_call('first', 'support', priority=5)
    service.enqueue_call('second', 'support', priority=5)

    assert _line(service) == ['first', 'second']

"""The scenario harness's synthetic agent (/api/testing/answer-as-agent).

Its leg fetches the join document itself, the token in its own url, and the
far end of the dial only answers. It does not dial the agent-conference
Fabric address with the token in the query string, as the desktop's SDK
does: a REST dial reaches that address through an internal SIP hop that
drops the query string, so the document fetched would have no token and the
agent would never join.
"""
from datetime import timedelta

import pytest
import requests
from flask import Flask

from app import db
from app.api import testing_harness as harness
from app.models import Call, User, Workspace

PUBLIC = 'https://public.example'


class _Resp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.content = b'x'
        self.text = str(body)

    def json(self):
        return self._body


@pytest.fixture()
def world(monkeypatch):
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://', SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='harness-test-secret', SECRET_KEY='harness-test-secret',
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1), JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
        TESTING=True,
    )
    db.init_app(app)
    for name, value in (('SIGNALWIRE_SPACE', 'space.example'), ('SIGNALWIRE_PROJECT_ID', 'p'),
                        ('SIGNALWIRE_API_TOKEN', 't'), ('SIGNALWIRE_FROM_NUMBER', '+15550000001')):
        monkeypatch.setenv(name, value)
    import app.utils.url_utils as url_utils
    monkeypatch.setattr(url_utils, 'get_base_url', lambda **_: PUBLIC)

    posts = []
    replies = {}

    def fake_post(url, **kwargs):
        posts.append((url, kwargs.get('json')))
        for fragment, reply in replies.items():
            if fragment in url:
                return reply
        raise AssertionError(f'unexpected POST {url}')

    monkeypatch.setattr(requests, 'post', fake_post)

    with app.app_context():
        db.create_all()
        ws = Workspace(name='Harness WS')
        db.session.add(ws)
        db.session.flush()
        agent = User(workspace_id=ws.id, email='nina-agent@harness.invalid', password_hash='x',
                     name='Nina agent', role='agent')
        db.session.add(agent)
        db.session.flush()
        call = Call(workspace_id=ws.id, user_id=agent.id, signalwire_call_sid='caller-sid',
                    from_number='+15555550100', destination='+15555550200', destination_type='phone',
                    direction='inbound', handler_type='ai', status='assigned',
                    assigned_agent_id=agent.id, conference_name='interaction-caller-sid')
        db.session.add(call)
        db.session.commit()
        yield {'app': app, 'ws': ws, 'call': call, 'posts': posts, 'replies': replies}
        db.session.remove()
        db.drop_all()


def _answer(world):
    body = {'workspace_id': world['ws'].id, 'name': 'nina-agent', 'wait_seconds': 1}
    with world['app'].test_request_context('/', method='POST', json=body):
        resp = harness.answer_as_agent.__wrapped__()
    if isinstance(resp, tuple):
        return resp[0].get_json(), resp[1]
    return resp.get_json(), resp.status_code


def test_the_agents_leg_fetches_the_join_document_with_its_token(world):
    world['replies'].update({
        '/api/conferences/prepare-join': _Resp(200, {
            'token': 'tok-123', 'dial_address': '/public/agent-conference-swml?token=tok-123'}),
        '/api/calling/calls': _Resp(200, {'id': 'agent-leg'}),
    })
    body, status = _answer(world)
    assert status == 200 and body['answered'] is True and body['agent_leg_id'] == 'agent-leg'

    prepare, dial = world['posts']
    assert prepare[1] == {'conference_name': 'interaction-caller-sid', 'call_id': str(world['call'].id)}
    params = dial[1]['params']
    assert dial[1]['command'] == 'dial'
    # The leg runs the join document itself; the Fabric address (whose query
    # string a REST dial loses) is not dialled.
    assert params['url'] == f'{PUBLIC}/api/conferences/agent-conference?token=tok-123'
    assert 'to' not in params
    assert params['to_script']['sections']['main'][0] == 'answer'
    assert params['from'] == '+15550000001'


def test_no_token_from_prepare_join_dials_nothing(world):
    world['replies']['/api/conferences/prepare-join'] = _Resp(200, {'conference_name': 'x'})
    body, status = _answer(world)
    assert status == 502 and body == {'answered': False, 'reason': 'prepare-join returned no token'}
    assert [url for url, _ in world['posts'] if '/api/calling/calls' in url] == []

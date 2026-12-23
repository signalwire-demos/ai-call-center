"""Agent whisper: the AI's summary read to the agent before they join.

The caller waits on "an agent is joining you now" while it plays, so each
workspace decides whether its agents hear it (Settings > Call Handling >
Agent Whisper). The join document asks the call's workspace, and reads
anything it cannot resolve as on.
"""
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app import db
from app.models import Call, User, Workspace
from app.models.system_config import SystemConfig
from app.services import call_handling_settings
from app.utils.jwt_utils import generate_tokens


@pytest.fixture()
def whisper_app():
    from app.api.admin import admin_bp
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite://',
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        JWT_SECRET_KEY='whisper-test-secret',
        JWT_ACCESS_TOKEN_EXPIRES=timedelta(hours=1),
        JWT_REFRESH_TOKEN_EXPIRES=timedelta(days=1),
        SECRET_KEY='whisper-test-secret',
        TESTING=True,
    )
    db.init_app(app)
    app.register_blueprint(admin_bp, url_prefix='/api/admin')
    with app.app_context():
        db.create_all()
        ws, other_ws = Workspace(name='Whisper WS'), Workspace(name='Other WS')
        db.session.add_all([ws, other_ws])
        db.session.flush()
        admin = User(workspace_id=ws.id, email='admin@example.test', password_hash='x',
                     name='Admin', role='admin')
        agent = User(workspace_id=ws.id, email='agent@example.test', password_hash='x',
                     name='Agent', role='agent')
        db.session.add_all([admin, agent])
        db.session.flush()

        def make_call(workspace):
            call = Call(
                workspace_id=workspace.id, user_id=agent.id,
                signalwire_call_sid=f'sid-{workspace.id}',
                from_number='+15555550100', destination='+15555550200',
                destination_type='phone', direction='inbound',
                handler_type='human', status='active', queue_id='support',
                created_at=datetime.utcnow(),
            )
            db.session.add(call)
            db.session.commit()
            return call

        db.session.commit()

        def as_user(user):
            return {'Authorization': f"Bearer {generate_tokens(user.id)['access_token']}"}

        yield {
            'client': app.test_client(), 'ws': ws, 'other_ws': other_ws,
            'admin': admin, 'agent': agent, 'make_call': make_call, 'as_user': as_user,
        }
        db.session.remove()
        db.drop_all()


def _save(workspace_id, value):
    SystemConfig.set('call_handling.agent_whisper', value, workspace_id=workspace_id)


# ------------------------------------------------------------- the setting

def test_it_is_on_until_a_workspace_turns_it_off(whisper_app):
    assert call_handling_settings.defaults()['agent_whisper'] is True
    assert call_handling_settings.get_settings(whisper_app['ws'].id)['agent_whisper'] is True
    _save(whisper_app['ws'].id, 'false')
    assert call_handling_settings.get_settings(whisper_app['ws'].id)['agent_whisper'] is False
    assert call_handling_settings.get_settings(whisper_app['other_ws'].id)['agent_whisper'] is True


def test_a_workspace_value_wins_over_the_global_one(whisper_app):
    _save(SystemConfig.GLOBAL_WORKSPACE_ID, 'false')
    assert call_handling_settings.get_settings(whisper_app['other_ws'].id)['agent_whisper'] is False
    _save(whisper_app['ws'].id, 'true')
    assert call_handling_settings.get_settings(whisper_app['ws'].id)['agent_whisper'] is True


def test_a_bad_stored_value_falls_back_to_on(whisper_app):
    _save(whisper_app['ws'].id, 'sometimes')
    assert call_handling_settings.get_settings(whisper_app['ws'].id)['agent_whisper'] is True


@pytest.mark.parametrize('value', ['no', 'false', 0, None])
def test_only_true_or_false_is_accepted(value):
    store, errors = call_handling_settings.validate({'agent_whisper': value})
    assert store == {} and errors == ['agent_whisper must be true or false']


# ------------------------------------------------------------- the join reads it

def test_the_join_reads_the_calls_workspace(whisper_app):
    from app.api.conferences import _agent_whisper_on
    call = whisper_app['make_call'](whisper_app['other_ws'])
    agent_id = whisper_app['agent'].id
    _save(whisper_app['ws'].id, 'false')
    # The agent's workspace turned it off; the call's did not.
    assert _agent_whisper_on(call.id, agent_id) is True
    _save(whisper_app['other_ws'].id, 'false')
    assert _agent_whisper_on(call.id, agent_id) is False


def test_without_a_call_the_join_reads_the_agents_workspace(whisper_app):
    from app.api.conferences import _agent_whisper_on
    agent_id = whisper_app['agent'].id
    assert _agent_whisper_on(None, agent_id) is True
    _save(whisper_app['ws'].id, 'false')
    assert _agent_whisper_on(None, agent_id) is False
    assert _agent_whisper_on(99999, agent_id) is False


def test_an_id_it_cannot_read_is_on(whisper_app):
    from app.api.conferences import _agent_whisper_on
    _save(SystemConfig.GLOBAL_WORKSPACE_ID, 'false')
    assert _agent_whisper_on('not-an-id', whisper_app['agent'].id) is True


# ------------------------------------------------------------- the admin sets it

def test_an_admin_reads_and_saves_it(whisper_app):
    client, headers = whisper_app['client'], whisper_app['as_user'](whisper_app['admin'])
    body = client.get('/api/admin/call-handling-settings', headers=headers).get_json()
    assert body['settings']['agent_whisper'] is True and body['defaults']['agent_whisper'] is True
    resp = client.put('/api/admin/call-handling-settings', headers=headers,
                      json={'agent_whisper': False})
    assert resp.status_code == 200 and resp.get_json()['settings']['agent_whisper'] is False
    assert call_handling_settings.get_settings(whisper_app['ws'].id)['agent_whisper'] is False
    # A save that leaves it out keeps it.
    client.put('/api/admin/call-handling-settings', headers=headers, json={})
    assert call_handling_settings.get_settings(whisper_app['ws'].id)['agent_whisper'] is False


def test_a_bad_save_changes_nothing(whisper_app):
    client, headers = whisper_app['client'], whisper_app['as_user'](whisper_app['admin'])
    resp = client.put('/api/admin/call-handling-settings', headers=headers,
                      json={'agent_whisper': 'no'})
    assert resp.status_code == 400
    assert call_handling_settings.get_settings(whisper_app['ws'].id)['agent_whisper'] is True


def test_agents_cannot_change_it(whisper_app):
    client, headers = whisper_app['client'], whisper_app['as_user'](whisper_app['agent'])
    assert client.get('/api/admin/call-handling-settings', headers=headers).status_code == 403
    assert client.put('/api/admin/call-handling-settings', headers=headers,
                      json={'agent_whisper': False}).status_code == 403

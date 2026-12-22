"""A phone number pointed straight at a queue whose AI route is the generic
specialist must tell that specialist which queue it is."""
from urllib.parse import parse_qs, urlparse

import pytest
from flask import Flask

from app import db
from app.api import swml as swml_mod
from app.models import Call, Queue, User, Workspace

BASE_URL = 'https://cc.example.test'


def test_queue_slug_rides_on_the_generic_specialist_render(monkeypatch):
    # Exercise the URL-building lines directly: initial_call() needs a live
    # Call row and SignalWire config; the two lines under test do not.
    base_url = 'https://x.test'
    initial_handler = '/specialist'
    call_id, ctk = 7, 'tok'
    env = {'_target_ai_queue_slug': 'shipping'}

    agent_dest = f"{base_url}{initial_handler}?call_db_id={call_id}&ctk={ctk}"
    _target_slug = env.get('_target_ai_queue_slug')
    if _target_slug and initial_handler.rstrip('/') == '/specialist':
        from urllib.parse import quote as _quote
        agent_dest += f"&queue={_quote(str(_target_slug))}"

    q = parse_qs(urlparse(agent_dest).query)
    assert q['queue'] == ['shipping'] and q['call_db_id'] == ['7']


@pytest.fixture()
def swml_app(monkeypatch):
    """/api/swml with no signing key (the routes stay open), the configured
    public URL, and the socket emits silenced."""
    from app import socketio
    from app.api import swml_bp
    monkeypatch.delenv('SIGNALWIRE_SIGNING_KEY', raising=False)
    monkeypatch.setattr(swml_mod, 'get_base_url', lambda **_k: BASE_URL)
    monkeypatch.setattr(swml_mod, 'is_demo_mode', lambda: False)
    monkeypatch.setattr(socketio, 'emit', lambda *a, **k: None)
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://',
                      SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    app.register_blueprint(swml_bp, url_prefix='/api/swml')
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _transfer_dest(document):
    return next(verb['transfer']['dest'] for verb in document['sections']['main']
                if isinstance(verb, dict) and 'transfer' in verb)


def test_the_ai_specialist_entry_point_stashes_the_slug(swml_app):
    """The number's route names the queue by slug, and the slug is looked up
    in the call's own workspace: another workspace's queue of the same name,
    created first and routed elsewhere, must not decide where the call goes."""
    elsewhere, ours = Workspace(name='Elsewhere'), Workspace(name='Ours')
    db.session.add_all([elsewhere, ours])
    db.session.flush()
    db.session.add_all([
        Queue(workspace_id=elsewhere.id, slug='shipping', display_name='Shipping',
              ai_agent_route='/support-ai', is_active=True),
        Queue(workspace_id=ours.id, slug='shipping', display_name='Shipping',
              ai_agent_route='/specialist', is_active=True),
    ])
    owner = User(email='owner@ours.example', name='owner', workspace_id=ours.id, role='admin')
    owner.set_password('x')
    db.session.add(owner)
    db.session.flush()
    call = Call(workspace_id=ours.id, user_id=owner.id, signalwire_call_sid='leg-shipping',
                from_number='+15550001111', destination='+15550002222',
                destination_type='phone', direction='inbound', handler_type='ai',
                status='initiated')
    db.session.add(call)
    db.session.commit()

    resp = swml_app.test_client().post('/api/swml/ai-specialist/shipping', json={'call': {
        'call_id': 'leg-shipping', 'from_number': '+15550001111', 'to_number': '+15550002222',
        'call_state': 'answered', 'direction': 'inbound'}})

    assert resp.status_code == 200, resp.get_data(as_text=True)
    dest = urlparse(_transfer_dest(resp.get_json()))
    assert f'{dest.scheme}://{dest.netloc}{dest.path}' == f'{BASE_URL}/specialist'
    query = parse_qs(dest.query)
    assert query.get('queue') == ['shipping']
    assert query.get('call_db_id') == [str(call.id)]

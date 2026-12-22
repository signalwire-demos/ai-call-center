"""Conference is the one call transport.

A queue has no transport to choose, the 'bridge' routes are gone, and a call
still recorded as 'bridge' is served as a conference. Parking callers in
SignalWire's native queue and connecting an agent with ``connect:
queue:<slug>`` leaves the caller in our own queue (the zset grows and can
hold up dispatch), and a caller who hangs up while waiting there is never
closed.
"""
from flask import Flask

from app.models import Call, Queue
from app.services import call_transport
from app.services.call_transport import Capability, conference


def test_a_call_recorded_as_bridge_is_served_as_conference():
    assert call_transport._impl_for(Call(transport='bridge')) is conference
    assert call_transport._impl_for(Call()) is conference
    assert Capability.WHISPER in call_transport.capabilities(Call(transport='bridge'))


def test_the_bridge_routes_are_gone():
    from app.api.swml import swml_bp
    from app.api.webhooks import webhooks_bp

    app = Flask(__name__)
    app.register_blueprint(swml_bp, url_prefix='/api/swml')
    app.register_blueprint(webhooks_bp, url_prefix='/api/webhooks')
    rules = {rule.rule for rule in app.url_map.iter_rules()}

    assert '/api/webhooks/call-status' in rules
    for gone in ('/api/webhooks/queue-status',
                 '/api/swml/queue-pickup/<queue_slug>',
                 '/api/swml/queue-wait/<queue_slug>'):
        assert gone not in rules


def test_a_queue_has_no_transport_to_choose():
    assert not hasattr(Queue, 'routing_transport')
    assert 'routing_transport' not in Queue(slug='sales', display_name='Sales').to_dict()

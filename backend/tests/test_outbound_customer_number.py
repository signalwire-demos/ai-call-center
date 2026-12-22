"""A call we placed: the customer is its destination, not its from_number.

On an outbound call (agent outbound, AI outbound, a callback) from_number is
our own number. When such a call reaches a queue, /route resolves the
contact from the destination. Resolved from from_number, our own number's
contact would be screen-popped to the agent, the customer's name written
onto it, and the call would leave the customer's history.
"""
from app import db
from app.models import Call, Contact
from call_tokens import for_call

from test_ai_leg_handoff import route  # noqa: F401  (fixture)
from test_end_reason_classification import _make_call, app  # noqa: F401  (fixture)

OUR_NUMBER = '+15005550006'
CUSTOMER = '+15555550177'


def test_a_call_we_placed_reports_its_destination_as_the_customer(app):
    call = _make_call(direction='outbound', from_number=OUR_NUMBER, destination=CUSTOMER)
    assert call.customer_number == CUSTOMER
    inbound = _make_call(direction='inbound', from_number=CUSTOMER, destination=OUR_NUMBER)
    assert inbound.customer_number == CUSTOMER


def test_an_outbound_call_reaching_a_queue_keeps_its_customers_contact(route):
    call = _make_call(status='ai_active', direction='outbound', from_number=OUR_NUMBER, destination=CUSTOMER)
    customer = Contact(workspace_id=call.workspace_id, phone=CUSTOMER, first_name='Pat')
    db.session.add(customer)
    db.session.flush()
    call.contact_id = customer.id
    db.session.commit()

    from flask import current_app
    resp = current_app.test_client().post(for_call('/api/queues/sales/route', call.id), json={'call': {
        'call_id': call.signalwire_call_sid, 'from_number': OUR_NUMBER, 'to_number': CUSTOMER}})
    assert resp.status_code == 200

    db.session.expire_all()
    assert db.session.get(Call, call.id).contact_id == customer.id
    assert Contact.query.filter_by(phone=OUR_NUMBER).count() == 0


def test_a_leg_the_backend_never_saw_is_not_queued(route):
    # Calls are created by the inbound routes. A hand-off naming a leg with
    # no row is refused, whatever call its token is for.
    from flask import current_app
    resp = current_app.test_client().post(for_call('/api/queues/sales/route', 4242), json={'call': {
        'call_id': 'never-seen-leg', 'from_number': CUSTOMER, 'to_number': OUR_NUMBER}})
    assert resp.status_code == 403
    assert Call.query.filter_by(signalwire_call_sid='never-seen-leg').count() == 0

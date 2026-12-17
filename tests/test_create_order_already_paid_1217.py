"""17 Dec: "Pay" again on a trip paid at Razorpay but never verified (the app died after paying)
must not issue a second order. create-order asks the gateway first, as retry does; a gateway error
reads as unpaid and the order is issued (fail open, same as retry)."""
import pytest

from servers.payments.models import Payment, PaymentOrder
from test_payment_gateway_contract import _client, paid_trip, rzp  # noqa: F401

pytestmark = pytest.mark.django_db
CREATE = '/api/v1/payments/create-order/'


def _create(paid_trip):  # noqa: F811
    return _client(paid_trip.rider).post(CREATE, {'trip_id': paid_trip.trip.id}, format='json')


def test_paid_at_the_gateway_answers_already_paid_and_issues_no_order(rzp, paid_trip):  # noqa: F811
    first = _create(paid_trip)
    assert first.status_code == 201, first.content
    rzp.server.add_payment(Payment.objects.get(trip_id=paid_trip.trip).gateway_order_id, 'captured')
    orders = len(rzp.created_bodies)

    again = _create(paid_trip)
    assert again.status_code == 409, again.content
    assert again.json()['error']['code'] == 'ALREADY_PAID'
    assert len(rzp.created_bodies) == orders and PaymentOrder.objects.count() == 1
    paid_trip.trip.refresh_from_db()
    assert paid_trip.trip.payment_status == 'completed'
    assert Payment.objects.get(trip_id=paid_trip.trip).status == 'completed'


def test_not_paid_at_the_gateway_issues_a_new_order(rzp, paid_trip):  # noqa: F811
    assert _create(paid_trip).status_code == 201
    again = _create(paid_trip)
    assert again.status_code == 201, again.content
    assert len(rzp.created_bodies) == 2 and PaymentOrder.objects.count() == 2


def test_a_gateway_error_on_the_check_still_issues_the_order(rzp, paid_trip):  # noqa: F811
    assert _create(paid_trip).status_code == 201
    rzp.server.fail('GET', r'/orders/[^/]+$', 500)
    again = _create(paid_trip)
    assert again.status_code == 201, again.content
    assert len(rzp.created_bodies) == 2
    assert Payment.objects.get(trip_id=paid_trip.trip).status == 'processing'

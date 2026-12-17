"""17 Dec QA (trip B): a Razorpay CARD payment read "PAID BY UPI". The order has no method; the
payment entity's `method` is recorded on settlement and the trip says `paid_with`. A label only."""
import pytest

import razorpay_support as rz
from test_payment_gateway_contract import _client, paid_trip, rzp  # noqa: F401
from servers.payments.models import Payment

pytestmark = pytest.mark.django_db
CREATE, VERIFY = '/api/v1/payments/create-order/', '/api/v1/payments/verify/'


def _checkout(rzp, paid_trip, method):  # noqa: F811
    assert _client(paid_trip.rider).post(CREATE, {'trip_id': paid_trip.trip.id}, format='json').status_code == 201
    order_id = Payment.objects.get(trip_id=paid_trip.trip).gateway_order_id
    pay = rzp.server.add_payment(order_id, 'captured')
    pay['method'] = method
    return order_id, pay


def _paid_with(paid_trip):  # noqa: F811
    res = _client(paid_trip.rider).get(f'/api/v1/ride/trip/{paid_trip.trip.id}/')
    assert res.status_code == 200, res.content
    return res.json()['data']['paid_with']


@pytest.mark.parametrize('method', ['card', 'upi', 'netbanking'])
def test_verify_records_the_payment_entitys_method(rzp, paid_trip, method):  # noqa: F811
    assert _paid_with(paid_trip) is None  # nothing paid yet
    order_id, pay = _checkout(rzp, paid_trip, method)
    proof = rzp.checkout_proof(order_id, pay['id'])
    res = _client(paid_trip.rider).post(VERIFY, {'razorpay_order_id': order_id, 'razorpay_payment_id': pay['id'],
                                                 'razorpay_signature': proof['signature']}, format='json')
    assert res.status_code == 200, res.content
    paid_trip.trip.refresh_from_db()
    assert paid_trip.trip.payment_method == 'online' and paid_trip.trip.payment_status == 'completed'
    assert _paid_with(paid_trip) == method


def test_the_webhook_records_the_method_from_the_signed_entity(rzp, paid_trip, api_client):  # noqa: F811
    _, pay = _checkout(rzp, paid_trip, 'card')
    body = rz.webhook_body('payment.captured', payment=pay)
    res = api_client.post('/api/v1/webhooks/razorpay/', data=body, content_type='application/json',
                          HTTP_X_RAZORPAY_SIGNATURE=rz.sign(body, rz.WEBHOOK_SECRET))
    assert res.status_code == 200, res.content
    assert Payment.objects.get(trip_id=paid_trip.trip).status == 'completed'
    assert _paid_with(paid_trip) == 'card'


def test_a_failed_lookup_or_unknown_method_never_fails_the_payment(rzp, paid_trip, monkeypatch):  # noqa: F811
    order_id, pay = _checkout(rzp, paid_trip, 'something-new')
    proof = rzp.checkout_proof(order_id, pay['id'])
    res = _client(paid_trip.rider).post(VERIFY, {'razorpay_order_id': order_id, 'razorpay_payment_id': pay['id'],
                                                 'razorpay_signature': proof['signature']}, format='json')
    assert res.status_code == 200 and _paid_with(paid_trip) is None

    from servers.payments import instrument
    p = Payment.objects.get(trip_id=paid_trip.trip)

    class Down:
        def get_payment(self, _):
            raise RuntimeError('timeout')
    assert instrument.fetch_and_record(p, Down()) == ''


def test_the_qa_diagnostic_is_qa_only_and_prints_no_personal_data(rzp, paid_trip, api_client, settings):  # noqa: F811
    from io import StringIO

    from django.core.management import call_command
    from django.core.management.base import CommandError

    _, pay = _checkout(rzp, paid_trip, 'card')
    pay.update({'email': 'rider@example.test', 'contact': '+919990003001', 'vpa': 'someone@okaxis'})
    body = rz.webhook_body('payment.captured', payment=pay)
    api_client.post('/api/v1/webhooks/razorpay/', data=body, content_type='application/json',
                    HTTP_X_RAZORPAY_SIGNATURE=rz.sign(body, rz.WEBHOOK_SECRET))
    paid_trip.rider.email = 'rider@example.test'
    paid_trip.rider.save()
    for env, prod in (('development', False), ('production', True), ('qa', True)):
        settings.ENVIRONMENT, settings.IS_PRODUCTION = env, prod
        with pytest.raises(CommandError):
            call_command('qa_trip_payments', rider=paid_trip.rider.id)
    settings.ENVIRONMENT, settings.IS_PRODUCTION = 'qa', False
    out = StringIO()
    call_command('qa_trip_payments', rider=paid_trip.rider.id, stdout=out)
    text = out.getvalue()
    assert f'trip {paid_trip.trip.id} ' in text and 'payment_status=completed' in text
    assert 'instrument=card' in text and 'webhook payment.captured' in text and 'method=card' in text
    assert '@' not in text and '9990003001' not in text and 'Banjara' not in text

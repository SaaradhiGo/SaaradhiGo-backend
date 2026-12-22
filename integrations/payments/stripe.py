"""Stripe payments (USA): card payments through PaymentIntents (13 Nov; was a stub).

  * Order:   POST /v1/payment_intents {amount (cents), currency usd, payment_method_types[]=card,
             metadata[trip_id]}, Idempotency-Key = our receipt. The client confirms it with
             Stripe.js using `client_secret`; nothing card-shaped ever reaches this server.
  * Proof:   Stripe has no client-side signature. `verify_payment_signature` re-reads the intent
             and is True only when Stripe says `succeeded` (money moves on Stripe's word only).
  * Refunds: POST /v1/refunds {payment_intent, amount?}, Idempotency-Key = the refund reference.
  * Webhook: STRIPE_WEBHOOK_SECRET; see integrations/stripe_http.py and
             servers/payments/stripe_webhooks.py.
Settings: STRIPE_SECRET_KEY, STRIPE_PUBLISHABLE_KEY, STRIPE_WEBHOOK_SECRET (test keys on QA).
"""

import logging

from django.conf import settings

from base.money import to_major_string
from integrations import stripe_http as stripe
from servers.payments.payment_gateways.base_gateway import BasePaymentGateway

logger = logging.getLogger(__name__)


def _refused(code, data):
    """A non-200 answer. Only a clear refusal carries a decline code; a 5xx, a 429 or an idempotency
    error leaves the outcome unknown ({'unknown': True}): resend the same request, never a new one."""
    err = (data or {}).get('error') or {}
    if code >= 500 or code == 429 or err.get('type') == 'idempotency_error':
        return {'error': stripe.error_text(data), 'unknown': True}
    return {'error': stripe.error_text(data), 'decline_code': err.get('decline_code') or err.get('code') or ''}


def _positive_minor(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class StripeGateway(BasePaymentGateway):
    CURRENCIES = ('USD',)

    def get_name(self):
        return 'stripe'

    def supported_currencies(self):
        return self.CURRENCIES

    def not_configured_reason(self, kind='payments'):
        refusal = stripe.key_refusal(stripe.secret_key())
        return f'stripe: {refusal}' if refusal else None

    def __bool__(self):
        return self.not_configured_reason() is None

    @property
    def available(self):
        return bool(self)

    def create_order(self, amount_minor, trip_id=None, currency='USD', customer_id=None,
                     receipt=None, notes=None, **_):
        if not self or str(currency).upper() not in self.CURRENCIES or not _positive_minor(amount_minor):
            logger.error('stripe create_order refused (configured=%s currency=%s)', bool(self), currency)
            return None
        ref = receipt or (f'trip_{trip_id}' if trip_id is not None else None)
        metadata = {k: str(v) for k, v in (('trip_id', trip_id), ('customer_id', customer_id),
                                           ('reference', ref)) if v is not None}
        metadata.update({k: str(v) for k, v in (notes or {}).items()})
        try:
            code, data = stripe.request('POST', '/payment_intents', {
                'amount': amount_minor, 'currency': 'usd', 'payment_method_types': ['card'],
                'metadata': metadata}, idempotency_key=f'pi_{ref}' if ref else None)
        except stripe.StripeTransportError as exc:
            logger.error('stripe create_order transport failure: %s', exc)
            return None
        if code != 200 or not data.get('id'):
            logger.error('stripe create_order failed: HTTP %s %s', code, stripe.error_text(data))
            return None
        return {
            'gateway': 'stripe', 'gateway_order_id': data['id'], 'order_id': data['id'],
            'id': data['id'], 'client_secret': data.get('client_secret'),
            'publishable_key': getattr(settings, 'STRIPE_PUBLISHABLE_KEY', '') or '',
            'amount': data.get('amount', amount_minor), 'currency': 'USD',
            'order_amount': to_major_string(amount_minor, 'USD'), 'receipt': ref,
            'status': data.get('status'),
        }

    # ---- 14 Nov (USA): hold at booking, capture at trip end, tips off-session ------------------

    def create_customer(self, user):
        try:
            code, data = stripe.request('POST', '/customers', {'metadata': {'user_id': str(user.id)}},
                                        idempotency_key=f'cus_user_{user.id}')
        except stripe.StripeTransportError:
            return None
        return data.get('id') if code == 200 else None

    def create_hold(self, amount_minor, *, currency='USD', customer_id=None, reference=None, metadata=None):
        """A PaymentIntent for exactly `amount_minor`, captured later; saved for an off-session tip.
        Card only (16 Nov ruling): Stripe refuses `payment_method_types` on this API version, so
        redirect methods (Klarna, Cash App, Amazon Pay, bank) are off and a card-only payment method
        configuration narrows it to cards and wallets when one is set."""
        if not self or not _positive_minor(amount_minor):
            return None
        body = {'amount': amount_minor, 'currency': str(currency).lower(), 'capture_method': 'manual',
                'automatic_payment_methods': {'enabled': 'true', 'allow_redirects': 'never'},
                'metadata': {k: str(v) for k, v in (metadata or {}).items()}}
        if customer_id:
            body.update({'customer': customer_id, 'setup_future_usage': 'off_session'})
        from django.conf import settings
        if getattr(settings, 'STRIPE_RIDE_PAYMENT_METHOD_CONFIGURATION', ''):
            body['payment_method_configuration'] = settings.STRIPE_RIDE_PAYMENT_METHOD_CONFIGURATION
        try:
            code, data = stripe.request('POST', '/payment_intents', body,
                                        idempotency_key=f'hold_{reference}' if reference else None)
        except stripe.StripeTransportError as exc:
            logger.error('stripe create_hold transport failure: %s', exc)
            return None
        return data if code == 200 and data.get('id') else None

    def get_intent(self, intent_id):
        return self._intent(intent_id) if self and intent_id else None

    def capture_hold(self, intent_id, amount_minor, reference=None):
        if not self or not _positive_minor(amount_minor):
            return None
        try:
            code, data = stripe.request('POST', f'/payment_intents/{intent_id}/capture',
                                        {'amount_to_capture': amount_minor},
                                        idempotency_key=f'cap_{reference}' if reference else None)
        except stripe.StripeTransportError as exc:
            # No answer: the capture may or may not have happened. Never read as a decline.
            return {'error': type(exc).__name__, 'transport': True}
        if code == 409:
            # Idempotency key in use: the same capture is in flight elsewhere.
            return {'error': stripe.error_text(data), 'conflict': True}
        return data if code == 200 else _refused(code, data)

    def release_hold(self, intent_id):
        try:
            code, _ = stripe.request('POST', f'/payment_intents/{intent_id}/cancel', {})
        except stripe.StripeTransportError:
            return False
        return code == 200

    def charge_saved(self, customer_id, payment_method_id, amount_minor, *, currency='USD', reference=None,
                     metadata=None):
        """Charge the saved card off-session (a tip, an unpaid trip). The intent; a refusal as
        {'error', 'decline_code'}; no answer as {'transport': True} (it may have been charged)."""
        if not self or not _positive_minor(amount_minor):
            return None
        try:
            code, data = stripe.request('POST', '/payment_intents', {
                'amount': amount_minor, 'currency': str(currency).lower(), 'customer': customer_id,
                'payment_method': payment_method_id, 'off_session': 'true', 'confirm': 'true',
                'metadata': {k: str(v) for k, v in (metadata or {}).items()}},
                idempotency_key=f'tip_{reference}' if reference else None)
        except stripe.StripeTransportError as exc:
            return {'error': type(exc).__name__, 'transport': True}
        if code == 409:
            return {'error': stripe.error_text(data), 'conflict': True}
        return data if code == 200 else _refused(code, data)

    def create_setup_intent(self, customer_id, *, reference=None, metadata=None):
        """Save a card for later off-session charges, charging nothing now (22 Dec, owner)."""
        if not self or not customer_id:
            return None
        body = {'customer': customer_id, 'usage': 'off_session',
                'automatic_payment_methods': {'enabled': 'true', 'allow_redirects': 'never'},
                'metadata': {k: str(v) for k, v in (metadata or {}).items()}}
        from django.conf import settings
        if getattr(settings, 'STRIPE_RIDE_PAYMENT_METHOD_CONFIGURATION', ''):
            body['payment_method_configuration'] = settings.STRIPE_RIDE_PAYMENT_METHOD_CONFIGURATION
        try:
            code, data = stripe.request('POST', '/setup_intents', body,
                                        idempotency_key=f'seti_{reference}' if reference else None)
        except stripe.StripeTransportError as exc:
            logger.error('stripe create_setup_intent transport failure: %s', exc)
            return None
        return data if code == 200 and data.get('id') else None

    def get_setup_intent(self, setup_intent_id):
        return self._get(f'/setup_intents/{setup_intent_id}') if self and setup_intent_id else None

    def get_payment_method(self, payment_method_id):
        return self._get(f'/payment_methods/{payment_method_id}') if self and payment_method_id else None

    def detach_payment_method(self, payment_method_id):
        try:
            code, _ = stripe.request('POST', f'/payment_methods/{payment_method_id}/detach', {})
        except stripe.StripeTransportError:
            return False
        return code == 200

    def _get(self, path):
        try:
            code, data = stripe.request('GET', path)
        except stripe.StripeTransportError:
            return None
        return data if code == 200 and data.get('id') else None

    def find_charge(self, reference):
        """The off-session charge made with metadata charge_ref=`reference`: the intent, {} when
        Stripe has none, None when Stripe does not answer."""
        if not self or not reference:
            return None
        try:
            code, data = stripe.request('GET', '/payment_intents/search',
                                        params={'query': f"metadata['charge_ref']:'{reference}'"})
        except stripe.StripeTransportError:
            return None
        if code != 200:
            return None
        found = data.get('data') or []
        return next((i for i in found if i.get('status') == 'succeeded'), found[0] if found else {})

    def list_charge(self, customer_id, created_gte, reference):
        """The same lookup through the customer's intent list (search lags): the intent, {} when
        none carries `reference`, None when Stripe does not answer."""
        if not self or not customer_id or not reference:
            return None
        params = {'customer': customer_id, 'created[gte]': created_gte, 'limit': 100}
        while True:
            try:
                code, data = stripe.request('GET', '/payment_intents', params=dict(params))
            except stripe.StripeTransportError:
                return None
            if code != 200:
                return None
            page = data.get('data') or []
            hit = next((i for i in page if (i.get('metadata') or {}).get('charge_ref') == reference), None)
            if hit is not None:
                return hit
            if not data.get('has_more') or not page:
                return {}
            params['starting_after'] = page[-1]['id']

    def _intent(self, intent_id):
        try:
            code, data = stripe.request('GET', f'/payment_intents/{intent_id}')
        except stripe.StripeTransportError:
            return None
        return data if code == 200 and data.get('id') else None

    def get_order_status(self, order_id):
        if not self or not order_id:
            return None
        data = self._intent(order_id)
        if data is None:
            return None
        paid = data.get('status') == 'succeeded'
        amount = data.get('amount_received') if paid else data.get('amount')
        return {
            'gateway': 'stripe', 'order_id': order_id,
            'order_status': 'PAID' if paid else str(data.get('status') or '').upper(),
            'order_amount': to_major_string(amount, 'USD') if isinstance(amount, int) else None,
            'order_amount_minor': data.get('amount'), 'amount_paid_minor': data.get('amount_received'),
            'order_currency': 'USD',
            'payment_status': 'SUCCESS' if paid else str(data.get('status') or '').upper(),
            'payment_id': data.get('latest_charge') or data['id'],
        }

    def verify_payment_signature(self, order_id, payment_id=None, signature=None):
        """No client signature exists for Stripe: True only when Stripe says the intent succeeded."""
        if not self or not order_id:
            return False
        data = self._intent(order_id)
        return bool(data) and data.get('status') == 'succeeded'

    def verify_webhook_signature(self, body, signature, timestamp=None):
        secret = getattr(settings, 'STRIPE_WEBHOOK_SECRET', '') or ''
        if not secret:
            logger.error('stripe webhook rejected: STRIPE_WEBHOOK_SECRET is not set')
            return False
        return stripe.verify_signature(body, signature, secret)

    def create_refund(self, payment_id, amount_minor=None, currency='USD', refund_reference=None):
        if not self or not payment_id:
            return None
        if amount_minor is not None and not _positive_minor(amount_minor):
            return None
        reference = refund_reference or (f'rf_{payment_id}' if amount_minor is None
                                         else f'rf_{payment_id}_{amount_minor}')
        key = 'payment_intent' if str(payment_id).startswith('pi_') else 'charge'
        payload = {key: payment_id, 'metadata': {'reference': reference}}
        if amount_minor is not None:
            payload['amount'] = amount_minor
        try:
            code, data = stripe.request('POST', '/refunds', payload, idempotency_key=reference)
        except stripe.StripeTransportError as exc:
            logger.error('stripe create_refund transport failure: %s', exc)
            return None
        if code != 200 or not data.get('id') or data.get('status') == 'failed':
            logger.error('stripe create_refund failed: HTTP %s %s', code, stripe.error_text(data))
            return None
        return {'gateway': 'stripe', 'refund_id': reference, 'stripe_refund_id': data['id'],
                'status': str(data.get('status') or 'pending').upper(), 'amount': data.get('amount')}

    def create_upi_payout(self, upi_id, amount_minor, purpose='payout', currency='USD', **_):
        logger.warning('create_upi_payout refused: stripe payments adapter does not pay out')
        return None

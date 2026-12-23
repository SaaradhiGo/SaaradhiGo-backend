"""A fake card processor for QA (14 Nov, USA), like the fake payout provider: no money moves.

Used ONLY when `CARD_FAKE_ALLOWED` is on and never in production (`IS_PRODUCTION`), so the
Idaho journey (hold at booking, capture at trip end, a tip) can run on QA before Stripe test keys
are set. Every hold is authorised at once; capture and tips succeed. The web says plainly that
no card is charged. With Stripe keys configured, Stripe is used instead.
"""
import uuid

from django.conf import settings


def allowed():
    return bool(getattr(settings, 'CARD_FAKE_ALLOWED', False)) and not getattr(settings, 'IS_PRODUCTION', True)


class FakeCardGateway:
    def get_name(self):
        return 'fake_card'

    def __bool__(self):
        return allowed()

    def create_customer(self, user):
        return f'cus_fake_{user.id}'

    def create_hold(self, amount_minor, *, currency='USD', customer_id=None, reference=None, metadata=None):
        return {'id': f'pi_fake_{uuid.uuid4().hex[:16]}', 'client_secret': '', 'status': 'requires_capture',
                'amount': amount_minor}

    def get_intent(self, intent_id):
        return {'id': intent_id, 'status': 'requires_capture', 'payment_method': 'pm_fake_visa_4242'}

    def capture_hold(self, intent_id, amount_minor, reference=None):
        return {'id': intent_id, 'status': 'succeeded', 'latest_charge': f'ch_fake_{uuid.uuid4().hex[:12]}',
                'payment_method': 'pm_fake_visa_4242', 'amount_received': amount_minor}

    def release_hold(self, intent_id):
        return True

    def find_charge(self, reference):
        return {}  # the fake never loses an answer

    def list_charge(self, customer_id, created_gte, reference):
        return {}

    def charge_saved(self, customer_id, payment_method_id, amount_minor, *, currency='USD', reference=None,
                     metadata=None):
        return {'id': f'pi_fake_tip_{uuid.uuid4().hex[:12]}', 'status': 'succeeded'}

    def create_setup_intent(self, customer_id, *, reference=None, metadata=None):
        # The id carries the customer and the rider, so get_setup_intent can answer without state.
        user_id = (metadata or {}).get('user_id', '')
        return {'id': f'seti_fake_{customer_id}__{user_id}__{uuid.uuid4().hex[:8]}', 'client_secret': '',
                'status': 'succeeded', 'customer': customer_id, 'payment_method': 'pm_fake_visa_4242',
                'metadata': {'user_id': str(user_id)}}

    def get_setup_intent(self, setup_intent_id):
        parts = str(setup_intent_id).removeprefix('seti_fake_').split('__')
        if len(parts) != 3:
            return None
        return {'id': setup_intent_id, 'status': 'succeeded', 'customer': parts[0],
                'payment_method': 'pm_fake_visa_4242', 'metadata': {'user_id': parts[1]}}

    def get_payment_method(self, payment_method_id):
        return {'id': payment_method_id, 'card': {'brand': 'visa', 'last4': '4242', 'exp_month': 12,
                                                  'exp_year': 2030}}

    def detach_payment_method(self, payment_method_id):
        return True

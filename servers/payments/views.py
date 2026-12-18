from base import refs
import json
import logging
from django.conf import settings
from django.utils import timezone
from decimal import Decimal, InvalidOperation
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.decorators import api_view, permission_classes
from rest_framework.views import APIView
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from django.db import models, transaction, IntegrityError
from base.utils import success_response, error_response
from base.money import (
    currency_for_trip, format_money, from_minor, normalize_currency, parse_input, to_minor,
)
from servers.payments.models import Payment, TransactionHistory, PaymentGateway, WebhookEvent
from servers.payments.payment_gateways.factory import (
    country_for_trip, get_payment_gateway, get_payment_gateway_for_payments,
    get_payment_gateway_for_payouts, get_webhook_verifier,
)
from servers.ride.models import Trip

logger = logging.getLogger(__name__)


def _online_payment_currency(gateway, trip):
    """Resolve the currency for an online order, or refuse the order.

    Returns `(currency, error_response_or_None)`.

    Every `create_order` call passed `currency='INR'` as a literal. With one
    market that was simply true. With two it becomes a silent mischarge: a
    $30.83 fare sent to a rupee-only gateway is charged as Rs.30.83 -- about a
    ninetieth of what is owed -- and the Payment row records a currency the
    rider never paid in. Nothing errors; the money is just wrong.

    So the currency comes from the trip, and a gateway that cannot settle it
    refuses the order instead of charging the wrong amount. This does not
    enable any gateway in any new market -- it is the guard that makes the
    absence of one visible.
    """
    currency = normalize_currency(currency_for_trip(trip))
    supported = tuple(gateway.supported_currencies())
    if currency in supported:
        return currency, None

    logger.error(
        'online payment refused: trip=%s is priced in %s and gateway %s '
        'settles only in %s. No gateway is configured for this market.',
        getattr(trip, 'id', None), currency, gateway.get_name(), supported,
    )
    return None, error_response(
        code='CURRENCY_NOT_SUPPORTED',
        message=(
            'Online payment is not available for this trip. '
            'Please choose another payment method.'
        ),
        field='payment_method',
        issue=(
            f'Trip is priced in {currency}; gateway '
            f'{gateway.get_name()} settles only in {", ".join(supported)}'
        ),
        status=status.HTTP_503_SERVICE_UNAVAILABLE,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_order(request):
    """
    Create a payment order for a completed trip.
    
    Expected: { "trip_id": int }
    Returns: Payment gateway order details to be used by frontend checkout.
    """
    trip_id = request.data.get('trip_id')

    if not trip_id:
        return error_response(
            code='MISSING_FIELDS',
            message='trip_id is required',
            field='trip_id',
            issue='Provide the trip ID to create a payment order',
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        trip = Trip.objects.select_related('status_id', 'driver_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'No trip with id {trip_id}',
            status=status.HTTP_404_NOT_FOUND
        )

    # Verify trip belongs to this user
    if trip.user_id_id != request.user.id:
        return error_response(
            code='FORBIDDEN',
            message='You can only pay for your own trips',
            field='trip_id',
            issue='Trip does not belong to this user',
            status=status.HTTP_403_FORBIDDEN
        )

    # Verify trip is completed
    if not trip.status_id or trip.status_id.status_code != 'completed':
        return error_response(
            code='INVALID_STATE',
            message='Payment can only be made for completed trips',
            field='trip_id',
            issue=f'Trip status: {trip.status_id.status_code if trip.status_id else "pending"}',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Check if payment already exists
    if trip.end_rule == 'platform_funded':
        return error_response(
            code='NOT_CHARGED',
            message='This trip was ended by SaaradhiGo and you were not charged.',
            field='trip_id', issue='Platform-funded operator end',
            status=status.HTTP_409_CONFLICT
        )

    existing = Payment.objects.filter(trip_id=trip, status='completed').first()
    if existing:
        return error_response(
            code='ALREADY_PAID',
            message='Payment already completed for this trip',
            field='trip_id',
            issue=f'Payment {existing.id} already completed',
            status=status.HTTP_409_CONFLICT
        )

    from servers.promotions.rider_promos import is_fully_covered
    if is_fully_covered(trip):
        return error_response(
            code='NOT_CHARGED',
            message='A promotion covered this trip, so you were not charged.',
            field='trip_id', issue='Fully covered by a promotion',
            status=status.HTTP_409_CONFLICT
        )

    # What the RIDER pays: the fare less any promo discount (platform-funded, module 12).
    # Settlement and driver earnings still read the full fare.
    from servers.promotions.rider_promos import payable_minor
    amount_minor = payable_minor(trip)
    amount = from_minor(amount_minor, trip.currency)
    if not amount or amount <= 0:
        return error_response(
            code='INVALID_AMOUNT',
            message='No valid fare amount for this trip',
            field='amount',
            issue='Trip has no estimated or final fare',
            status=status.HTTP_400_BAD_REQUEST
        )

    # A saved-card charge Stripe has not answered yet may have taken the money: no second payment.
    from servers.payments.unpaid import _charges
    if _charges(trip).filter(status='pending').exists():
        return error_response(
            code='PAYMENT_IN_PROGRESS',
            message='A card payment for this trip is still being confirmed. Try again in a few minutes.',
            field='trip_id', issue='Saved-card charge awaiting an answer',
            status=status.HTTP_409_CONFLICT
        )

    # Get the payment gateway configured for the trip's country (never another country's)
    gateway = get_payment_gateway(country=country_for_trip(trip))
    if not gateway:
        return error_response(
            code='PAYMENT_GATEWAY_ERROR',
            message='No payment gateway configured',
            field='payment_gateway',
            issue='Payment gateway not available',
            status=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    # Create payment order using gateway. Pass the real rider phone and email
    # so receipts and Cashfree-dashboard rows carry the actual customer's
    # identity, not the placeholder phone/email that used to ship on every
    # order (security audit H5).
    pay_currency, currency_error = _online_payment_currency(gateway, trip)
    if currency_error is not None:
        return currency_error

    # Paid at the gateway but never verified (the app died after paying, then "Pay" again): ask the
    # gateway before issuing another order, as retry does. No lock is held while it is asked; a
    # gateway error reads as unpaid and the order is issued (fail open, same as retry).
    open_payment = (Payment.objects.filter(trip_id=trip).exclude(status='refunded')
                    .order_by('-created_at').first())
    if (open_payment is not None and open_payment.status in ('processing', 'failed')
            and _settle_payment_if_paid_at_gateway(trip.id, gateway)):
        return error_response(
            code='ALREADY_PAID',
            message='This trip is already paid. You will not be charged again.',
            field='trip_id',
            issue=f'Payment {open_payment.id} was paid at the gateway',
            status=status.HTTP_409_CONFLICT
        )

    order = gateway.create_order(
        amount_minor=amount_minor,
        trip_id=trip.id,
        currency=pay_currency,
        customer_id=str(request.user.id),
        customer_phone=request.user.phone_number,
        customer_email=request.user.email,
    )
    logger.info(f"Payment order created via {gateway.get_name()}: order_id={order.get('order_id') if order else None}")
    if not order:
        return error_response(
            code='PAYMENT_GATEWAY_ERROR',
            message='Failed to create payment order. Please try again.',
            field='payment_gateway',
            issue=f'{gateway.get_name()} order creation failed',
            status=status.HTTP_502_BAD_GATEWAY
        )

    # Under the trip lock the saved-card charge claim also takes: a charge claimed while the order
    # was being made wins, and this checkout is not recorded (the order is never paid).
    with transaction.atomic():
        Trip.objects.select_for_update(of=('self',)).get(pk=trip.pk)
        if _charges(trip).filter(status='pending').exists():
            return error_response(
                code='PAYMENT_IN_PROGRESS',
                message='A card payment for this trip is still being confirmed. Try again in a few minutes.',
                field='trip_id', issue='Saved-card charge awaiting an answer',
                status=status.HTTP_409_CONFLICT
            )
        # Create or update Payment record (never a saved-card charge row: each is one Stripe attempt)
        from servers.payments.unpaid import CHARGE_KIND
        payment = next((p for p in Payment.objects.filter(trip_id=trip, user_id=request.user).order_by('-created_at')
                        if (p.gateway_metadata or {}).get('kind') != CHARGE_KIND), None)

        if payment and payment.status in ['pending', 'processing', 'failed']:
            # Update existing record
            payment.amount = amount
            payment.method = 'online'
            payment.status = 'processing'
            payment.payment_gateway = gateway.get_name()
            payment.gateway_order_id = str(order.get('order_id') or order.get('gateway_order_id', ''))
            payment.gateway_metadata = order
            payment.cashfree_order_id = str(order.get('order_id') or order.get('gateway_order_id', ''))
            payment.cashfree_payment_session_id = order.get('payment_session_id')
            payment.save()
        else:
            # Create new record
            payment = Payment.objects.create(
                trip_id=trip,
                user_id=request.user,
                amount=amount,
                method='online',
                status='processing',
                payment_gateway=gateway.get_name(),
                gateway_order_id=str(order.get('order_id') or order.get('gateway_order_id', '')),
                gateway_metadata=order,
                cashfree_order_id=str(order.get('order_id') or order.get('gateway_order_id', '')),
                cashfree_payment_session_id=order.get('payment_session_id'),
            )
        # Every order this payment is issued is kept (AUDIT 27.76): a rider who opened checkout twice and
        # paid the first one is still matched.
        from servers.payments.orders import remember

        remember(payment, payment.gateway_order_id, gateway.get_name())
    logger.info(f"Payment created/updated: {payment}")

    # Prepare response based on gateway
    response_data = {
        'payment_id': payment.id,
        'gateway': gateway.get_name(),
        'gateway_order_id': order.get('id') or order.get('order_id'),
        'amount': str(amount),
        'amount_paise': order.get('amount') or str(amount_minor),
        'currency': order.get('currency') or pay_currency,
        'trip_id': trip.id,
        'description': f'Payment for {refs.trip_ref(trip)}',
        'prefill': {
            'name': request.user.full_name or '',
            'contact': request.user.phone_number or '',
            'email': request.user.email or '',
        }
    }

    # Add Cashfree-specific fields
    response_data['cashfree_payment_session_id'] = order.get('payment_session_id')
    response_data['cashfree_app_id'] = getattr(settings, 'CASHFREE_APP_ID', '')
    response_data['order_token'] = order.get('order_token')

    # Razorpay Checkout needs: the order id, the PUBLIC key id, the amount (paise) and currency.
    # Added only for a Razorpay order, so the Cashfree response keeps exactly its old shape.
    if gateway.get_name() == PaymentGateway.RAZORPAY:
        response_data['order_id'] = order.get('order_id')
        response_data['key_id'] = order.get('key_id')
    # Stripe (13 Nov, US card): the PaymentIntent the browser confirms with Stripe.js.
    if gateway.get_name() == 'stripe':
        response_data['order_id'] = order.get('order_id')
        response_data['client_secret'] = order.get('client_secret')
        response_data['publishable_key'] = order.get('publishable_key')

    return success_response(response_data, status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def verify_payment(request):
    """
    Client-side payment verification after payment checkout completes.
    
    Expected: {
        "gateway_order_id": str,
        "gateway_payment_id": str,
        "gateway_signature": str,
        "gateway": "cashfree" (optional, auto-detected from payment)
    }
    """
    gateway_order_id = (request.data.get('gateway_order_id')
                        or request.data.get('razorpay_order_id'))
    # Razorpay Checkout returns razorpay_order_id / razorpay_payment_id / razorpay_signature; the
    # generic names are accepted too. Cashfree sends only the order id (confirmed server side).
    gateway_payment_id = (request.data.get('razorpay_payment_id')
                          or request.data.get('gateway_payment_id'))
    gateway_signature = (request.data.get('razorpay_signature')
                         or request.data.get('gateway_signature'))
    gateway_name = request.data.get('gateway')

    if not all([gateway_order_id]):
        return error_response(
            code='MISSING_FIELDS',
            message='gateway_order_id (or razorpay_order_id) is required',
            field='request_body',
            issue='Provide the order id returned by create-order',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Find the payment by ANY order it was issued (AUDIT 27.76), not only the latest.
    from servers.payments.orders import payment_for_order

    payment = payment_for_order(gateway_order_id, user=request.user)
    if payment is None:
        return error_response(
            code='NOT_FOUND',
            message='Payment not found for this order',
            field='gateway_order_id',
            issue=f'No payment found for order {gateway_order_id}',
            status=status.HTTP_404_NOT_FOUND
        )

    from servers.payments.orders import is_late_capture

    if payment.status == 'completed' and not is_late_capture(
            payment, gateway_order_id, request.data.get('razorpay_payment_id')
            or request.data.get('gateway_payment_id')):
        return success_response({
            'message': 'Payment already verified',
            'payment_id': payment.id,
            'status': 'completed',
        }, status.HTTP_200_OK)

    # The payment row, not the request, says which provider took this order.
    gateway_name = payment.payment_gateway or gateway_name or PaymentGateway.CASHFREE

    # Get payment gateway
    gateway = get_payment_gateway(gateway_name)
    if not gateway:
        return error_response(
            code='PAYMENT_GATEWAY_ERROR',
            message=f'Payment gateway {gateway_name} not available',
            field='gateway',
            issue='Payment gateway not configured',
            status=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    if gateway.get_name() == PaymentGateway.RAZORPAY:
        # HMAC-SHA256(order_id|payment_id, key secret), checked in constant time. A bad or missing
        # signature changes nothing (it does not mark the payment failed: the signed webhook or
        # reconciliation still settles a payment that really was captured).
        if not (gateway_payment_id and gateway_signature):
            return error_response(
                code='MISSING_FIELDS',
                message='razorpay_order_id, razorpay_payment_id and razorpay_signature are required',
                field='request_body',
                issue='Post the three values Razorpay Checkout returned',
                status=status.HTTP_400_BAD_REQUEST
            )
        if not gateway.verify_payment_signature(
                gateway_order_id, gateway_payment_id, gateway_signature):
            return error_response(
                code='SIGNATURE_INVALID',
                message='Payment verification failed',
                field='razorpay_signature',
                issue='razorpay signature verification failed',
                status=status.HTTP_400_BAD_REQUEST
            )
        # Auto capture is the normal case; a payment left `authorized` is captured here.
        captured = gateway.ensure_captured(
            gateway_payment_id, payment.amount_minor, payment.currency)
        if captured not in ('captured', 'refunded'):
            return error_response(
                code='PAYMENT_NOT_CAPTURED',
                message='Your payment is still being confirmed. Please check again shortly.',
                field='razorpay_payment_id',
                issue=f'payment status at gateway: {captured}',
                status=status.HTTP_409_CONFLICT
            )
        payment.gateway_payment_id = str(gateway_payment_id)
        payment.gateway_signature = str(gateway_signature)[:512]
        is_valid = True
    else:
        # Verify via the gateway (Cashfree: order status API)
        is_valid = gateway.verify_payment_signature(
            order_id=gateway_order_id
        )
    if not is_valid:
        payment.status = 'failed'
        payment.save()
        return error_response(
            code='SIGNATURE_INVALID',
            message='Payment verification failed',
            field='gateway_signature',
            issue=f'{gateway.get_name()} signature verification failed',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Mark payment as completed: under the row lock (a concurrent webhook or poll may be settling the
    # same order), and never for an order the trip no longer stands on (AUDIT 27.75).
    verified_ids = (payment.gateway_payment_id, payment.gateway_signature)
    with transaction.atomic():
        payment = Payment.objects.select_for_update(of=('self',)).select_related(
            'trip_id', 'trip_id__driver_id').get(pk=payment.pk)
        from servers.payments.late_paid import record as record_late_paid, superseded
        from servers.payments.orders import is_late_capture, settled_by

        if is_late_capture(payment, gateway_order_id, verified_ids[0]):
            record_late_paid(payment, gateway_name=gateway.get_name(),
                             gateway_payment_id=verified_ids[0], source='verify',
                             order_id=gateway_order_id)
            return error_response(
                code='ALREADY_PAID',
                message='This trip was already paid. This payment will be refunded to you.',
                field='payment', issue='The trip was paid by another checkout first',
                status=status.HTTP_409_CONFLICT)
        if payment.status == 'completed':
            return success_response({
                'message': 'Payment already verified',
                'payment_id': payment.id,
                'status': 'completed',
            }, status.HTTP_200_OK)
        payment.gateway_payment_id, payment.gateway_signature = verified_ids

        if superseded(payment):
            record_late_paid(payment, gateway_name=gateway.get_name(),
                             gateway_payment_id=verified_ids[0], source='verify',
                             order_id=gateway_order_id)
            return error_response(
                code='ALREADY_PAID',
                message='This trip was already paid. This payment will be refunded to you.',
                field='payment', issue='The trip was paid another way first',
                status=status.HTTP_409_CONFLICT)
        settled_by(payment, gateway_order_id)
        payment.status = 'completed'
        payment.save()

        # Update replaced payment if exists (for switched payments)
        if hasattr(payment, 'replaces') and payment.replaces:
            original = payment.replaces
            original.status = 'failed'
            original.switch_reason = 'user_requested'
            original.save()

        # Update trip payment status
        trip = payment.trip_id
        trip.payment_status = 'completed'
        trip.payment_method = 'online'
        trip.save(update_fields=['payment_status', 'payment_method'])

        # Create transaction history
        if trip.driver_id:
            TransactionHistory.objects.create(
                trip_id=trip,
                user_id=request.user,
                driver_id=trip.driver_id,
                amount=payment.amount,
                method='online',
                payment_gateway=gateway.get_name(),
                user_name=request.user.full_name or request.user.phone_number,
                status='completed',
            )

            # Driver earning for the online payment: exactly once, also after a cash
            # settlement (a trip switched to online after completion, AUDIT 27.72).
            from servers.driver.utils import settle_paid_by_platform
            settle_paid_by_platform(trip, payment.amount_minor)

    # After the money is settled: what the rider paid with (card, UPI...), for the labels only.
    from servers.payments.instrument import fetch_and_record
    fetch_and_record(payment, gateway)

    return success_response({
        'message': 'Payment verified successfully',
        'payment_id': payment.id,
        'status': 'completed',
        'amount': str(payment.amount),
        'gateway': gateway.get_name(),
    }, status.HTTP_200_OK)
@csrf_exempt
@require_POST
def payment_webhook(request):
    """
    Payment gateway webhook endpoint.
    Handles webhooks from Cashfree.
    POST-only. No JWT auth — verified via gateway signature header.
    """
    if request.method != 'POST':
        return JsonResponse(
            {'error': 'Method not allowed'},
            status=405,
        )

    body = request.body

    # Cashfree V3 uses x-webhook-signature and x-webhook-timestamp
    signature = (
        request.headers.get('x-webhook-signature')
        or request.headers.get('X-Cashfree-Signature')
    )
    timestamp = request.headers.get('x-webhook-timestamp')

    # Determine gateway from headers
    gateway_name = None
    if signature:
        gateway_name = PaymentGateway.CASHFREE

    if not gateway_name:
        return JsonResponse(
            {'error': 'Missing signature header'},
            status=400,
        )

    # Verify the signature first (it needs only the secret, so a deployment whose API credentials
    # are absent still answers a forged delivery with 400), then resolve the usable gateway.
    gateway = get_payment_gateway(gateway_name)
    if not get_webhook_verifier('payments', gateway_name).verify_webhook_signature(
        body,
        signature,
        timestamp,
    ):
        logger.warning(
            f"Webhook signature verification failed "
            f"for {gateway_name}"
        )
        return JsonResponse(
            {'error': 'Invalid signature'},
            status=400,
        )

    if not gateway:
        return JsonResponse(
            {
                'error': (
                    f'Gateway {gateway_name} '
                    'not configured'
                )
            },
            status=503,
        )

    try:
        payload = json.loads(body)

        # ---------------------------------------------------------
        # IDEMPOTENCY / WEBHOOK DEDUPLICATION
        # ---------------------------------------------------------
        event_type = (
            payload.get('type')
            or payload.get('event')
            or ''
        )[:64]

        dedupe_key = signature[:512]

        try:
            with transaction.atomic():
                WebhookEvent.objects.create(
                    gateway=gateway_name,
                    dedupe_key=dedupe_key,
                    event_type=event_type,
                    raw_payload=payload,
                )
        except IntegrityError:
            logger.info(
                f"Payment webhook deduplicated "
                f"(gateway={gateway_name}, "
                f"sig={signature[:16]}...)"
            )
            return JsonResponse(
                {'status': 'already_processed'},
                status=200,
            )

        # ---------------------------------------------------------
        # PROCESS PAYMENT WEBHOOK
        # ---------------------------------------------------------
        response = _handle_cashfree_webhook(
            payload,
            gateway,
        )

        # ---------------------------------------------------------
        # MARK WEBHOOK AS PROCESSED
        # ---------------------------------------------------------
        try:
            WebhookEvent.objects.filter(
                gateway=gateway_name,
                dedupe_key=dedupe_key,
            ).update(
                processed_at=timezone.now(),
                result=(
                    'ok'
                    if response.status_code == 200
                    else 'error'
                ),
            )
        except Exception:
            # Observability failure must not turn a processed
            # payment into a 500 response.
            pass

        return response

    except (json.JSONDecodeError, KeyError) as e:
        logger.error(
            f"Webhook: Invalid payload: {e}"
        )
        return JsonResponse(
            {'error': 'Invalid payload'},
            status=400,
        )

    except Exception as e:
        logger.error(
            f"Webhook: Error processing: {e}"
        )
        return JsonResponse(
            {'error': 'Internal error'},
            status=500,
        )

def _handle_cashfree_webhook(payload, gateway):
    """Handle a payment webhook payload in Cashfree's shape.

    Razorpay deliveries are normalised into this shape by `razorpay_webhooks` and arrive here, so
    one settle path serves every provider. `gateway` names which one (it labels the history row).
    """
    provider = gateway.get_name() if gateway else 'cashfree'
    is_cf = provider == 'cashfree'
    event_type = payload.get('type', '')
    data = payload.get('data', {})
    order_data = data.get('order', {})
    payment_data = data.get('payment', {})
    
    # Extract order and payment IDs (supporting both V2 and V3 structures)
    order_id = order_data.get('order_id') or payload.get('orderId')
    payment_id = payment_data.get('cf_payment_id') or payload.get('referenceId')
    
    # Normalize event name
    is_success = event_type == 'PAYMENT_SUCCESS_WEBHOOK' or payload.get('event') == 'PAYMENT_SUCCESS'
    
    if is_success:
        if not order_id:
            return JsonResponse({'status': 'skipped', 'reason': 'no order_id'}, status=200)

        # Check if it's a Wallet Transaction.
        # NOTE: WalletTransaction only has `gateway_order_id` — unlike
        # Payment which has both `gateway_order_id` and `cashfree_order_id`.
        # The previous Q-filter referencing both fields raised FieldError on
        # every wallet-top-up webhook (QA-8).
        from servers.rider.models import WalletTransaction, Wallet
        wallet_txn_pk = WalletTransaction.objects.filter(
            gateway_order_id=order_id,
        ).values_list('pk', flat=True).first()

        if wallet_txn_pk is not None:
            # Phase-0 closed-loop posture: when WALLET_TOPUPS_ENABLED is False
            # we refuse to credit even on a valid Cashfree webhook. This
            # protects against the case where an older app build (or a
            # racing in-flight order) reaches the webhook after the policy
            # has flipped. The webhook acks 200 OK with a clear reason so
            # Cashfree does not retry forever.
            from django.conf import settings as dj_settings
            if not getattr(dj_settings, 'WALLET_TOPUPS_ENABLED', False):
                logger.warning(
                    'Cashfree Webhook: wallet top-up received but '
                    'WALLET_TOPUPS_ENABLED=False; refusing to credit '
                    'order=%s txn_pk=%s', order_id, wallet_txn_pk,
                )
                return JsonResponse(
                    {'status': 'skipped', 'reason': 'wallet_topups_disabled'},
                    status=200,
                )

            # Server-verify the amount with the gateway. We never credit on
            # webhook-supplied numbers alone — a forged-but-signed body (e.g.
            # from a stolen secret) would otherwise let an attacker mint
            # balance. The gateway's get_order_status is authoritative.
            order_info = gateway.get_order_status(order_id) if gateway else None
            if not order_info or order_info.get('order_status') != 'PAID':
                logger.warning(
                    f"Cashfree Webhook: order {order_id} not PAID at gateway "
                    f"(status={order_info.get('order_status') if order_info else 'unknown'}); "
                    f"refusing to credit wallet"
                )
                return JsonResponse(
                    {'status': 'skipped', 'reason': 'order not PAID at gateway'},
                    status=200,
                )
            try:
                gateway_amount = parse_input(order_info.get('order_amount'))
            except (InvalidOperation, TypeError):
                logger.error(
                    f"Cashfree Webhook: malformed amount from gateway "
                    f"for wallet order {order_id}: {order_info}"
                )
                return JsonResponse(
                    {'status': 'skipped', 'reason': 'malformed gateway amount'},
                    status=200,
                )

            # Atomic + row-locked: prevents a concurrent verify_wallet_payment
            # from double-crediting the same transaction.
            with transaction.atomic():
                wallet_txn = (
                    WalletTransaction.objects.select_for_update().get(pk=wallet_txn_pk)
                )

                if wallet_txn.status == 'completed':
                    return JsonResponse({'status': 'already_completed'}, status=200)

                # Compared in minor units: the gateway's major-unit number is
                # converted by the money helper, once.
                if wallet_txn.amount_minor != to_minor(gateway_amount, wallet_txn.currency):
                    logger.error(
                        f"Cashfree Webhook: wallet amount mismatch order={order_id} "
                        f"txn={wallet_txn.amount} gateway={gateway_amount}; refusing"
                    )
                    return JsonResponse(
                        {'status': 'skipped', 'reason': 'amount mismatch'},
                        status=200,
                    )

                wallet_txn.status = 'completed'
                if is_cf:
                    wallet_txn.cashfree_payment_id = str(payment_id)
                wallet_txn.gateway_payment_id = str(payment_id)
                wallet_txn.save(update_fields=['status', 'cashfree_payment_id', 'gateway_payment_id'])

                wallet, _ = Wallet.objects.select_for_update().get_or_create(
                    user_id=wallet_txn.user_id, scope=Wallet.SCOPE_RIDER,
                )
                wallet.balance_minor = wallet.balance_minor + wallet_txn.amount_minor
                wallet.save(update_fields=['balance_minor'])

            logger.info(
                f"Cashfree Webhook: Wallet Top-up {wallet_txn.id} "
                f"completed for user {wallet_txn.user_id.id} amount={gateway_amount}"
            )
            return JsonResponse({'status': 'ok'}, status=200)

        # Check if it's a Trip Payment.
        # `.get(Q|Q)` raised MultipleObjectsReturned — an unhandled 500 on a
        # webhook, which Cashfree then retries forever — whenever two rows
        # ended up carrying the same order id (retry_payment + switch method
        # both write these columns). Take the newest deterministically.
        # Matched on ANY order the payment was issued (AUDIT 27.76), newest row on a tie.
        from servers.payments.orders import is_late_capture, payment_for_order, settled_by

        payment = payment_for_order(order_id)
        if payment is None:
            logger.warning(f"Cashfree Webhook: No payment/wallet matching order {order_id}")
            return JsonResponse({'status': 'skipped', 'reason': 'payment not found'}, status=200)

        if payment.status == 'completed' and not is_late_capture(payment, order_id, payment_id):
            return JsonResponse({'status': 'already_completed'}, status=200)

        # Confirm with the gateway before moving money, exactly as the wallet
        # top-up path does. A signed body alone is not proof of payment: if
        # the webhook secret ever leaks, a forged-but-valid PAYMENT_SUCCESS
        # would otherwise settle an unpaid trip and credit the driver.
        order_info = gateway.get_order_status(order_id) if gateway else None
        if not order_info or order_info.get('order_status') != 'PAID':
            logger.warning(
                "Cashfree Webhook: trip order %s not PAID at gateway (status=%s); refusing to settle",
                order_id,
                order_info.get('order_status') if order_info else 'unknown',
            )
            return JsonResponse(
                {'status': 'skipped', 'reason': 'order not PAID at gateway'}, status=200,
            )

        try:
            gateway_amount = parse_input(order_info.get('order_amount'))
        except (InvalidOperation, TypeError):
            logger.error(
                "Cashfree Webhook: malformed amount from gateway for trip order %s: %s",
                order_id, order_info,
            )
            return JsonResponse(
                {'status': 'skipped', 'reason': 'malformed gateway amount'}, status=200,
            )

        if payment.amount_minor != to_minor(gateway_amount, payment.currency):
            logger.error(
                "Cashfree Webhook: trip amount mismatch order=%s payment=%s gateway=%s; refusing",
                order_id, payment.amount, gateway_amount,
            )
            return JsonResponse(
                {'status': 'skipped', 'reason': 'amount mismatch'}, status=200,
            )

        with transaction.atomic():
            # Re-read under a row lock so a concurrent /payments/verify/ for
            # the same order cannot settle it twice.
            payment = Payment.objects.select_for_update(of=('self',)).select_related(
                'trip_id', 'trip_id__driver_id',
            ).get(pk=payment.pk)
            from servers.payments.late_paid import record as record_late_paid, superseded

            # Paid by another checkout first (AUDIT 27.76), or the trip was paid another way first
            # (AUDIT 27.75): record, alert, refund this capture.
            if is_late_capture(payment, order_id, payment_id) or (
                    payment.status != 'completed' and superseded(payment)):
                record_late_paid(payment, gateway_name=provider, gateway_payment_id=payment_id,
                                 source='webhook', order_id=order_id)
                return JsonResponse({'status': 'superseded_refunding'}, status=200)
            if payment.status == 'completed':
                return JsonResponse({'status': 'already_completed'}, status=200)

            settled_by(payment, order_id)
            payment.status = 'completed'
            if is_cf:
                payment.cashfree_payment_id = str(payment_id)
            payment.gateway_payment_id = str(payment_id)
            payment.save()

            trip = payment.trip_id
            trip.payment_status = 'completed'
            trip.payment_method = 'online'
            trip.save(update_fields=['payment_status', 'payment_method'])

            if trip.driver_id:
                TransactionHistory.objects.get_or_create(
                    trip_id=trip,
                    gateway_payment_id=str(payment_id),
                    defaults={
                        'user_id': payment.user_id,
                        'driver_id': trip.driver_id,
                        'amount': payment.amount,
                        'method': 'online',
                        'payment_gateway': provider,
                        'cashfree_payment_id': str(payment_id) if is_cf else None,
                        'user_name': payment.user_id.full_name or payment.user_id.phone_number,
                        'status': 'completed',
                    }
                )

                # Driver earning for the online payment: exactly once, also after a cash
                # settlement (a trip switched to online after completion, AUDIT 27.72).
                from servers.driver.utils import settle_paid_by_platform
                settle_paid_by_platform(trip, payment.amount_minor)

        logger.info(f"Cashfree Webhook: Payment {payment.id} completed for trip {trip.id}")
        return JsonResponse({'status': 'ok'}, status=200)

    # Handle other Cashfree events
    elif event_type in ['PAYMENT_FAILED_WEBHOOK'] or payload.get('event') == 'PAYMENT_FAILED':
        logger.info(f"Cashfree Webhook: Payment {order_id} failed")
        return JsonResponse({'status': 'ok'}, status=200)

    # Log other events but don't process
    logger.info(f"Cashfree Webhook: Received event {event_type or payload.get('event')}, ignoring")
    return JsonResponse({'status': 'ok'}, status=200)

@csrf_exempt
@require_POST
def payout_webhook(request):
    """
    Payout gateway webhook endpoint.
    Handles webhooks from Cashfree for payout events.
    POST-only. No JWT auth — verified via gateway signature header.
    """
    if request.method != 'POST':
        return JsonResponse(
            {'error': 'Method not allowed'},
            status=405,
        )

    body = request.body

    # Cashfree V3 uses x-webhook-signature and x-webhook-timestamp
    signature = (
        request.headers.get('x-webhook-signature')
        or request.headers.get('X-Cashfree-Signature')
    )
    timestamp = request.headers.get('x-webhook-timestamp')

    # Determine gateway from headers
    gateway_name = None
    if signature:
        gateway_name = PaymentGateway.CASHFREE

    if not gateway_name:
        return JsonResponse(
            {'error': 'Missing signature header'},
            status=400,
        )

    # Verify the signature first (needs only the secret, so a deployment whose API credentials are
    # absent still answers a forged delivery with 400), then resolve the usable gateway for payouts
    gateway = get_payment_gateway_for_payouts(gateway_name=gateway_name)
    # Verify webhook signature
    if not get_webhook_verifier('payouts', gateway_name).verify_webhook_signature(
        body,
        signature,
        timestamp,
    ):
        logger.warning(
            f"Payout webhook signature verification failed "
            f"for {gateway_name}"
        )
        return JsonResponse(
            {'error': 'Invalid signature'},
            status=400,
        )

    if not gateway:
        return JsonResponse(
            {
                'error': (
                    f'Gateway {gateway_name} '
                    'not configured'
                )
            },
            status=503,
        )

    try:
        payload = json.loads(body)

        # ---------------------------------------------------------
        # IDEMPOTENCY / WEBHOOK DEDUPLICATION
        # ---------------------------------------------------------
        event_type = (
            payload.get('type')
            or payload.get('event')
            or ''
        )[:64]

        dedupe_key = signature[:512]

        try:
            with transaction.atomic():
                WebhookEvent.objects.create(
                    gateway=gateway_name,
                    dedupe_key=dedupe_key,
                    event_type=event_type,
                    raw_payload=payload,
                )
        except IntegrityError:
            logger.info(
                f"Payout webhook deduplicated "
                f"(gateway={gateway_name}, "
                f"sig={signature[:16]}...)"
            )
            return JsonResponse(
                {'status': 'already_processed'},
                status=200,
            )

        # ---------------------------------------------------------
        # PROCESS PAYOUT WEBHOOK
        # ---------------------------------------------------------
        response = _handle_cashfree_payout_webhook(
            payload,
            gateway,
        )

        # ---------------------------------------------------------
        # MARK WEBHOOK AS PROCESSED
        # ---------------------------------------------------------
        try:
            WebhookEvent.objects.filter(
                gateway=gateway_name,
                dedupe_key=dedupe_key,
            ).update(
                processed_at=timezone.now(),
                result=(
                    'ok'
                    if response.status_code == 200
                    else 'error'
                ),
            )
        except Exception:
            # Observability failure must not turn a processed
            # payout into a 500 response.
            pass

        return response

    except (json.JSONDecodeError, KeyError) as e:
        logger.error(
            f"Payout webhook: Invalid payload: {e}"
        )
        return JsonResponse(
            {'error': 'Invalid payload'},
            status=400,
        )

    except Exception as e:
        logger.error(
            f"Payout webhook: Error processing: {e}"
        )
        return JsonResponse(
            {'error': 'Internal error'},
            status=500,
        )

def _handle_cashfree_payout_webhook(payload, gateway):
    """Handle Cashfree payout webhook payload safely and idempotently."""

    event = payload.get("event", "")
    provider = gateway.get_name() if gateway else 'cashfree'
    is_cf = provider == 'cashfree'

    # Support Cashfree payload variations (Razorpay deliveries are normalised into this shape
    # by `razorpay_webhooks`: transfer_id = our reference, cf_transfer_id = the provider's id).
    payout_id = payload.get("transfer_id") or payload.get("payoutId")
    reference_id = payload.get("cf_transfer_id") or payload.get("referenceId")
    status = payload.get("status")
    failure_reason = payload.get("failureReason", "")

    logger.info(
        "Cashfree Payout Webhook: event=%s payout_id=%s status=%s",
        event,
        payout_id,
        status,
    )

    from servers.driver.models import WithdrawalRequest
    from servers.driver.models import Driver
    from servers.payments.models import (
        PaymentGateway,
        TransactionHistory,
    )
    from servers.rider.models import Wallet, WalletTransaction

    if not payout_id and not reference_id:
        logger.warning(
            "Cashfree Payout Webhook: No payout ID or reference ID in payload"
        )
        return JsonResponse(
            {
                "status": "skipped",
                "reason": "no payout_id_or_reference_id",
            },
            status=200,
        )

    # ---------------------------------------------------------
    # FIND WITHDRAWAL
    # ---------------------------------------------------------
    withdrawal = None

    if payout_id:
        withdrawal = (
            WithdrawalRequest.objects
            .select_related("driver", "driver__user_id")
            .filter(payout_reference_id=str(payout_id))
            .first()
        )

    # Fallback to our stable reference ID.
    if withdrawal is None and reference_id:
        withdrawal = (
            WithdrawalRequest.objects
            .select_related("driver", "driver__user_id")
            .filter(
                payout_reference_id=str(reference_id)
            )
            .first()
        )

    if withdrawal is None and reference_id:
        # Our application reference has the form:
        # withdrawal_<id>_driver_<driver_id>
        reference_text = str(reference_id)

        if reference_text.startswith("withdrawal_"):
            try:
                withdrawal_id = int(
                    reference_text.split("_")[1]
                )

                withdrawal = (
                    WithdrawalRequest.objects
                    .select_related("driver", "driver__user_id")
                    .filter(id=withdrawal_id)
                    .first()
                )
            except (IndexError, ValueError):
                withdrawal = None

    if not withdrawal:
        logger.warning(
            "Cashfree Payout Webhook: No withdrawal found "
            "for payout_id=%s reference_id=%s",
            payout_id,
            reference_id,
        )

        # Return 200 so Cashfree does not repeatedly retry a webhook
        # that cannot be matched to an application withdrawal.
        return JsonResponse(
            {
                "status": "skipped",
                "reason": "withdrawal not found",
            },
            status=200,
        )

    # ---------------------------------------------------------
    # HELPER: REFUND DRIVER WALLET EXACTLY ONCE
    # ---------------------------------------------------------
    def refund_failed_payout(withdrawal_obj):
        """
        Refund the wallet exactly once.

        The wallet was already debited when the withdrawal request
        was created.
        """
        # Attempt-aware (AUDIT 27.75): a payout Finance retried was debited again,
        # so its failure at the provider is refunded again under its own key.
        from servers.payments.payout_actions import failed_refund_reference

        refund_reference = failed_refund_reference(withdrawal_obj.id)
        refund_idempotency_key = refund_reference

        wallet = Wallet.objects.select_for_update().get(
            user_id=withdrawal_obj.driver.user_id,
            scope=Wallet.SCOPE_DRIVER,
        )

        existing_refund = WalletTransaction.objects.filter(
            reference_id=refund_reference,
            purpose="refund_failed_withdrawal",
            txn_type="credit",
            status="completed",
        ).exists()

        if existing_refund:
            logger.info(
                "Wallet refund already exists for withdrawal %s. "
                "Skipping duplicate webhook refund.",
                withdrawal_obj.id,
            )
            return False

        wallet.balance_minor += withdrawal_obj.amount_minor
        wallet.save(update_fields=["balance_minor"])

        WalletTransaction.objects.create(
            user_id=withdrawal_obj.driver.user_id,
            amount=withdrawal_obj.amount,
            txn_type="credit",
            status="completed",
            purpose="refund_failed_withdrawal",
            reference_id=refund_reference,
            idempotency_key=refund_idempotency_key,
        )

        logger.info(
            "Wallet refunded for failed/reversed withdrawal %s: amount=%s",
            withdrawal_obj.id,
            withdrawal_obj.amount,
        )

        return True

    # ---------------------------------------------------------
    # TRANSFER SUCCESS
    # ---------------------------------------------------------
    if event in ("TRANSFER_SUCCESS", "PAYOUT_SUCCESS"):

        with transaction.atomic():
            withdrawal = (
                WithdrawalRequest.objects
                .select_for_update()
                .select_related("driver", "driver__user_id")
                .get(pk=withdrawal.pk)
            )

            # Already completed: webhook is a duplicate. A payout reversed after it was
            # paid stays reversed: a late success must not mark it paid again. One already
            # in conflict is waiting for Finance.
            if withdrawal.status in ("completed", "reversed", "conflict"):
                logger.info(
                    "Cashfree Payout Webhook: Withdrawal %s "
                    "already completed.",
                    withdrawal.id,
                )
                return JsonResponse(
                    {"status": "already_processed"},
                    status=200,
                )

            # Failed (or rejected) and refunded, now reported paid (AUDIT 27.72): never mark it
            # paid and never credit again. Freeze it for Finance.
            from servers.payments.payout_conflict import REFUNDED_STATUSES, freeze

            if withdrawal.status in REFUNDED_STATUSES:
                freeze(withdrawal, provider_status=status, provider=provider,
                       payout_id=payout_id)
                return JsonResponse(
                    {"status": "conflict"},
                    status=200,
                )

            withdrawal.status = "completed"
            withdrawal.payout_status = (
                status or "success"
            )

            withdrawal.failure_reason = None

            withdrawal.save(
                update_fields=[
                    "status",
                    "payout_status",
                    "failure_reason",
                ]
            )

            # Only confirmed successful transfers update the
            # driver's withdrawal cooldown timestamp.
            driver = withdrawal.driver
            driver.last_withdrawal_at = timezone.now()
            driver.save(
                update_fields=["last_withdrawal_at"]
            )

            # Record successful payout.
            TransactionHistory.objects.get_or_create(
                withdrawal_request=withdrawal,
                gateway_transaction_id=(
                    str(reference_id)
                    if reference_id
                    else str(payout_id)
                ),
                defaults={
                    "user_id": withdrawal.driver.user_id,
                    "driver_id": withdrawal.driver,
                    "amount": withdrawal.amount,
                    "method": withdrawal.payout_method,
                    "payment_gateway": provider,
                    "gateway_payment_id": str(payout_id),
                    "cashfree_payment_id": str(payout_id) if is_cf else None,
                    "cashfree_transfer_id": str(payout_id) if is_cf else None,
                    "user_name": (
                        withdrawal.driver.user_id.full_name
                        or withdrawal.driver.user_id.phone_number
                    ),
                    "status": "completed",
                    "txn_type": "credit",
                },
            )

        logger.info(
            "Cashfree Payout Webhook: Withdrawal %s "
            "completed successfully.",
            withdrawal.id,
        )

        return JsonResponse(
            {"status": "ok"},
            status=200,
        )

    # ---------------------------------------------------------
    # TRANSFER FAILED
    # ---------------------------------------------------------
    if event in ("TRANSFER_FAILED", "PAYOUT_FAILED"):

        with transaction.atomic():
            withdrawal = (
                WithdrawalRequest.objects
                .select_for_update()
                .select_related("driver", "driver__user_id")
                .get(pk=withdrawal.pk)
            )

            if withdrawal.status in ("completed", "failed", "conflict", "reversed"):
                logger.info(
                    "Ignoring duplicate/late failed payout webhook "
                    "for withdrawal %s with status=%s.",
                    withdrawal.id,
                    withdrawal.status,
                )
                return JsonResponse(
                    {"status": "already_processed"},
                    status=200,
                )

            withdrawal.status = "failed"
            withdrawal.payout_status = (
                status or "failed"
            )
            withdrawal.failure_reason = (
                failure_reason[:255]
                if failure_reason
                else "Payout failed via Cashfree webhook"
            )
            withdrawal.failure_count = (
                withdrawal.failure_count or 0
            ) + 1

            withdrawal.save(
                update_fields=[
                    "status",
                    "payout_status",
                    "failure_reason",
                    "failure_count",
                ]
            )

            # CRITICAL:
            # Cashfree failed the transfer, so return the amount
            # to the driver's wallet exactly once.
            refund_failed_payout(withdrawal)

            TransactionHistory.objects.get_or_create(
                withdrawal_request=withdrawal,
                gateway_payment_id=str(payout_id),
                defaults={
                    "user_id": withdrawal.driver.user_id,
                    "driver_id": withdrawal.driver,
                    "amount": withdrawal.amount,
                    "method": withdrawal.payout_method,
                    "payment_gateway": provider,
                    "cashfree_payment_id": str(payout_id) if is_cf else None,
                    "cashfree_transfer_id": str(payout_id) if is_cf else None,
                    "user_name": (
                        withdrawal.driver.user_id.full_name
                        or withdrawal.driver.user_id.phone_number
                    ),
                    "status": "failed",
                    "txn_type": "credit",
                },
            )

        logger.warning(
            "Cashfree Payout Webhook: Withdrawal %s failed: %s",
            withdrawal.id,
            failure_reason,
        )

        return JsonResponse(
            {"status": "ok"},
            status=200,
        )

    # ---------------------------------------------------------
    # PAYOUT PENDING
    # ---------------------------------------------------------
    if event == "PAYOUT_PENDING":

        with transaction.atomic():
            withdrawal = (
                WithdrawalRequest.objects
                .select_for_update()
                .get(pk=withdrawal.pk)
            )

            # Don't move a completed/failed payout backwards.
            if withdrawal.status not in (
                "completed",
                "failed",
            ):
                withdrawal.payout_status = (
                    status or "pending"
                )
                withdrawal.save(
                    update_fields=["payout_status"]
                )

        logger.info(
            "Cashfree Payout Webhook: Withdrawal %s is pending.",
            withdrawal.id,
        )

        return JsonResponse(
            {"status": "ok"},
            status=200,
        )

    # ---------------------------------------------------------
    # TRANSFER REVERSED
    # ---------------------------------------------------------
    if event in (
        "TRANSFER_REVERSED",
        "PAYOUT_REVERSED",
    ):

        with transaction.atomic():
            withdrawal = (
                WithdrawalRequest.objects
                .select_for_update()
                .select_related("driver", "driver__user_id")
                .get(pk=withdrawal.pk)
            )

            # Paid, then reversed by the bank (AUDIT 27.71): mark it reversed, credit the
            # amount back as a new ledger line, alert Finance and tell the driver.
            if withdrawal.status == "completed":
                from servers.payments.payout_reversal import reverse_paid_payout

                reverse_paid_payout(withdrawal, provider_status=status)
                logger.warning(
                    "Payout Webhook: Withdrawal %s reversed after it was paid.",
                    withdrawal.id,
                )
                return JsonResponse(
                    {"status": "ok"},
                    status=200,
                )

            # Reported paid after the refund, now reversed: the money came back, so the
            # original refund stands (AUDIT 27.72).
            if withdrawal.status == "conflict":
                from servers.payments.payout_conflict import reverse_conflict

                reverse_conflict(withdrawal, provider_status=status)
                return JsonResponse(
                    {"status": "ok"},
                    status=200,
                )

            # Reversed before it was paid: a failed payout (below).
            if withdrawal.status in ("failed", "reversed"):
                logger.info(
                    "Ignoring duplicate/late reversed payout webhook "
                    "for withdrawal %s with status=%s.",
                    withdrawal.id,
                    withdrawal.status,
                )
                return JsonResponse(
                    {"status": "already_processed"},
                    status=200,
                )
            withdrawal.status = "failed"
            withdrawal.payout_status = (
                status or "reversed"
            )
            withdrawal.failure_reason = (
                "Cashfree payout was reversed"
            )
            withdrawal.failure_count = (
                withdrawal.failure_count or 0
            ) + 1

            withdrawal.save(
                update_fields=[
                    "status",
                    "payout_status",
                    "failure_reason",
                    "failure_count",
                ]
            )

            # A reversed payout means the transfer did not remain
            # with the driver. Refund the wallet exactly once.
            refund_failed_payout(withdrawal)

            TransactionHistory.objects.get_or_create(
                withdrawal_request=withdrawal,
                gateway_payment_id=str(payout_id),
                defaults={
                    "user_id": withdrawal.driver.user_id,
                    "driver_id": withdrawal.driver,
                    "amount": withdrawal.amount,
                    "method": withdrawal.payout_method,
                    "payment_gateway": provider,
                    "cashfree_payment_id": str(payout_id) if is_cf else None,
                    "cashfree_transfer_id": str(payout_id) if is_cf else None,
                    "user_name": (
                        withdrawal.driver.user_id.full_name
                        or withdrawal.driver.user_id.phone_number
                    ),
                    "status": "reversed",
                    "txn_type": "credit",
                },
            )

        logger.warning(
            "Cashfree Payout Webhook: Withdrawal %s reversed.",
            withdrawal.id,
        )

        return JsonResponse(
            {"status": "ok"},
            status=200,
        )

    # ---------------------------------------------------------
    # OTHER EVENTS
    # ---------------------------------------------------------
    logger.info(
        "Cashfree Payout Webhook: Received event %s, ignoring.",
        event,
    )

    return JsonResponse(
        {"status": "ok"},
        status=200,
    )

class PaymentPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 50


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def payment_history(request):
    """
    Get payment history for the authenticated user.
    
    Query params:
        ?page=1         - Page number
        ?page_size=10   - Items per page (max 50)
        ?status=completed - Filter by status (optional)
    """
    payments = Payment.objects.filter(
        user_id=request.user
    ).select_related('trip_id').order_by('-created_at')

    status_filter = request.query_params.get('status')
    if status_filter:
        payments = payments.filter(status=status_filter)

    paginator = PaymentPagination()
    page = paginator.paginate_queryset(payments, request)

    data = []
    for p in page:
        payment_data = {
            'id': p.id,
            'trip_id': p.trip_id_id,
            'amount': str(p.amount),
            'method': p.method,
            'status': p.status,
            'payment_gateway': p.payment_gateway,
            'gateway_order_id': p.gateway_order_id,
            'gateway_payment_id': p.gateway_payment_id,
            'created_at': p.created_at.isoformat(),
        }
        
        # Add Cashfree-specific fields
        if p.payment_gateway == PaymentGateway.CASHFREE:
            payment_data['cashfree_order_id'] = p.cashfree_order_id
            payment_data['cashfree_payment_id'] = p.cashfree_payment_id
            payment_data['cashfree_payment_session_id'] = p.cashfree_payment_session_id
        
        data.append(payment_data)

    return success_response(paginator.get_paginated_response(data).data, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def refund_payment(request):
    """
    Initiate refund for a cancelled trip.

    Expected: {
        "trip_id": int,
        "mode": "original" | "credit"   (optional, default "original")
    }

    mode="original" -- refund goes back to the card/UPI/bank that paid for
        the trip. Settles in 5-7 business days via the payment gateway.
    mode="credit"   -- amount is added instantly to the rider's wallet
        Credits (closed-loop wallet). Subject to the credit balance cap.
        The original payment is still marked refunded on our side so the
        driver wallet is reversed as usual; the rider keeps the value as
        spendable credit instead of waiting for a card refund.

    Only works if the trip is cancelled and payment was completed online.
    """
    from servers.rider.models import Notification

    trip_id = request.data.get('trip_id')
    refund_mode = (request.data.get('mode') or 'original').lower()
    if refund_mode not in ('original', 'credit'):
        return error_response(
            code='INVALID_MODE',
            message='mode must be one of: original, credit',
            field='mode',
            issue=f'Got mode={refund_mode!r}',
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not trip_id:
        return error_response(
            code='MISSING_FIELDS',
            message='trip_id is required',
            field='trip_id',
            issue='Provide the trip ID to refund',
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        trip = Trip.objects.select_related('status_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'Trip {trip_id} does not exist',
            status=status.HTTP_404_NOT_FOUND
        )

    # Only the rider can request a refund
    if trip.user_id_id != request.user.id:
        return error_response(
            code='FORBIDDEN',
            message='Only the rider can request a refund',
            field='trip_id',
            issue='Trip does not belong to this user',
            status=status.HTTP_403_FORBIDDEN
        )

    # Trip must be cancelled
    if not trip.status_id or trip.status_id.status_code != 'cancelled':
        return error_response(
            code='INVALID_STATE',
            message='Refund only available for cancelled trips',
            field='trip_id',
            issue=f'Trip status: {trip.status_id.status_code if trip.status_id else "unknown"}',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Find the completed online payment
    payment = Payment.objects.filter(
        trip_id=trip,
        method='online',
        status='completed',
    ).first()

    if not payment:
        return error_response(
            code='NO_PAYMENT',
            message='No completed online payment found for this trip',
            field='trip_id',
            issue='No refundable payment exists',
            status=status.HTTP_400_BAD_REQUEST
        )

    if payment.status == 'refunded':
        return error_response(
            code='ALREADY_REFUNDED',
            message='Payment has already been refunded',
            field='trip_id',
            issue='Duplicate refund not allowed',
            status=status.HTTP_409_CONFLICT
        )

    # Determine gateway and resolve the order id. Cashfree's refund API is
    # keyed on order_id, NOT the cf_payment_id. The earlier code passed
    # cf_payment_id and the refund would 404 at the gateway.
    gateway_name = payment.payment_gateway or PaymentGateway.CASHFREE
    refund_order_id = None
    if gateway_name == PaymentGateway.CASHFREE:
        refund_order_id = payment.cashfree_order_id or payment.gateway_order_id
    elif gateway_name == PaymentGateway.RAZORPAY:
        # Razorpay refunds a PAYMENT (pay_...); an order id is resolved to its captured payment.
        refund_order_id = payment.gateway_payment_id or payment.gateway_order_id

    if not refund_order_id:
        return error_response(
            code='NO_PAYMENT_ID',
            message=f'No {gateway_name} order ID found',
            field='gateway_order_id',
            issue=f'Cannot process refund without {gateway_name} order ID',
            status=status.HTTP_400_BAD_REQUEST
        )

    # Get payment gateway
    gateway = get_payment_gateway(gateway_name)
    if not gateway:
        return error_response(
            code='GATEWAY_UNAVAILABLE',
            message=f'Payment gateway {gateway_name} not available',
            field='payment_gateway',
            issue='Payment gateway not configured',
            status=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    from servers.rider.models import Wallet

    # The whole refund flow runs inside one atomic block so the gateway call,
    # the payment status flip, the driver wallet reversal, and the ledger row
    # all commit together. select_for_update on the Payment row prevents two
    # concurrent refund requests from both reaching the gateway.
    with transaction.atomic():
        try:
            locked_payment = Payment.objects.select_for_update(of=('self',)).select_related(
                'trip_id', 'trip_id__driver_id', 'trip_id__driver_id__user_id'
            ).get(pk=payment.pk)
        except Payment.DoesNotExist:
            return error_response(
                code='NOT_FOUND',
                message='Payment not found',
                field='payment_id',
                issue='Payment row vanished between read and lock',
                status=status.HTTP_404_NOT_FOUND
            )

        if locked_payment.status == 'refunded':
            return error_response(
                code='ALREADY_REFUNDED',
                message='Payment has already been refunded',
                field='trip_id',
                issue='Duplicate refund not allowed',
                status=status.HTTP_409_CONFLICT
            )

        # Never more than was paid less every refund already issued (AUDIT 27.76): Support or
        # Finance may have refunded part of it, or an operator end may have returned the excess.
        from servers.ride.admin_trips import refundable_minor
        from servers.ride.models import TripMoneyAction

        refund_minor = min(locked_payment.amount_minor, refundable_minor(trip))
        if refund_minor <= 0:
            return error_response(
                code='ALREADY_REFUNDED',
                message='This trip has already been refunded',
                field='trip_id',
                issue='Nothing is left to refund',
                status=status.HTTP_409_CONFLICT
            )
        refund_amount = from_minor(refund_minor, locked_payment.currency)

        credit_result = None
        refund = None
        if refund_mode == 'credit':
            # Instant credit path -- closed-loop wallet, no gateway call.
            # The idempotency key is derived from (payment.pk, 'refund-credit')
            # so a retried refund request never double-credits.
            from servers.rider.credits import issue_refund_credit
            credit_result = issue_refund_credit(
                user=request.user,
                amount=refund_amount,
                trip_id=trip.id,
                idempotency_key=f'refund-credit:payment={locked_payment.pk}',
            )
            if not credit_result.ok:
                # Common reason: cap_exceeded. Fall back to original-method
                # refund so the rider is never left without recourse.
                logger.info(
                    'refund-to-credit failed (reason=%s) for trip=%s; '
                    'falling back to original-method refund',
                    credit_result.reason, trip.id,
                )
                refund_mode = 'original'
        if refund_mode == 'original':
            refund = gateway.create_refund(
                refund_order_id, amount_minor=refund_minor,
                currency=locked_payment.currency)
            if not refund:
                return error_response(
                    code='REFUND_FAILED',
                    message='Failed to process refund. Please try again.',
                    field='payment_gateway',
                    issue=f'{gateway.get_name()} refund creation failed',
                    status=status.HTTP_502_BAD_GATEWAY
                )

        # The refund is a money action on the trip like every other, so the next refund (from
        # here, Support or Finance) sees it.
        TripMoneyAction.objects.create(
            trip=trip, kind=TripMoneyAction.REFUND, amount_minor=refund_minor,
            currency=locked_payment.currency,
            method=(TripMoneyAction.WALLET_CREDIT if refund_mode == 'credit'
                    else TripMoneyAction.GATEWAY),
            status=(TripMoneyAction.COMPLETED if refund_mode == 'credit'
                    else TripMoneyAction.PENDING_GATEWAY),
            wallet_transaction_id=credit_result.transaction_id if refund_mode == 'credit' else None,
            reason='Rider refund on a cancelled trip', created_by=request.user)

        # Refunded in full only when nothing is left to refund.
        fully_refunded = refundable_minor(trip) == 0
        if fully_refunded:
            locked_payment.status = 'refunded'
            locked_payment.save(update_fields=['status', 'updated_at'])

            trip.payment_status = 'refunded'
            trip.save(update_fields=['payment_status'])

        # The whole trip went back to the rider: take back what it added to the driver's
        # balance, as one append-only ledger line (never a bare balance edit), once.
        driver = locked_payment.trip_id.driver_id
        reversal = None
        if driver and fully_refunded:
            from servers.driver.utils import reverse_trip_earnings

            reversal = reverse_trip_earnings(trip)

        if reversal is not None:
            TransactionHistory.objects.create(
                trip_id=trip,
                user_id=request.user,
                driver_id=driver,
                amount=reversal.amount,
                method='online',
                payment_gateway=gateway_name,
                gateway_payment_id=locked_payment.cashfree_payment_id or locked_payment.gateway_payment_id,
                cashfree_payment_id=locked_payment.cashfree_payment_id,
                user_name=request.user.full_name or request.user.phone_number,
                status='completed',
                txn_type='debit',
            )

        # Rider-side refund ledger row. Driver FK is required on the model;
        # populate with the trip's driver if any, else only write the row
        # when we have a driver (which is the typical refundable case).
        if driver:
            if refund_mode == 'credit':
                ledger_meta = {
                    'mode': 'credit',
                    'credit_txn_id': credit_result.transaction_id if credit_result else None,
                }
            else:
                ledger_meta = {
                    'mode': 'original',
                    'refund_id': (refund or {}).get('refund_id') or (refund or {}).get('id'),
                }
            TransactionHistory.objects.create(
                trip_id=trip,
                user_id=request.user,
                driver_id=driver,
                amount=refund_amount,
                method='online',
                payment_gateway=gateway_name,
                gateway_payment_id=locked_payment.cashfree_payment_id or locked_payment.gateway_payment_id,
                cashfree_payment_id=locked_payment.cashfree_payment_id,
                user_name=request.user.full_name or request.user.phone_number,
                status='completed',
                txn_type='refund',
                gateway_metadata=ledger_meta,
            )

        if refund_mode == 'credit':
            # issue_refund_credit already created its own notification with
            # the credit-specific copy; nothing extra to send here.
            pass
        else:
            Notification.objects.create(
                user_id=request.user,
                title='Refund Processed',
                message=(
                    # Formatted in the payment's own currency; this was a
                    # literal "Rs." on every refund notice.
                    f"Your refund of "
                    f"{format_money(refund_amount, locked_payment.currency)} "
                    f"for {refs.trip_ref(trip)} has been initiated. It may take 5-7 "
                    f"business days to reflect in your account."
                ),
            )

    if refund_mode == 'credit':
        return success_response({
            'message': f'Refund credited as {settings.PLATFORM_BRAND_NAME} Credits',
            'mode': 'credit',
            'amount': str(refund_amount),
            'trip_id': trip.id,
            'credit_transaction_id': credit_result.transaction_id if credit_result else None,
            'new_credit_balance': str(credit_result.new_balance) if credit_result else None,
        }, status.HTTP_200_OK)
    return success_response({
        'message': 'Refund initiated successfully',
        'mode': 'original',
        'refund_id': (refund or {}).get('refund_id') or (refund or {}).get('id'),
        'amount': str(refund_amount),
        'trip_id': trip.id,
        'gateway': gateway.get_name(),
    }, status.HTTP_200_OK)


def _settle_payment_if_paid_at_gateway(trip_id_value, gateway):
    """Reconcile this trip's latest non-refunded payment with the gateway.

    If the gateway reports the order as PAID, finalize the local Payment,
    mark the Trip paid, write the rider-side TransactionHistory, and credit
    the driver — all inside one atomic block keyed on Payment.status under
    select_for_update. Idempotent against concurrent webhook delivery: the
    lock + status check is the only gate that lets credit_driver_wallet run.

    Returns True if local state ends up 'completed' (either because we just
    made it so, or because another path beat us to it).
    """
    if not gateway:
        return False

    payment = (
        Payment.objects.filter(trip_id=trip_id_value)
        .exclude(status='refunded')
        .order_by('-created_at')
        .first()
    )
    if not payment:
        return False
    if payment.status == 'completed':
        return True

    # Every order the payment was issued (AUDIT 27.76), newest first: the first PAID one settles.
    from servers.payments.orders import order_ids, settled_by

    order_id, info = None, None
    for candidate in order_ids(payment):
        try:
            seen = gateway.get_order_status(candidate)
        except Exception as e:
            logger.warning(f"Gateway status check failed for order {candidate}: {e}")
            continue
        if seen and seen.get('order_status') == 'PAID':
            order_id, info = candidate, seen
            break
    if order_id is None:
        return False

    with transaction.atomic():
        p = Payment.objects.select_for_update(of=('self',)).select_related(
            'trip_id', 'trip_id__driver_id', 'user_id'
        ).get(pk=payment.pk)
        if p.status == 'completed':
            return True
        from servers.payments.late_paid import record as record_late_paid, superseded

        if superseded(p):
            record_late_paid(p, gateway_name=gateway.get_name(),
                             gateway_payment_id=info.get('cf_payment_id') or info.get('payment_id'),
                             source='poll', order_id=order_id)
            return False

        settled_by(p, order_id)
        p.status = 'completed'
        p.save(update_fields=['status', 'updated_at', 'gateway_order_id', 'cashfree_order_id'])

        trip = p.trip_id
        trip.payment_status = 'completed'
        trip.payment_method = 'online'
        trip.save(update_fields=['payment_status', 'payment_method'])

        if trip.driver_id:
            TransactionHistory.objects.get_or_create(
                trip_id=trip,
                gateway_payment_id=(
                    p.cashfree_payment_id or p.gateway_payment_id or order_id
                ),
                defaults={
                    'user_id': p.user_id,
                    'driver_id': trip.driver_id,
                    'amount': p.amount,
                    'method': 'online',
                    'payment_gateway': p.payment_gateway,
                    'cashfree_payment_id': p.cashfree_payment_id,
                    'user_name': p.user_id.full_name or p.user_id.phone_number,
                    'status': 'completed',
                    'txn_type': 'payment',
                },
            )
            # Exactly once, also after a cash settlement (AUDIT 27.72).
            from servers.driver.utils import settle_paid_by_platform
            settle_paid_by_platform(trip, p.amount_minor)

    logger.info(
        f"Settled payment {payment.pk} for trip {trip_id_value} via gateway poll "
        f"(order {order_id})"
    )
    return True


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def switch_payment_method(request):
    """
    Switch payment method at trip completion.
    
    Expected: { "trip_id": int, "new_method": "cash" | "upi" | "wallet" | "online" }
    Returns: { "payment_id": int, "status": "pending", "gateway_order_id": str (if online/wallet) }
    
    Per D-01: Only allowed when trip is completed
    Per D-02: Replaces original payment (marks as failed), creates new payment
    Per D-07: Manual retry only - no auto-retry on failure
    """
    trip_id = request.data.get('trip_id')
    new_method = request.data.get('new_method')
    
    if not trip_id or not new_method:
        return error_response(
            code='MISSING_FIELDS',
            message='trip_id and new_method are required',
            field='new_method',
            issue='Provide both trip_id and new_method (cash, upi, wallet, or online)',
            status=status.HTTP_400_BAD_REQUEST
        )
    
    if new_method not in ('cash', 'upi', 'wallet', 'online'):
        return error_response(
            code='INVALID_METHOD',
            message='Invalid payment method',
            field='new_method',
            issue='new_method must be cash, upi, wallet, or online',
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Online payment only (a rider restricted after a payment-abuse review).
    if new_method == 'cash':
        from servers.rider.models import (
            CASH_NOT_AVAILABLE, CASH_NOT_AVAILABLE_MESSAGE, cash_disabled_for,
        )

        if cash_disabled_for(request.user):
            return error_response(
                code=CASH_NOT_AVAILABLE, message=CASH_NOT_AVAILABLE_MESSAGE,
                field='new_method', issue='Cash is not available for this account',
                status=status.HTTP_400_BAD_REQUEST)

    # Map UPI/wallet to online for backend
    if new_method in ('upi', 'wallet', 'online'):
        actual_method = 'online'
    elif new_method == 'cash':
        actual_method = 'cash'
    else:
        actual_method = new_method
    
    try:
        trip = Trip.objects.select_related('status_id').get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'No trip with id {trip_id}',
            status=status.HTTP_404_NOT_FOUND
        )
    
    # D-01: Verify trip is completed
    if not trip.status_id or trip.status_id.status_code != 'completed':
        return error_response(
            code='INVALID_STATE',
            message='Payment method can only be switched at trip completion',
            field='trip_status',
            issue='Trip must be completed to switch payment method',
            status=status.HTTP_400_BAD_REQUEST
        )
    
    # Verify ownership
    if trip.user_id_id != request.user.id:
        return error_response(
            code='FORBIDDEN',
            message='You can only modify payment for your own trips',
            field='trip_id',
            issue='Trip does not belong to this user',
            status=status.HTTP_403_FORBIDDEN
        )
    
    # Find existing payment
    existing = Payment.objects.filter(trip_id=trip).order_by('-created_at').first()
    if not existing:
        return error_response(
            code='NO_PAYMENT',
            message='No payment found for this trip',
            field='payment',
            issue='Cannot switch payment method without existing payment',
            status=status.HTTP_404_NOT_FOUND
        )

    # Before we mark the existing payment failed and create a new order,
    # check with the gateway whether the existing order has actually been
    # paid. If the rider completed the original checkout right before
    # tapping "switch", the late webhook would otherwise land on a now-
    # deactivated payment row, leaving the trip paid AND a fresh order
    # outstanding (and the driver potentially double-credited).
    poll_gateway = get_payment_gateway_for_payments(country_for_trip(trip))
    if _settle_payment_if_paid_at_gateway(trip.id, poll_gateway):
        return error_response(
            code='ALREADY_PAID',
            message='Your previous payment has already succeeded at the gateway',
            field='trip_id',
            issue='Existing order was reported PAID by the gateway',
            status=status.HTTP_409_CONFLICT
        )

    # D-02: Replace original payment
    with transaction.atomic():
        # Re-fetch with a row lock so two concurrent switch requests can't
        # both deactivate the same payment row.
        existing = Payment.objects.select_for_update().get(pk=existing.pk)
        if existing.status == 'completed':
            return error_response(
                code='ALREADY_PAID',
                message='Payment has already been completed',
                field='trip_id',
                issue='Cannot switch a completed payment',
                status=status.HTTP_409_CONFLICT
            )

        existing.status = 'failed'
        existing.switch_reason = 'user_requested'
        existing.save()
        
        # Create new payment
        from servers.promotions.rider_promos import payable, payable_minor
        amount = payable(trip)
        from servers.promotions.rider_promos import is_fully_covered, not_charged
        if trip.end_rule == 'platform_funded' or (
                actual_method == 'online' and is_fully_covered(trip)):
            return error_response(
                code='NOT_CHARGED',
                message=not_charged(trip),
                field='trip_id', issue='The rider owes nothing for this trip',
                status=status.HTTP_409_CONFLICT)
        
        if actual_method == 'online':
            # Use payment gateway abstraction
            gateway = get_payment_gateway_for_payments(country_for_trip(trip))
            pay_currency, currency_error = _online_payment_currency(gateway, trip)
            if currency_error is not None:
                return currency_error
            order = gateway.create_order(
                amount_minor=payable_minor(trip),
                trip_id=trip.id,
                currency=pay_currency,
                customer_id=str(request.user.id),
                customer_phone=request.user.phone_number,
                customer_email=request.user.email,
            )
            new_payment = Payment.objects.create(
                trip_id=trip,
                user_id=request.user,
                amount=amount,
                method='online',
                status='pending',
                payment_gateway=gateway.get_name(),
                gateway_order_id=order.get('order_id') if order else None,
                cashfree_order_id=order.get('order_id') if order else None,
            )
        else:
            # Cash. Selecting it is NOT settlement: the money has not
            # moved, and the row has to stay findable by whoever settles
            # it later.
            #
            # This branch used to write method='wallet', status='processing'
            # -- wrong on both counts. The driver confirms collection over
            # the trip WebSocket, and that handler finds the row with
            # `trip.payments.filter(method='cash')`. Labelled 'wallet', the
            # row was invisible to it: the driver got 'No cash payment found
            # for this trip' and the trip could never settle. It also
            # reported a cash fare as a wallet payment in every report that
            # groups by method.
            #
            # 'cash'/'pending' is exactly what _create_payment_on_complete
            # writes for a trip booked as cash, so a switched trip and a
            # natively-cash trip are now the same shape downstream.
            #
            # No credit_driver_wallet() here on purpose: the driver is
            # credited when collection is confirmed, not when the rider
            # says they intend to pay cash.
            new_payment = Payment.objects.create(
                trip_id=trip,
                user_id=request.user,
                amount=amount,
                method='cash',
                status='pending',
            )
        
        # Link payments
        existing.replaced_by = new_payment
        existing.save()
        
        # Update trip
        trip.payment_method = actual_method
        trip.payment_status = 'pending'
        trip.save(update_fields=['payment_method', 'payment_status'])
    
    response_data = {'payment_id': new_payment.id, 'status': new_payment.status}
    if actual_method == 'online' and new_payment.gateway_order_id:
        response_data['gateway_order_id'] = new_payment.gateway_order_id
        response_data['payment_gateway'] = new_payment.payment_gateway
    
    return success_response(response_data, status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def retry_payment(request):
    """
    Manually retry a failed payment.
    
    Expected: { "trip_id": int }
    Per D-07: Manual retry only - no auto-retry
    
    Returns: { "payment_id": int, "gateway_order_id": str, ... }
    """
    trip_id = request.data.get('trip_id')
    
    if not trip_id:
        return error_response(
            code='MISSING_FIELDS',
            message='trip_id is required',
            field='trip_id',
            issue='Provide the trip ID to retry payment',
            status=status.HTTP_400_BAD_REQUEST
        )
    
    try:
        trip = Trip.objects.get(id=trip_id)
    except Trip.DoesNotExist:
        return error_response(
            code='NOT_FOUND',
            message='Trip not found',
            field='trip_id',
            issue=f'No trip with id {trip_id}',
            status=status.HTTP_404_NOT_FOUND
        )
    
    if trip.user_id_id != request.user.id:
        return error_response(
            code='FORBIDDEN',
            message='You can only retry payment for your own trips',
            field='trip_id',
            issue='Trip does not belong to this user',
            status=status.HTTP_403_FORBIDDEN
        )
    
    # Get the latest failed payment
    payment = Payment.objects.filter(
        trip_id=trip,
        status='failed'
    ).order_by('-created_at').first()

    if not payment:
        return error_response(
            code='NO_FAILED_PAYMENT',
            message='No failed payment found for this trip',
            field='payment',
            issue='Cannot retry - no failed payment exists',
            status=status.HTTP_404_NOT_FOUND
        )

    # Use payment gateway abstraction
    gateway = get_payment_gateway_for_payments(country_for_trip(trip))

    # Before re-issuing an order, ask the gateway whether the failed payment
    # was actually paid. Cashfree may report PAID even when our local row is
    # 'failed' (e.g. the rider closed the app before the verify call). A
    # blind retry would create a second order, the late webhook on the old
    # order would credit the trip via the old row, and a second payment
    # would still be outstanding.
    if _settle_payment_if_paid_at_gateway(trip.id, gateway):
        payment.refresh_from_db()
        return success_response({
            'message': 'Payment already completed at gateway',
            'payment_id': payment.id,
            'status': payment.status,
        }, status.HTTP_200_OK)

    # D-07: Manual retry - create new payment order
    from servers.promotions.rider_promos import not_charged
    reason = not_charged(trip)
    if reason:
        return error_response(
            code='NOT_CHARGED',
            message=reason,
            field='trip_id', issue='The rider owes nothing for this trip',
            status=status.HTTP_409_CONFLICT
        )

    from servers.promotions.rider_promos import payable, payable_minor
    amount = payable(trip)

    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment.pk)
        if payment.status == 'completed':
            return success_response({
                'message': 'Payment already completed',
                'payment_id': payment.id,
                'status': 'completed',
            }, status.HTTP_200_OK)

        pay_currency, currency_error = _online_payment_currency(gateway, trip)
        if currency_error is not None:
            return currency_error
        order = gateway.create_order(
            amount_minor=payable_minor(trip),
            trip_id=trip.id,
            currency=pay_currency,
            customer_id=str(request.user.id),
            customer_phone=request.user.phone_number,
            customer_email=request.user.email,
        )

        payment.gateway_order_id = order.get('order_id') if order else None
        payment.cashfree_order_id = order.get('order_id') if order else None
        payment.payment_gateway = gateway.get_name()
        payment.status = 'processing'
        payment.save()

        trip.payment_status = 'processing'
        trip.save(update_fields=['payment_status'])

    return success_response({
        'payment_id': payment.id,
        'gateway_order_id': order.get('order_id') if order else None,
        'payment_gateway': gateway.get_name(),
        'amount': str(amount),
    }, status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def pending_payments(request):
    """
    Get pending payments (deferred payments that need method selection).
    
    Returns: List of pending payments with trip details for state recovery.
    
    Used by Flutter app to recover state after app restart when user
    hasn't selected payment method for completed trips.
    """
    # Get pending payments for the current user with method 'deferred' and status 'pending'
    pending = Payment.objects.filter(
        user_id=request.user,
        method='deferred',
        status='pending'
    ).select_related('trip_id', 'trip_id__status_id').order_by('-created_at')
    
    if not pending.exists():
        return success_response({
            'pending_payments': [],
            'message': 'No pending payments requiring method selection'
        }, status.HTTP_200_OK)
    
    payments_data = []
    for payment in pending:
        trip = payment.trip_id
        # Only include completed trips (trips that have been completed but payment not selected)
        if trip.status_id and trip.status_id.status_code == 'completed':
            payments_data.append({
                'payment_id': payment.id,
                'trip_id': trip.id,
                'amount': str(payment.amount),
                'created_at': payment.created_at.isoformat() if payment.created_at else None,
                'trip_details': {
                    'pickup_address': trip.pickup_address,
                    'destination_address': trip.destination_address,
                    'completed_at': trip.completed_at.isoformat() if trip.completed_at else None,
                    'driver_name': trip.driver_id.full_name if trip.driver_id else None,
                },
                'payment_options': ['cash', 'wallet', 'online']
            })
    
    return success_response({
        'pending_payments': payments_data,
        'count': len(payments_data),
        'message': f'Found {len(payments_data)} pending payment(s) requiring method selection'
    }, status.HTTP_200_OK)

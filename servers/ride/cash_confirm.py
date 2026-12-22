"""Confirm that the driver collected a cash fare (22 Dec, moved out of TripStatusConsumer).

One rule for both ways in: the trip socket's `{"action": "confirm_cash"}` and the REST fallback
`POST /api/v1/ride/trip/<id>/confirm-cash/`, used when the socket is closed after completion
(device feedback 21 Dec: "Cash collected" did nothing). The caller checks that the user is the
trip's assigned driver; this function owns every money rule. The body is unchanged from the consumer.
"""
import logging

logger = logging.getLogger(__name__)


def confirm_cash_payment(trip_id):
    from servers.ride.models import Trip
    from django.db import transaction

    try:
        with transaction.atomic():
            trip = (
                Trip.objects.select_for_update(of=('self',))
                .select_related('status_id')
                .get(id=trip_id)
            )

            # Cash can only be collected on a finished trip. Without this
            # gate the assigned driver could mark the fare collected while
            # the rider was still in the car (or before pickup).
            current = trip.status_id.status_code if trip.status_id else None
            if current != 'completed':
                return {
                    'success': False,
                    'error': f'Cash can only be confirmed on a completed trip (currently {current}).',
                }
            # 14 Nov: never where the market forbids cash (Idaho 49-3712).
            from servers.ride.rider_booking import cash_allowed_in
            if not cash_allowed_in(getattr(trip, 'zone', None)):
                return {'success': False, 'error': 'Cash is not accepted in this market.'}

            # Paid another way (the rider paid from the wallet, AUDIT 27.71): there is no cash
            # to collect, and confirming would charge the rider twice.
            if trip.payment_method != 'cash' and trip.payment_status == 'completed':
                return {'success': False, 'error': 'This trip has already been paid'}

            payment = trip.payments.filter(method='cash').order_by('-created_at', '-id').first()
            if not payment:
                return {'success': False, 'error': 'No cash payment found for this trip'}
            if payment.status == 'failed':
                return {'success': False, 'error': 'This trip is no longer a cash trip'}

            # Idempotent: a retried WS frame (or a REST retry after the socket landed) must not
            # double-count GMV.
            if payment.status == 'completed':
                return {
                    'success': True,
                    'message': 'Cash payment already confirmed',
                    'rider_id': trip.user_id_id,
                    'already': True,
                }

            payment.status = 'completed'
            payment.save(update_fields=['status'])

            trip.payment_status = 'completed'
            trip.save(update_fields=['payment_status'])

            # NOTE: no TransactionHistory row is written here. The cash
            # branch of _create_payment_on_complete already wrote one at
            # completion time; writing a second one here double-counted
            # every cash trip in GMV and commission reporting.
            #
            # credit_driver_wallet is idempotent on
            # WalletTransaction.idempotency_key, so calling it again is a
            # no-op if the trip was already settled.
            from servers.driver.utils import settle_or_defer
            settle_or_defer(trip)

        return {'success': True, 'message': 'Cash payment confirmed', 'rider_id': trip.user_id_id}
    except Trip.DoesNotExist:
        return {'success': False, 'error': 'Trip not found'}
    except Exception as e:
        logger.error(f"Error confirming cash payment: {str(e)}", exc_info=True)
        # Never the exception text: it reaches the driver's screen.
        return {'success': False, 'error': 'Could not confirm the cash right now. Try again.', 'retryable': True}

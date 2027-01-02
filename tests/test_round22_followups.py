"""Round 22 follow-ups from the phones: receipt labels in the rider's language, the invoice kind code, the US payout
line without UPI, and doors / registration expiry kept when a vehicle is added."""
from servers.notifications.i18n_copy import localize
from servers.ride.invoice_lines import in_language


def _invoice():
    return {'title': 'Receipt', 'market': 'US', 'tax_shown': False,
            'lines': [{'code': 'fare', 'label': 'Fare', 'amount': '18.40'},
                      {'code': 'waiting', 'label': 'Waiting (4 min after 2 min free)', 'amount': '1.60'}],
            'extras': [{'code': 'per_trip_fee', 'label': 'Booking fee', 'amount': '2.00'},
                       {'code': 'trip_extra', 'label': 'Airport fee (BOI)', 'amount': '3.00'},
                       {'code': 'cancellation_fee', 'label': 'Cancellation fee (trip 1590)', 'amount': '4.75'}],
            'charges': [{'label': 'Charged at trip end', 'amount': '18.40'},
                        {'label': 'Second charge: cancellation fee', 'amount': '4.75'}]}


def test_a_spanish_rider_reads_the_receipt_labels_in_spanish_and_the_amounts_are_untouched():
    out = in_language(_invoice(), 'es')
    assert out['title'] == 'Recibo'
    assert [x['label'] for x in out['lines']] == ['Tarifa', 'Espera (4 min después de 2 min gratis)']
    assert [x['label'] for x in out['extras']] == ['Tarifa de reserva', 'Tarifa de aeropuerto (BOI)', 'Cargo por cancelación (viaje 1590)']
    assert [x['label'] for x in out['charges']] == ['Cobrado al final del viaje', 'Segundo cargo: cargo por cancelación']
    assert [x['amount'] for x in out['lines'] + out['extras']] == ['18.40', '1.60', '2.00', '3.00', '4.75']
    assert [x['code'] for x in out['extras']] == ['per_trip_fee', 'trip_extra', 'cancellation_fee']


def test_english_is_untouched_and_unknown_words_stay():
    assert in_language(_invoice(), 'en') == _invoice()
    assert localize('Some console charge', 'hi') == 'Some console charge'


def test_the_us_payout_line_never_mentions_upi():
    from servers.driver.payout_setup import _line
    assert 'UPI' not in _line('add', None, None, 'US')
    assert 'UPI' in _line('add', None, None, 'IN')
    assert localize(_line('add', None, None, 'US'), 'es') == 'Añade una cuenta bancaria para cobrar.'


def test_doors_and_registration_expiry_are_accepted_at_creation():
    from servers.driver.serializers import VehicleCreateSerializer
    fields = VehicleCreateSerializer().fields
    assert 'doors' in fields and 'registration_expiry' in fields

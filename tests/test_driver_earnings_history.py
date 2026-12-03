"""Earnings history (10 Nov v2): any period, every month since joining, statements.

The numbers on screen equal the ledger for day, week, month, year, the Indian tax year and a
custom range; the statement CSV and PDF carry the same totals.
"""
import csv
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from base.market_time import driver_timezone
from servers.driver import earnings_history as eh
from servers.rider.models import Wallet, WalletTransaction
from test_driver_earnings_period import _api, _settle, driver  # noqa: F401

pytestmark = pytest.mark.django_db


def _get(client, path):
    r = client.get('/api/v1/driver/earnings/' + path)
    assert r.status_code == 200, r.content[:300]
    body = r.json()
    return body.get('data', body)


def _fee(driver, minor):
    WalletTransaction.objects.create(user_id=driver.user_id, amount_minor=minor, currency='INR', txn_type='debit',
                                     status='completed', purpose='platform_fee', reference_id='DAY_20261110')


def test_period_bounds():
    d = date(2026, 11, 10)
    assert eh.bounds('week', d) == (date(2026, 11, 9), date(2026, 11, 15))
    assert eh.bounds('month', d) == (date(2026, 11, 1), date(2026, 11, 30))
    assert eh.bounds('taxyear', d) == (date(2026, 4, 1), date(2027, 3, 31))
    assert eh.bounds('taxyear', date(2026, 2, 1)) == (date(2025, 4, 1), date(2026, 3, 31))
    assert eh.shift('month', date(2026, 11, 1), date(2026, 11, 30), -1) == date(2026, 10, 1)
    with pytest.raises(eh.BadPeriod):
        eh.bounds('custom', d, date(2026, 11, 5), date(2026, 11, 1))


def test_screen_equals_ledger_for_every_period(driver):  # noqa: F811
    Wallet.objects.get_or_create(user_id=driver.user_id, scope=Wallet.SCOPE_DRIVER, defaults={'currency': 'INR'})
    _settle(driver, '200', 'online')
    _settle(driver, '185', 'cash')
    _fee(driver, 3000)
    client = _api(driver)
    today = timezone.localdate()
    queries = ['day', 'week', 'month', 'year', 'taxyear',
               f'custom&start={(today - timedelta(days=3)).isoformat()}&end={today.isoformat()}']
    for q in queries:
        h = _get(client, f'history/?period={q}')
        s = h['summary']
        assert s['trips'] == 2, q
        # 2 Dec review: "You earned" is before the daily fees; "after_fees" takes them off.
        assert Decimal(s['fares']) - Decimal(s['platform_fee']) + Decimal(s['tips']) == Decimal(s['after_fees']), q
        assert Decimal(s['earned']) - Decimal(s['daily_fee']) == Decimal(s['after_fees']), q
        tz = driver_timezone(driver)
        since = eh._start(tz, date.fromisoformat(h['start']))
        until = eh._start(tz, date.fromisoformat(h['end']) + timedelta(days=1))
        moved = Decimal(eh.ledger_movement(driver, since, until)) / 100
        assert Decimal(s['after_fees']) - Decimal(s['cash_collected']) == moved, q
        assert sum(Decimal(b['earned']) for b in h['chart']['bars']) == Decimal(s['earned']), q
        assert sum(Decimal(b['after_fees']) for b in h['chart']['bars']) == Decimal(s['after_fees']), q
        assert h['has_next'] is False
    assert _get(client, 'history/?period=day')['chart']['unit'] == 'hour'
    assert _get(client, 'history/?period=year')['chart']['unit'] == 'month'
    assert client.get('/api/v1/driver/earnings/history/?period=fortnight').status_code == 400


def test_months_and_statements_match_the_screen(driver):  # noqa: F811
    Wallet.objects.get_or_create(user_id=driver.user_id, scope=Wallet.SCOPE_DRIVER, defaults={'currency': 'INR'})
    _settle(driver, '240', 'online')
    _fee(driver, 1000)
    client = _api(driver)
    months = _get(client, 'months/')['months']
    assert months[0]['so_far'] is True and months[0]['trips'] == 1
    key = months[0]['month']
    screen = _get(client, f'history/?period=month&date={key}-01')['summary']
    assert months[0]['earned'] == screen['earned']

    st = _get(client, f'statement/?month={key}')
    assert st['summary']['earned'] == screen['earned'] and len(st['trips']) == 1

    r = client.get(f'/api/v1/driver/earnings/statement/?month={key}&as=csv')
    assert r['Content-Type'].startswith('text/csv')
    rows = {}
    for row in csv.reader(io.StringIO(r.content.decode("utf-8-sig"))):
        if row:
            rows.setdefault(row[0], row[1:])   # the sum's line, before the after-fee lines
    # 2 Dec review: the statement's summary is the earnings card's sum, in whole rupees.
    from servers.driver.earnings_history import money_text
    assert rows['You earned'][0] == money_text(st['sum']['earned'], 'INR', sign=True)
    assert rows['Closing balance'][0] == money_text(st['sum']['balance_now'], 'INR')

    pdf = client.get(f'/api/v1/driver/earnings/statement/?month={key}&as=pdf')
    assert pdf['Content-Type'] == 'application/pdf' and pdf.content[:4] == b'%PDF'
    assert client.get('/api/v1/driver/earnings/statement/?month=2026-13').status_code == 400


def test_the_trips_of_one_day(driver):  # noqa: F811
    _settle(driver, '150', 'online')
    client = _api(driver)
    today = timezone.localdate(timezone=driver_timezone(driver)).isoformat()
    got = _get(client, f'?date={today}&page_size=50')
    assert len(got['results']) == 1
    assert _get(client, '?date=2001-01-01&page_size=50')['results'] == []
    assert client.get('/api/v1/driver/earnings/?date=yesterday').status_code == 400


def test_trips_and_payouts_for_a_range_with_search(driver):  # noqa: F811
    """11 Nov: Trips and Payouts take the Earnings periods (?start=&end=) and a search."""
    from servers.driver.models import WithdrawalRequest
    from servers.ride.models import Trip

    _settle(driver, '150', 'online')
    _settle(driver, '160', 'cash')
    first, second = Trip.objects.filter(driver_id=driver).order_by('id')
    Trip.objects.filter(pk=first.pk).update(pickup_address='Gachibowli, Hyderabad', destination_address='Madhapur')
    client = _api(driver)
    today = timezone.localdate(timezone=driver_timezone(driver))
    week = f'start={(today - timedelta(days=6)).isoformat()}&end={today.isoformat()}'
    got = _get(client, f'?{week}&page_size=1')
    assert got['count'] == 2 and len(got['results']) == 1 and got['next']
    assert {'pickup_address', 'destination_address', 'ride_class'} <= set(got['results'][0])
    assert _get(client, '?start=2001-01-01&end=2001-01-31')['count'] == 0
    hit = _get(client, f'?{week}&q=gachi')['results']
    assert [r['trip_id_val'] for r in hit] == [first.id] and hit[0]['pickup_address'].startswith('Gachibowli')
    assert [r['trip_id_val'] for r in _get(client, f'?q=%23{second.id}')['results']] == [second.id]
    assert client.get('/api/v1/driver/earnings/?start=11/10/2026').status_code == 400

    w = WithdrawalRequest.objects.create(driver=driver, amount_minor=25000, currency='INR', status='completed')
    pay = lambda q: client.get('/api/v1/driver/withdrawals/history/?' + q).json()['data']  # noqa: E731
    assert pay(week)['count'] == 1
    assert pay('start=2001-01-01&end=2001-01-31')['count'] == 0
    assert [r['id'] for r in pay('q=250')['results']] == [w.id]
    assert [r['id'] for r in pay(f'q=%23{w.id}')['results']] == [w.id]
    assert pay('q=999999')['count'] == 0


def test_the_statement_says_who_and_from_whom(driver, settings):  # noqa: F811
    """11 Nov: name, masked phone and PAN, city, period, company, statement number and date."""
    settings.PLATFORM_LEGAL_ADDRESS = '1-2-3 HITEC City, Hyderabad 500081'
    settings.PLATFORM_GSTIN = ''
    Wallet.objects.get_or_create(user_id=driver.user_id, scope=Wallet.SCOPE_DRIVER, defaults={'currency': 'INR'})
    _settle(driver, '240', 'online')
    client = _api(driver)
    key = _get(client, 'months/')['months'][0]['month']
    st = _get(client, f'statement/?month={key}')
    assert st['number'] == f"SG-{key.replace('-', '')}-{driver.public_ref}" and st['produced_on']
    assert st['phone_masked'].endswith(driver.user_id.phone_number[-4:]) and '•' in st['phone_masked']
    assert st['company']['address'].startswith('1-2-3')
    r = client.get(f'/api/v1/driver/earnings/statement/?month={key}&as=csv')
    rows = {row[0]: row[1:] for row in csv.reader(io.StringIO(r.content.decode('utf-8-sig'))) if row}
    assert rows['Statement number'][0] == st['number'] and rows['Phone'][0] == st['phone_masked']
    assert rows['Registered address'][0].startswith('1-2-3') and 'GSTIN' not in rows     # not configured: left out
    from datetime import date as _date
    dmy = lambda iso: f'{int(iso[8:10])} {_date.fromisoformat(iso):%b %Y}'  # noqa: E731 - India: 2 Dec 2026
    assert rows['Period'][0].endswith(f"{dmy(st['start'])} to {dmy(st['end'])}")
    assert rows['Produced on'][0] == dmy(st['produced_on'])
    pdf = client.get(f'/api/v1/driver/earnings/statement/?month={key}&as=pdf').content
    assert b'%PDF' == pdf[:4]


def test_the_trip_detail_and_report_a_problem(driver):  # noqa: F811
    from servers.ride.models import Trip

    Wallet.objects.get_or_create(user_id=driver.user_id, scope=Wallet.SCOPE_DRIVER, defaults={'currency': 'INR'})
    _settle(driver, '200', 'online')
    trip = Trip.objects.filter(driver_id=driver).latest('id')
    Trip.objects.filter(pk=trip.pk).update(pickup_address='Cyber Towers, HITEC City', destination_address='Charminar')
    trip.user_id.full_name = 'Lakshmi Devi'
    trip.user_id.save(update_fields=['full_name'])
    client = _api(driver)
    r = client.get(f'/api/v1/driver/trips/{trip.id}/')
    assert r.status_code == 200, r.content[:300]
    d = r.json()['data']
    assert (d['pickup_address'], d['destination_address']) == ('Cyber Towers, HITEC City', 'Charminar')
    assert d['rider']['first_name'] == 'Lakshmi' and d['payment_method'] == 'online'
    assert Decimal(d['fare']) - Decimal(d['platform_fee']) == Decimal(d['earned'])
    assert client.get(f'/api/v1/driver/trips/{trip.id + 999}/').status_code == 404
    t = client.post('/api/v1/support/tickets/create/', {'issue_type': 'other', 'trip_id': trip.id,
                                                        'description': 'The rider left a bag in the car.'},
                    format='json')
    assert t.status_code == 201, t.content[:300]
    from servers.support.models import SupportTicket
    assert SupportTicket.objects.get(pk=t.json()['data']['id']).trip_id_id == trip.id


def test_the_vehicle_list_puts_the_active_vehicle_first(driver):  # noqa: F811
    from servers.driver.models import Vehicle, VehicleType

    sedan, _ = VehicleType.objects.get_or_create(type='sedan')
    first = driver.active_vehicle or Vehicle.objects.filter(driver_id=driver, status='active').first() or Vehicle.objects.create(driver_id=driver, vehicle_type_id=sedan, vehicle_number='TS09AA0001',
                                                             brand='Maruti Suzuki', model='Dzire', year=2024)
    driver.active_vehicle = first
    driver.save(update_fields=['active_vehicle'])
    Vehicle.objects.create(driver_id=driver, vehicle_type_id=sedan, vehicle_number='TS09AA0002', brand='Old', model='Car', year=2015,
                           status='inactive')  # 12 Nov: one active vehicle per driver
    got = _api(driver).get('/api/v1/driver/vehicles/').json()['data']
    assert got[0]['id'] == first.id and len(got) >= 2


def test_a_refund_shows_on_its_trip_in_every_view(driver):  # noqa: F811
    """11 Nov: Trips row, Dashboard days, Earnings history, period totals, statement and CSV agree."""
    from servers.ride.models import Trip

    Wallet.objects.get_or_create(user_id=driver.user_id, scope=Wallet.SCOPE_DRIVER, defaults={'currency': 'INR'})
    _settle(driver, '200', 'cash')
    trip = Trip.objects.filter(driver_id=driver).latest('id')
    WalletTransaction.objects.create(user_id=driver.user_id, amount_minor=3000, currency='INR', txn_type='credit',
                                     status='completed', purpose='platform_fee_refund', reference_id=f'TRIP_{trip.id}',
                                     idempotency_key=f'PLATFORM_FEE_REFUND_TRIP_{trip.id}')
    client = _api(driver)
    today = timezone.localdate(timezone=driver_timezone(driver)).isoformat()
    row = _get(client, f'?date={today}&page_size=50')['results'][0]
    assert (row['commission'], row['net_amount'], row['platform_fee_refunded']) == ('0.00', '200.00', '30.00')
    day = _get(client, 'history/?period=day')['summary']
    month = _get(client, 'history/?period=month')['summary']
    assert Decimal(day['platform_fee']) == 0 and Decimal(day['earned']) == 200
    assert month['earned'] == day['earned']
    daily = client.get('/api/v1/driver/earnings/daily/?days=1').json()['data']['days'][-1]
    period = client.get('/api/v1/driver/earnings/period/?period=today').json()['data']
    assert Decimal(daily['net']) == 200 and Decimal(period['net']) == 200 and Decimal(period['commission']) == 0
    key = today[:7]
    st = _get(client, f'statement/?month={key}')
    assert st['summary']['earned'] == month['earned'] and st['trips'][0]['earned'] == '200.00'
    r = client.get(f'/api/v1/driver/earnings/statement/?month={key}&as=csv')
    rows = {x[0]: x[1:] for x in csv.reader(io.StringIO(r.content.decode('utf-8-sig'))) if x}
    assert rows['You earned'][0] == '+₹200'
    detail = client.get(f'/api/v1/driver/trips/{trip.id}/').json()['data']
    assert (detail['platform_fee'], detail['earned'], detail['platform_fee_refunded']) == ('0.00', '200.00', '30.00')


def test_every_trip_count_is_the_earnings_count(driver):  # noqa: F811
    Wallet.objects.get_or_create(user_id=driver.user_id, scope=Wallet.SCOPE_DRIVER, defaults={'currency': 'INR'})
    _settle(driver, '150', 'online')
    _settle(driver, '160', 'cash')
    type(driver).objects.filter(pk=driver.pk).update(total_trips=30)             # a drifted counter
    client = _api(driver)
    profile = client.get('/api/v1/driver/driver/profile/').json()['data']
    month = _get(client, 'history/?period=month')['summary']
    assert profile['total_trips'] == month['trips'] == 2

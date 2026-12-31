"""Round 19 (QA device feedback): notification routing fields, one payout notice per real need,
chat away notices, "Who's riding?" and the live map's driver list."""
from datetime import date

import pytest
from django.core.cache import cache

from servers.admin_access.models import AdminAssignment, AdminRole
from servers.driver import payout_setup as ps
from servers.ride import chat_consumer
from servers.ride.models import Trip
from servers.ride.passenger import clean_passenger
from servers.ride.serializers import TripDetailSerializer
from servers.rider.models import Notification
from servers.rider.serializers import NotificationSerializer

from finance_world import operator
from test_inr_whole_rupees_1123 import india  # noqa: F401
import test_live_ops
from test_live_ops import AUS, BASE, DRIVER_NAME, HYD, PLATE, body, put_driver
from test_pricing_module import geo, world  # noqa: F401

pytestmark = pytest.mark.django_db
ROSTER = f'{BASE}/roster/'


@pytest.fixture
def live_world(db):
    test_live_ops.Geography.reset()
    yield test_live_ops.build_world()
    test_live_ops.Geography.reset()


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


# --- 2: what a notification tap opens -------------------------------------------------------

def test_a_notification_carries_its_type_trip_and_event(india):  # noqa: F811
    row = Notification.objects.create(
        user_id=india.driver.user_id, title='t', message='m', notif_type='payout',
        data={'template_key': 'payout.missing_details', 'variable_names': ['x']})
    out = NotificationSerializer(row).data
    assert out['notif_type'] == 'payout' and out['trip_id'] is None
    assert out['data'] == {'template_key': 'payout.missing_details', 'event': 'payout.missing_details'}


# --- 3: the payout notice only when nothing is on file, once a week --------------------------

def _run(country, week, scope='x'):
    from servers.payments.models import PayoutRun
    return PayoutRun.objects.create(country=country, week_start=week, scope_key=scope, currency='INR')


def test_no_payout_notice_when_a_upi_is_on_file(india, monkeypatch):  # noqa: F811
    from servers.payments import weekly_payout
    from servers.payments.models import DriverPayoutNotice
    sent = []
    monkeypatch.setattr(weekly_payout, 'deliver_payout_notice', lambda n: sent.append(n.pk) or True)
    d = india.driver
    d.upi_id = 'priya@oksbi'
    d.save()
    assert ps.setup(d, 'IN')['step'] != ps.ADD
    weekly_payout._queue_driver_notices(_run('IN', date(2026, 12, 28)), [d])
    assert sent == [] and not DriverPayoutNotice.objects.filter(driver=d).exists()


def test_one_payout_notice_per_driver_per_week_across_runs(india, monkeypatch):  # noqa: F811
    from servers.payments import weekly_payout
    sent = []
    monkeypatch.setattr(weekly_payout, 'deliver_payout_notice', lambda n: sent.append(n.pk) or True)
    d = india.driver
    d.upi_id = ''
    d.save()
    week = date(2026, 12, 28)
    weekly_payout._queue_driver_notices(_run('IN', week, 'a'), [d])
    weekly_payout._queue_driver_notices(_run('IN', week, 'b'), [d])   # another scope, same week
    assert len(sent) == 1


def test_payout_lines_are_plain_sentences(india):  # noqa: F811
    d = india.driver
    d.upi_id = 'priya@oksbi'
    d.save()
    line = ps.setup(d, 'IN')['line']
    assert line.startswith('UPI ') and '·' not in line and line.endswith('.')


# --- 10: chat away notice ---------------------------------------------------------------------

def test_chat_notifies_the_peer_only_when_away_and_at_most_every_30_s(india, monkeypatch):  # noqa: F811
    from finance_world import make_trip
    pushes = []
    monkeypatch.setattr('servers.notifications.direct.push.send_push_notification',
                        lambda user, title, msg, data=None: pushes.append((user.pk, data)) or True)
    trip = make_trip(india.hyd, india.rider, india.driver, fare=100, completed=False)
    rider_id = trip.user_id_id
    # The rider has the chat open: no notice.
    chat_consumer.mark_presence(trip.id, 'rider', True)
    assert chat_consumer.notify_peer_if_away(trip.id, 'driver', 'At the gate') is False
    chat_consumer.mark_presence(trip.id, 'rider', False)
    # Away: one in-app row and one push, then quiet for 30 s.
    assert chat_consumer.notify_peer_if_away(trip.id, 'driver', 'At the gate') is True
    assert chat_consumer.notify_peer_if_away(trip.id, 'driver', 'Here now') is False
    row = Notification.objects.get(user_id_id=rider_id, data__event='trip.chat_message')
    assert row.trip_id == trip.id and row.message == 'Open the trip chat to read it.' and 'gate' not in row.title
    assert pushes == [(rider_id, {'event': 'trip.chat_message', 'trip_id': str(trip.id),
                                  'sender_role': 'driver'})]


# --- 9: who's riding --------------------------------------------------------------------------

def test_passenger_needs_both_fields_and_a_valid_phone(india):  # noqa: F811
    user = india.driver.user_id
    user.country = 'IN'
    assert clean_passenger(user, '', '') == (None, None)
    assert clean_passenger(user, 'Amma', '')[1]['code'] == 'PASSENGER_INCOMPLETE'
    assert clean_passenger(user, 'Amma', '12')[1]['code'] == 'PASSENGER_PHONE_INVALID'
    passenger, error = clean_passenger(user, '  Amma   K ', '9000000001')
    assert error is None and passenger == {'name': 'Amma K', 'phone': '+919000000001'}


def test_driver_and_rider_see_the_passenger_others_do_not(india, rf):  # noqa: F811
    from finance_world import make_trip
    trip = make_trip(india.hyd, india.rider, india.driver, fare=100, completed=False)
    Trip.objects.filter(pk=trip.pk).update(passenger_name='Amma K', passenger_phone='+919000000001')
    trip.refresh_from_db()

    def seen_by(user):
        request = rf.get('/')
        request.user = user
        return TripDetailSerializer(trip, context={'request': request}).data['passenger']

    assert seen_by(trip.user_id) == {'name': 'Amma K', 'has_phone': True}
    if trip.driver_id:
        # The driver reaches the passenger through the masked call bridge, never by number.
        assert seen_by(trip.driver_id.user_id) == {'name': 'Amma K', 'has_phone': True}
    from finance_world import make_rider
    assert seen_by(make_rider('R19', 91)) is None


# --- 12: the live map's driver list -----------------------------------------------------------

def test_roster_names_vehicles_and_status_in_scope(live_world):
    world = live_world
    put_driver(world.drivers.hyd, HYD)
    put_driver(world.drivers.aus, AUS)
    trusted, _ = world.ops['city_ops_manager']
    rows = body(trusted.get(ROSTER))['drivers']
    assert [r['driver_id'] for r in rows] == [world.drivers.hyd.id]
    assert rows[0]['name'] == DRIVER_NAME and rows[0]['plate'] == PLATE
    assert rows[0]['status'] in ('online', 'on_trip') and rows[0]['vehicle_type']


def test_roster_masks_names_and_plates_without_pii_view(live_world):
    world = live_world
    put_driver(world.drivers.hyd, HYD)
    role = AdminRole.objects.create(code='blind_map19', name='Blind map', permissions=['liveops.read'])
    blind, user = operator('analyst', world.geo, 'IN-TG-HYD')
    AdminAssignment.objects.filter(admin=user).update(role=role)
    row = body(blind.get(ROSTER))['drivers'][0]
    assert row['name'] != DRIVER_NAME and row['plate'] != PLATE and '••' in row['plate']


def test_roster_is_refused_to_aggregate_only_roles(live_world):
    world = live_world
    analyst, _ = world.ops['analyst']
    assert analyst.get(ROSTER).status_code == 403


# --- 14: SES events for any email, suppression by address --------------------------------------

def _sns(event_type, address, bounce_type='Permanent'):
    import json
    inner = {'eventType': event_type, 'mail': {'messageId': f'm-{event_type}'}}
    if event_type == 'Bounce':
        inner['bounce'] = {'bounceType': bounce_type, 'bouncedRecipients': [{'emailAddress': address}]}
    elif event_type == 'Complaint':
        inner['complaint'] = {'complainedRecipients': [{'emailAddress': address}]}
    else:
        inner['delivery'] = {'recipients': [address]}
    return json.dumps({'Type': 'Notification', 'Message': json.dumps(inner)})


@pytest.mark.parametrize('event_type,suppressed', [('Delivery', False), ('Bounce', True), ('Complaint', True)])
def test_ses_events_are_recorded_for_mail_without_a_message_row(rf, settings, event_type, suppressed):
    from base.auth_email import email_suppressed
    from integrations.email.ses import SesEmail
    from servers.notifications.models import EmailEvent
    from servers.notifications.webhooks import _apply

    address = f'{event_type.lower()}@simulator.amazonses.com'
    request = rf.post('/', data=_sns(event_type, address), content_type='text/plain')
    for event in SesEmail.parse_webhook(request):
        _apply('ses', event)
    row = EmailEvent.objects.get()
    assert row.event == event_type.lower() and row.recipient_domain == 'simulator.amazonses.com'
    assert address not in str(row.__dict__)          # fingerprint only
    assert email_suppressed(address) is suppressed
    # SNS repeating itself records nothing new.
    for event in SesEmail.parse_webhook(rf.post('/', data=_sns(event_type, address), content_type='text/plain')):
        _apply('ses', event)
    assert EmailEvent.objects.count() == 1


def test_a_transient_bounce_does_not_suppress(rf):
    from base.auth_email import email_suppressed
    from integrations.email.ses import SesEmail
    from servers.notifications.webhooks import _apply

    address = 'soft@simulator.amazonses.com'
    for event in SesEmail.parse_webhook(rf.post('/', data=_sns('Bounce', address, 'Transient'),
                                                content_type='text/plain')):
        _apply('ses', event)
    assert email_suppressed(address) is False


def test_qa_may_write_to_the_ses_simulator_only_outside_its_allowlist(settings, monkeypatch):
    from base import auth_email
    monkeypatch.setattr(auth_email, 'backend_leaves_the_machine', lambda: True)
    settings.ENVIRONMENT = 'qa'
    settings.AUTH_EMAIL_ALLOWLIST = ['qa@deeptrics.com']
    assert auth_email.recipient_allowed('bounce@simulator.amazonses.com')[0] is True
    assert auth_email.recipient_allowed('someone@example.com')[0] is False

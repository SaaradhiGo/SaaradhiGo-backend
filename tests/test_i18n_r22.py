"""Round 22: pushes and server-written texts follow the account's language (en/hi/te India, en/es US)."""
import re
from decimal import Decimal as D
from io import StringIO
from unittest import mock

import pytest
from django.core.management import call_command

from conftest import seed_actor

from servers.auth_user.models import UserPreference
from servers.notifications import dispatcher, i18n_copy, seed_data
from servers.notifications.i18n_copy import COPY, LANGUAGES, language_for, localize, text
from servers.notifications.ride_copy import ride_copy
from test_driver_fee_plans import DAY, india, plan, trips_on  # noqa: F401
from test_pricing_module import geo, world  # noqa: F401

pytestmark = [pytest.mark.django_db, pytest.mark.no_default_commission]

IN, US = '+919999999999', '+14155550123'


class _Pref:
    def __init__(self, language):
        self.preferred_language = language


class _U:
    def __init__(self, phone, language):
        self.phone_number, self.preference = phone, _Pref(language)


@pytest.fixture
def templates(geo):  # noqa: F811
    """The shipped templates, as the seed command writes them."""
    call_command('seed_notification_templates', actor_email=seed_actor().email, stdout=StringIO())


def speaks(user, language, phone=None):
    if phone:
        user.phone_number = phone
        user.save(update_fields=['phone_number'])
    UserPreference.objects.update_or_create(user=user, defaults={'preferred_language': language})
    user.refresh_from_db()
    return user


def test_every_key_has_every_language_with_the_same_placeholders():
    for key, words in COPY.items():
        assert set(words) == set(LANGUAGES), key
        # {c} is the English US/India spelling of "cancelled": only English needs it.
        wanted = sorted(set(re.findall(r'\{(\w+)\}', words['en'])) - {'c'})
        for lang in LANGUAGES:
            assert words[lang].strip(), (key, lang)
            assert sorted(set(re.findall(r'\{(\w+)\}', words[lang])) - {'c'}) == wanted, (key, lang)


def test_every_shipped_push_and_in_app_template_is_translated():
    for key, channel in seed_data.COPY:
        if channel in ('push', 'in_app'):
            assert f'tpl.{key}.{channel}.body' in COPY, (key, channel)
            assert f'tpl.{key}.{channel}.title' in COPY, (key, channel)


@pytest.mark.parametrize('phone,saved,lang', [
    (IN, 'hi', 'hi'), (IN, 'te', 'te'), (IN, 'en', 'en'), (IN, None, 'en'), (IN, 'es', 'en'), (IN, 'fr', 'en'),
    (US, 'es', 'es'), (US, 'hi', 'en'), (None, 'te', 'te'),
])
def test_language_by_account_market(phone, saved, lang):
    assert language_for(phone, saved) == lang


def test_ride_copy_follows_the_account():
    assert ride_copy('driver_arrived', _U(IN, 'hi'))[0] == 'ड्राइवर पहुँच गया'
    assert ride_copy('driver_arrived', _U(IN, 'te'))[0] == 'డ్రైవర్ చేరుకున్నారు'
    assert ride_copy('completed', _U(US, 'es'), fare='$9.00')[1] == 'Tu viaje terminó. Tarifa final: $9.00'
    assert ride_copy('rider_canceled', _U(US, 'xx'))[0] == 'Ride canceled'
    assert ride_copy('rider_canceled', _U(IN, None))[0] == 'Ride cancelled'


def test_offer_push_is_written_in_each_drivers_language(auth_client_driver):
    from servers.ride import dispatch

    _client, user = auth_client_driver
    speaks(user, 'te')
    user.fcm_token = 'tok'
    user.save(update_fields=['fcm_token'])
    with mock.patch('servers.notifications.direct.push.send_push_notification_task.delay') as delay:
        assert dispatch._enqueue_offer_pushes([user.driver.id], 7, 'R') == 1
    assert delay.call_args.args[1:3] == ('కొత్త రైడ్ అభ్యర్థన', 'మీకు కొత్త రైడ్ అభ్యర్థన వచ్చింది.')


def test_chat_notice_and_credit_notice(auth_client_rider):
    from servers.ride import chat_consumer
    from servers.ride.models import Trip, TripStatus
    from servers.rider.credits import issue_promo_credit
    from servers.rider.models import Notification

    _client, rider = auth_client_rider
    speaks(rider, 'hi')
    trip = Trip.objects.create(user_id=rider, pickup_lat=D('17.4'), pickup_long=D('78.4'),
                               destination_lat=D('17.45'), destination_long=D('78.36'), estimated_fare=D('150'),
                               status_id=TripStatus.objects.get_or_create(status_code='accepted')[0])
    with mock.patch('servers.notifications.direct.push.send_push_notification') as push:
        assert chat_consumer.notify_peer_if_away(trip.id, 'driver', 'hello') is True
    assert push.call_args.args[1:3] == ('आपके ड्राइवर का नया संदेश', 'पढ़ने के लिए ट्रिप चैट खोलें।')
    issue_promo_credit(rider, D('50'), 'WELCOME', 'i18n-1')
    assert Notification.objects.filter(user_id=rider, title__contains='क्रेडिट मिले').exists()


@pytest.mark.parametrize('language,title', [('te', 'Vehicle insurance: 18 Dec 2026న గడువు ముగుస్తుంది'),
                                            ('en', 'Vehicle insurance expires on 18 Dec 2026')])
def test_dispatcher_templates(templates, auth_client_driver, language, title):
    _client, user = auth_client_driver
    speaks(user, language)
    context = {'document': 'Vehicle insurance', 'date': '18 Dec 2026', 'days': '7'}
    rows = dispatcher.notify(seed_data.DOCUMENT_EXPIRING, user, context, channels=('push', 'in_app'),
                             idempotency_key=f'i18n-{language}')
    assert {r.channel for r in rows} == {'push', 'in_app'}
    if language == 'en':
        assert all(r.title == title for r in rows)
    else:
        assert all(r.title == 'వాహన బీమా: 18 Dec 2026న గడువు ముగుస్తుంది' for r in rows)


def test_dispatcher_translates_the_words_that_arrive_as_variables(templates, auth_client_rider):
    _client, rider = auth_client_rider
    speaks(rider, 'es', US)
    rows = dispatcher.notify(seed_data.OPERATOR_ENDED_RIDER, rider,
                             {'trip_id': 'BOI-1', 'charge_text': 'You pay $4.00 for the distance driven.'},
                             channels=('push',), idempotency_key='i18n-ended')
    assert rows[0].body == 'SaaradhiGo finalizó el viaje BOI-1. Pagas $4.00 por la distancia recorrida.'


@pytest.mark.parametrize('english', [
    'Today: 12 trips × ₹10 = ₹120 (cap ₹149)', '20 Nov: 1 trip × ₹10 = ₹10', 'No trips, no fee.',
    'No fee on 20 Nov: earnings under ₹1,000.', 'No fee today: earnings under ₹1,000.',
    'Nov 14: daily pass $5.00', 'Today: 3 trips, no platform fee',
    'No fee: your first 60 days are free (until 20 Jan).',
])
def test_stored_fee_words_translate_and_keep_their_figures(english):
    for lang in ('hi', 'te', 'es'):
        words = localize(english, lang)
        assert words != english
        assert re.findall(r'[₹$][\d,.]+\d', words) == re.findall(r'[₹$][\d,.]+\d', english)
    assert localize(english, 'en') == english
    assert localize('A note an operator typed.', 'hi') == 'A note an operator typed.'


def test_plan_words_in_the_drivers_language(india):  # noqa: F811
    from servers.pricing import fee_plans

    words = fee_plans.fee_words(india.driver, today=DAY, lang='hi')
    assert words.startswith('फ़ेयर-शेयर प्लान: ₹10 प्रति ट्रिप') and '₹149' in words
    assert fee_plans.fee_words(india.driver, today=DAY).startswith('Fair-share plan: ₹10 a trip')


def test_us_day_on_a_zero_fee_plan_counts_the_trips_done():
    """Round 22: the US launch plan charges nothing, and the day read "0 trips × $0.00"."""
    from servers.pricing import fee_plans
    from servers.pricing.fee_plan_models import DriverFeePlan

    launch = DriverFeePlan(country='US', plan_type='per_trip_fee', currency='USD',
                           amounts={'*': {'per_trip_fee_minor': 0}})
    day = fee_plans.day_fee(launch, 'standard', [900, 1200, 800])
    assert (day.fee_minor, day.trips, day.explanation) == (0, 3, 'Today: 3 trips, no platform fee')
    assert localize(day.explanation, 'es') == 'Hoy: 3 viajes, sin cuota de plataforma'


def test_offer_words_and_receipt_notes():
    from servers.ride import dispatch, invoice_lines

    words = 'Collected from the rider and paid by SaaradhiGo to the airport. You pay nothing.'
    line = {'label': 'Airport fee', 'amount': '250.00', 'you_pay': False, 'words': words}
    out = dispatch._in_language({'trip_extras': [line]}, 'hi')['trip_extras'][0]
    assert 'एयरपोर्ट' in out['words'] and out['label'] == 'एयरपोर्ट शुल्क' and out['amount'] == '250.00'
    assert dispatch._in_language({'trip_extras': [line]}, 'en')['trip_extras'][0]['words'] == words
    invoice = {'on_behalf_title': 'Collected on behalf of others',
               'extras': [{'note': 'Collected on behalf of GMR. SaaradhiGo pays it.', 'amount': '1'}]}
    te = invoice_lines.in_language(invoice, 'te')
    assert te['extras'][0]['note'] == 'GMR తరఫున వసూలు చేశారు. SaaradhiGo చెల్లిస్తుంది.'
    assert te['on_behalf_title'] == text('note.on_behalf_title', 'te')


def test_payout_setup_line(india):  # noqa: F811
    from servers.driver import payout_setup

    india.driver.upi_id = None
    got = payout_setup.setup(india.driver, 'IN', 'hi')
    assert got['line'] == text('payout.add', 'hi') and got['action'] == text('payout.action_add', 'hi')
    assert got['step'] == 'add'


def test_a_us_account_can_save_spanish(auth_client_rider):
    client, rider = auth_client_rider
    rider.phone_number = US
    rider.save(update_fields=['phone_number'])
    response = client.patch('/api/v1/auth/update/', {'preferred_language': 'es'}, format='json')
    assert response.status_code == 200, response.status_code
    assert i18n_copy.language_of(type(rider).objects.get(pk=rider.pk)) == 'es'

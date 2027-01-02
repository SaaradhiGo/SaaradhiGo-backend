"""Round 19: "Who's riding?" -- a rider booking for someone else gives that person's name and phone."""

from base.countries import normalize_phone

NAME_MAX = 80


def clean_passenger(user, name, phone):
    """(passenger dict or None, error dict or None). Both fields or neither; the phone in the
    rider's own market, stored as E.164."""
    name = ' '.join(str(name or '').split())[:NAME_MAX]
    raw_phone = str(phone or '').strip()
    if not name and not raw_phone:
        return None, None
    if not name or not raw_phone:
        return None, {'code': 'PASSENGER_INCOMPLETE', 'field': 'passenger_name' if not name else 'passenger_phone',
                      'message': "Add the rider's name and phone number, or choose Me."}
    country = (getattr(user, 'country', '') or '').upper() or None
    e164 = normalize_phone(raw_phone, country)
    if not e164:
        return None, {'code': 'PASSENGER_PHONE_INVALID', 'field': 'passenger_phone',
                      'message': "Enter the rider's phone number with its country code, for example +91 and 10 digits."}
    if e164 == (getattr(user, 'phone_number', '') or ''):
        return None, None  # round 23: the rider's own number is "Me", never a dead end
    return {'name': name, 'phone': e164}, None


#: India DLT: a template variable holds at most 30 characters.
VAR_MAX = 30


def _short(value, fallback=''):
    value = ' '.join(str(value or '').split())
    return (value or fallback)[:VAR_MAX]


def vehicle_words(vehicle):
    """'White Dzire TS09AB1234' in at most VAR_MAX characters: the plate whole, colour and model cut
    to fit. 'a car' when nothing is known."""
    def clean(attr):
        v = ' '.join(str(getattr(vehicle, attr, '') or '').split())
        return '' if v == 'Unknown' else v
    plate = clean('vehicle_number')[:VAR_MAX]
    looks = ' '.join(x for x in (clean('color'), clean('model') or clean('brand')) if x)
    room = VAR_MAX - len(plate) - (1 if plate else 0)
    if len(looks) > room:  # cut at a word, never mid-word
        looks = looks[:max(room, 0) + 1].rsplit(' ', 1)[0] if ' ' in looks[:max(room, 0) + 1] else ''
    looks = looks.strip()
    return ' '.join(x for x in (looks, plate) if x) or 'a car'


def notify_passenger_assigned(trip, driver, vehicle):
    """Round 23 (owner): a ride booked for someone else -- text that person who is coming (driver,
    car, plate) once a driver accepts. The SMS rules decide delivery: QA texts only its test
    numbers, India needs the DLT template registered (`passenger_ride_in`). Never raises; the
    number is never logged."""
    import logging

    from base import sms_templates
    logger = logging.getLogger(__name__)
    try:
        phone = trip.passenger_phone or ''
        if not phone or not trip.passenger_name:
            return None
        kind = 'passenger_ride_in' if sms_templates.country_of_phone(phone) == 'IN' else 'passenger_ride'
        # The first name on file; public_name's own 'Your driver' fallback would read "Your is coming".
        first = (getattr(getattr(driver, 'user_id', None), 'full_name', '') or '').split()
        values = {'driver': _short(first[0] if first else '', 'a driver'),
                  'vehicle': vehicle_words(vehicle)}
        from servers.notifications.direct.sms import send_sms
        result = send_sms(phone, sms_templates.render(kind, **values), kind=kind, values=values, ttl=3600)
        logger.info('passenger_sms queued=%s trip=%s kind=%s', bool(result), trip.pk, kind)
        return result
    except Exception:  # noqa: BLE001 - the accept never fails for want of this text
        logger.exception('passenger_sms failed trip=%s', getattr(trip, 'pk', None))
        return None

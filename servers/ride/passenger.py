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
    return {'name': name, 'phone': e164}, None

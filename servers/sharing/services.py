"""Trusted contacts, trip share links and what a contact may see (2026-11-09).

PRIVACY OF THE PUBLIC PAGE (/t/<token>)
    It shows the rider's FIRST name, the pickup and drop AREAS (never the first, most exact
    part of an address), the driver's first name, the vehicle and plate, the driver's live
    position, the trip status and the arrival time. It never shows a phone number, the fare
    or the rider's full name. `public_trip` is the only function that builds it, and
    tests/test_sharing.py asserts the payload holds no phone digits and no fare.
"""

import re
import secrets
import string
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import SharingPreference, TripShare, TrustedContact

MAX_CONTACTS = 5
#: A link dies this long after the trip ends.
LINGER = timedelta(minutes=30)
ENDED = ('completed', 'cancelled')


def first_name(full_name, fallback=''):
    """First word, at most 30 characters (one DLT variable, TRAI 2023)."""
    parts = (full_name or '').strip().split()
    return parts[0][:30] if parts else fallback


_COUNTRY_WORDS = {'india', 'united states', 'usa', 'us', 'united states of america'}
#: States and union territories (India) and states (US, names and codes). A trailing one is dropped,
#: so the two parts kept are the area and the city.
_STATE_WORDS = {
    'andhra pradesh', 'arunachal pradesh', 'assam', 'bihar', 'chhattisgarh', 'goa', 'gujarat',
    'haryana', 'himachal pradesh', 'jharkhand', 'karnataka', 'kerala', 'madhya pradesh',
    'maharashtra', 'manipur', 'meghalaya', 'mizoram', 'nagaland', 'odisha', 'punjab', 'rajasthan',
    'sikkim', 'tamil nadu', 'telangana', 'tripura', 'uttar pradesh', 'uttarakhand', 'west bengal',
    'delhi', 'new delhi', 'jammu and kashmir', 'ladakh', 'puducherry', 'chandigarh',
    'andaman and nicobar islands', 'lakshadweep', 'dadra and nagar haveli and daman and diu',
    'alabama', 'alaska', 'arizona', 'arkansas', 'california', 'colorado', 'connecticut', 'delaware',
    'florida', 'georgia', 'hawaii', 'idaho', 'illinois', 'indiana', 'iowa', 'kansas', 'kentucky',
    'louisiana', 'maine', 'maryland', 'massachusetts', 'michigan', 'minnesota', 'mississippi',
    'missouri', 'montana', 'nebraska', 'nevada', 'new hampshire', 'new jersey', 'new mexico',
    'new york', 'north carolina', 'north dakota', 'ohio', 'oklahoma', 'oregon', 'pennsylvania',
    'rhode island', 'south carolina', 'south dakota', 'tennessee', 'texas', 'utah', 'vermont',
    'virginia', 'washington', 'west virginia', 'wisconsin', 'wyoming', 'district of columbia',
}
_STATE_CODE = re.compile(r'^[A-Z]{2}$')


def area_of(address):
    """The landmark/area part of an address, never its most exact part.

    "Flat 302, Sai Residency, Madhapur, Hyderabad, Telangana 500081, India" -> "Madhapur, Hyderabad".
    A trailing postcode is cut; parts holding a digit (door, plot and road numbers), the country
    and a trailing state are dropped; of what is left, the last two (area, city) are kept. With
    three or more left, the first (a building or a doorstep) is always among those dropped.
    """
    parts = [re.sub(r'\s*\d{5,6}(-\d{4})?$', '', p.strip()) for p in (address or '').split(',')]
    parts = [p for p in parts if p]
    parts = [p for p in parts if not re.search(r'\d', p) and p.lower() not in _COUNTRY_WORDS]
    if len(parts) >= 2 and (parts[-1].lower() in _STATE_WORDS or _STATE_CODE.match(parts[-1])):
        parts = parts[:-1]
    return ', '.join(parts[-2:])


def share_base_url():
    return (getattr(settings, 'TRIP_SHARE_BASE_URL', '') or settings.FRONTEND_URL).rstrip('/')


#: The only link base registered on DLT; India texts carry it fixed, so only the India stack sends them.
INDIA_LINK_BASE = 'https://www.saaradhigo.in'


def share_url(share):
    return f'{share_base_url()}/t/{share.token}'


def _ended_at(trip):
    return trip.completed_at or trip.cancelled_at


def _status(trip):
    return getattr(trip.status_id, 'status_code', None)


def share_is_live(share, now=None):
    if share is None or not share.active:
        return False
    trip = share.trip
    if _status(trip) in ENDED:
        ended = _ended_at(trip)
        return ended is not None and (now or timezone.now()) < ended + LINGER
    return True


def expires_at(share):
    ended = _ended_at(share.trip) if _status(share.trip) in ENDED else None
    return (ended + LINGER).isoformat() if ended else None


@transaction.atomic
def start_share(trip, source='manual'):
    """The trip's live share, created or reissued. An active one is returned as it is."""
    share = TripShare.objects.select_for_update().filter(trip=trip).first()
    if share is not None and share.active:
        return share, False
    # 22 letters and digits (about 131 bits): fits one alphanumeric DLT variable.
    token = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(22))
    if share is None:
        share = TripShare.objects.create(trip=trip, token=token, source=source)
    else:
        share.token, share.active, share.source, share.stopped_at = token, True, source, None
        share.save(update_fields=['token', 'active', 'source', 'stopped_at'])
    return share, True


def stop_share(trip):
    return TripShare.objects.filter(trip=trip, active=True).update(
        active=False, stopped_at=timezone.now())


def share_json(share):
    live = share_is_live(share)
    return {'active': live, 'url': share_url(share) if live else None,
            'expires_at': expires_at(share) if live else None, 'source': share.source}


def auto_share_on(user):
    pref = SharingPreference.objects.filter(user=user).first()
    return bool(pref and pref.auto_share)


def contacts_of(user):
    return list(TrustedContact.objects.filter(rider=user))


def on_trip_started(trip_id):
    """Auto-share: the rider's setting on, and contacts to share with -> one SMS each."""
    from servers.ride.models import Trip

    from . import sms

    trip = Trip.objects.select_related('user_id', 'status_id').filter(pk=trip_id).first()
    if trip is None or not auto_share_on(trip.user_id):
        return 0
    contacts = contacts_of(trip.user_id)
    if not contacts:
        return 0
    share, _ = start_share(trip, source='auto')
    name = first_name(trip.user_id.full_name, 'Your contact')
    from base import sms_templates
    sent = 0
    for c in contacts:
        kind, values = _link_sms('trip_share', name, share, c)
        sent += bool(sms.send(trip.user_id, c, 'trip_share', sms_templates.render(kind, **values),
                              trip_id=trip.id, template=(kind, values)))
    return sent


def on_sos(trip, user):
    """The rider pressed SOS on a trip: every trusted contact gets the link."""
    from . import sms

    if trip is None or trip.user_id_id != user.id:
        return 0
    contacts = contacts_of(user)
    if not contacts:
        return 0
    share, _ = start_share(trip, source='sos')
    name = first_name(user.full_name, 'Your contact')
    from base import sms_templates
    sent = 0
    for c in contacts:
        kind, values = _link_sms('sos_contact', name, share, c)
        sent += bool(sms.send(user, c, 'sos', sms_templates.render(kind, **values),
                              trip_id=trip.id, template=(kind, values)))
    return sent


def _link_sms(kind, name, share, contact):
    """India numbers on the India stack get the DLT text with the fixed link; others the full URL."""
    from base import sms_templates
    if sms_templates.country_of_phone(contact.phone) == 'IN' and share_base_url() == INDIA_LINK_BASE:
        return f'{kind}_in', {'name': name, 'token': share.token}
    return kind, {'name': name, 'url': share_url(share)}


def _target(trip, status):
    """The pickup until the trip starts, then the destination; None once it has ended."""
    if status in ENDED:
        return None
    lat, lng = ((trip.pickup_lat, trip.pickup_long) if status in ('accepted', 'reached', 'arrived')
                else (trip.destination_lat, trip.destination_long))
    if lat is None or lng is None:
        return None
    return {'lat': round(float(lat), 3), 'lng': round(float(lng), 3)}


#: The route is cut this far short of its exact ends, so the line never points at a door.
ROUTE_TRIM_M = 150
ROUTE_MAX_POINTS = 120


def _encode(points):
    """Encoded polyline (precision 5) of `[(lat, lng), ...]`."""
    out, plat, plng = [], 0, 0
    for lat, lng in points:
        for value, prev in ((round(lat * 1e5), plat), (round(lng * 1e5), plng)):
            v = value - prev
            v = ~(v << 1) if v < 0 else v << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        plat, plng = round(lat * 1e5), round(lng * 1e5)
    return ''.join(out)


def _route(trip, status):
    """The leg the car is on (to the pickup, then to the drop), thinned and trimmed at both ends."""
    from servers.safety.geometry import decode_polyline, distance_to_polyline_m

    if status in ENDED:
        return None
    leg = trip.pickup_route_polyline if status in ('accepted', 'reached', 'arrived') else trip.planned_route_polyline
    points = decode_polyline(leg)
    if len(points) < 2:
        return None
    ends = [points[0], points[-1]]
    kept = [p for p in points if all(distance_to_polyline_m(p[0], p[1], [e, e]) > ROUTE_TRIM_M for e in ends)]
    if len(kept) < 2:
        return None
    step = max(1, len(kept) // ROUTE_MAX_POINTS)
    kept = kept[::step] + ([kept[-1]] if (len(kept) - 1) % step else [])
    return _encode([(round(a, 4), round(b, 4)) for a, b in kept])


def public_trip(share):
    """What the public page shows. See the module docstring for what it must never show."""
    from servers.ride import eta

    if not share_is_live(share):
        return {'live': False, 'message': 'This trip has ended.'}
    trip = share.trip
    driver = trip.driver_id
    vehicle = trip.vehicle_id
    status = _status(trip)
    position = None
    est = None
    if status not in ENDED and driver is not None:
        position = eta.driver_position(driver.pk)
        est = eta.compute(trip, driver_at=position) if position else None
    return {
        'live': True,
        'status': status,
        'rider_first_name': first_name(trip.user_id.full_name, 'Your contact'),
        'pickup_area': area_of(trip.pickup_address),
        'destination_area': area_of(trip.destination_address),
        'driver_first_name': first_name(driver.user_id.full_name, 'Driver') if driver else None,
        'vehicle': ({'brand': vehicle.brand or '', 'model': vehicle.model or '',
                     'color': vehicle.color or '', 'plate': vehicle.vehicle_number or ''}
                    if vehicle else None),
        'position': {'lat': round(position[0], 5), 'lng': round(position[1], 5)} if position else None,
        # Where the car is heading, so the map can fit the car and its goal (17 Nov: one point zoomed
        # the map to street level). Rounded to ~110 m: the page already names the area, not the door.
        'target': _target(trip, status),
        # The road the car is on (18 Nov), trimmed 150 m short of each exact end; None without one.
        'route': _route(trip, status),
        'arrive_at': est['arrive_at'] if est else None,
        'eta_min': (est['drop_eta_min'] if est else None),
        'expires_at': expires_at(share),
    }

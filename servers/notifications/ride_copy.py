"""Ride lifecycle notification wording, held once.

Sentence case, and two Englishes chosen by the recipient's ACCOUNT country: US
accounts read US spelling ("canceled"), every other account reads Indian English
("cancelled"). The country comes from the account's phone number
(`base.countries.country_of_phone`), the same source the profile serializer uses.

Only the words change. Wire values, `type` keys and statuses are untouched.
"""
from base.countries import country_of_phone

# {c} is "canceled" or "cancelled"; {C} is the capitalised form.
_COPY = {
    'accepted': ('Ride accepted', None),
    'driver_accepted_push': ('Ride accepted', 'Your driver has accepted your ride.'),
    'driver_arrived': ('Driver arrived', 'Your driver has arrived at the pickup location.'),
    'started': ('Ride started', 'Your ride is now in progress.'),
    # Round 20 (owner): the free waiting minutes at pickup are over; the one rider-caused change.
    'waiting_charge_started': ('Waiting charge has started',
                               'Your driver has waited {free} min. Waiting now costs {rate}/min until your ride starts.'),
    'completed': ('Ride completed', 'Your ride has been completed. Final fare: {fare}'),
    'rider_canceled': ('Ride {c}', 'Your ride has been {c}.'),
    'auto_canceled': (
        'Ride {c}',
        'Your ride request was automatically {c} because no driver accepted in time. '
        'Please try again.'),
    'no_drivers_nearby': (
        'Ride {c}', 'Your ride request was {c}: no drivers were nearby. Please try again.'),
    'operator_canceled': ('Ride {c}', '{ref} was {c} by support.'),
    'driver_notified_in_app': ('Ride {c} by rider', 'Rider {c} {ref}.'),
    'driver_notified_push': ('Ride {c}', 'Rider {c} {ref}.'),
    'driver_canceled_rider': (
        'Driver {c} your trip',
        # Round 21: the trip ends here (nobody is re-dispatched), so never "finding another driver".
        'Your assigned driver {c} {ref}. Please book again if you still need a ride.'),
    'driver_canceled_frame': ('Driver {c}', 'Your driver {c} the trip.'),
    'new_request': ('New ride request', 'You have a new ride request.'),
}


def is_us(user):
    found = country_of_phone(getattr(user, 'phone_number', None))
    return bool(found and found.code == 'US')


def canceled_word(user):
    return 'canceled' if is_us(user) else 'cancelled'


def ride_copy(key, user, **fields):
    """(title, message) for `key`, in the recipient's English. `message` is None
    for keys that only carry a title."""
    title, message = _COPY[key]
    fields['c'] = canceled_word(user)
    return (
        title.format(**fields),
        message.format(**fields) if message is not None else None,
    )

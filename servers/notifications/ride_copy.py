"""Ride lifecycle notifications, worded in the recipient's language (`i18n_copy`).

Sentence case. In English, two Englishes chosen by the recipient's ACCOUNT country: US
accounts read US spelling ("canceled"), every other account reads Indian English
("cancelled"). The country comes from the account's phone number
(`base.countries.country_of_phone`), the same source the profile serializer uses.

Only the words change. Wire values, `type` keys and statuses are untouched.
"""
from base.countries import country_of_phone

from .i18n_copy import language_of, text

#: Keys that carry a title only.
_TITLE_ONLY = ('accepted',)


def is_us(user):
    found = country_of_phone(getattr(user, 'phone_number', None))
    return bool(found and found.code == 'US')


def canceled_word(user):
    return 'canceled' if is_us(user) else 'cancelled'


def ride_copy(key, user, **fields):
    """(title, message) for `key`, in the recipient's language. `message` is None
    for keys that only carry a title."""
    lang = language_of(user)
    fields['c'] = canceled_word(user)
    return (
        text(f'ride.{key}.title', lang, **fields),
        None if key in _TITLE_ONLY else text(f'ride.{key}.body', lang, **fields),
    )

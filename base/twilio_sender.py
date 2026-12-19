"""Which number SaaradhiGo may text from on Twilio (19 Dec).

The Twilio account is shared with another product that holds its own 10DLC number, so every send
names an explicit From, and that From must be a US number in an allowed area code (default 208,
Treasure Valley) and not on the blocked list. Plain Python: base/settings.py imports it for the
production boot guard. Messages never contain a number.
"""

import re

NOT_SET = 'Twilio from-number not set'
NOT_ALLOWED = 'Twilio from-number not allowed'

_US_E164 = re.compile(r'^\+1([2-9]\d{2})[2-9]\d{6}$')


def _digits(value):
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


def parse_list(raw):
    """An environment list split on commas, semicolons or whitespace (pasted lists vary)."""
    return [entry for entry in re.split(r'[,;\s]+', str(raw or '')) if entry]


def from_number_problem(number, allowed_area_codes, blocked_numbers):
    """'' when `number` may send, else NOT_SET or NOT_ALLOWED."""
    number = str(number or '').strip()
    if not number:
        return NOT_SET
    match = _US_E164.match(number)
    if not match or match.group(1) not in {str(code).strip() for code in allowed_area_codes}:
        return NOT_ALLOWED
    blocked = {_digits(entry) for entry in blocked_numbers}
    if any(len(entry) not in (10, 11) for entry in blocked):
        return NOT_ALLOWED  # a malformed blocked list fails closed
    # A blocked entry written without the leading 1 still matches.
    if _digits(number) in blocked or _digits(number)[1:] in blocked:
        return NOT_ALLOWED
    return ''

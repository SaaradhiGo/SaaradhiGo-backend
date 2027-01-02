"""The fare lines a rider is shown, built so they add up to the total to the paisa (12 Nov).

Trip 207's invoice read base 60.00 + distance and time 122.59 + GST 8.71 = 191.30 beside a total of
183.00: the lines were the fare's gross components (GST already inside them, India) with the GST
listed again as if it were added on top. One builder now serves the PDF, the email, the receipt
screen and the choose screen's "How this fare is worked out", so they cannot drift apart.

Inclusive tax (India): every line is stated BEFORE tax. The gross components (base, distance and
time, demand, minimum fare, rounding) are scaled by taxable / total, rounded to the minor unit, and
the last paisa or two of rounding goes on the largest line, so

    lines = taxable value,  taxable value + tax (included) = total.

Additive tax (the US): the components are already before tax; the tax and any flat fee are added.

Pure: amounts in, lines out. Nothing here changes what anyone is charged.
"""
from decimal import ROUND_HALF_UP, Decimal

from base.money import quantize, round_fare, whole_units

ZERO = Decimal('0.00')
#: Passed through or flat: outside the taxable value. `trip_extra`: tolls, airport fees, permits (26 Nov).
UNTAXED_CODES = ('rider_platform_fee', 'per_trip_fee', 'trip_extra')


def _d(value):
    return Decimal(str(value if value not in (None, '') else '0'))


def _minor(currency, target=None):
    """The smallest unit a line is stated in: 0.01 for USD, 1 for JPY, and 1 for INR when the taxable
    value is whole rupees (owner, 23 Nov: India money in whole rupees end to end). A receipt issued
    before that, whose tax carries paise, keeps paise lines so they still add up to it."""
    if whole_units(currency) and (target is None or Decimal(target) == Decimal(target).to_integral_value()):
        return Decimal(1)
    exponent = quantize(Decimal('1.5'), currency).as_tuple().exponent
    return Decimal(1).scaleb(exponent)


def _scale(lines, target, currency):
    """Scale gross `lines` so they sum exactly to `target`, each rounded to the minor unit."""
    gross = sum((amount for _, _, amount in lines), ZERO)
    if not lines:
        return []
    if gross == 0:
        out = [(code, label, ZERO) for code, label, _ in lines]
    else:
        unit = _minor(currency, target)
        out = [(code, label, (amount * target / gross).quantize(unit, rounding=ROUND_HALF_UP))
               for code, label, amount in lines]
    gap = target - sum((amount for _, _, amount in out), ZERO)
    if gap:
        i = max(range(len(out)), key=lambda k: abs(out[k][2]))
        code, label, amount = out[i]
        out[i] = (code, label, amount + gap)
    return out


def build(*, components, total, tax_amount, tax_mode, tax_percent, tax_label, currency, extras=()):
    """The lines for one fare.

    `components`  [(code, label, gross amount)] before any untaxed extras: base, distance and time,
                  demand, minimum fare, rounding. In an inclusive market they contain the tax.
    `extras`      [(code, label, amount[, note])] outside the tax: a flat regulatory fee (US), the rider
                  platform fee, or a trip extra collected on behalf of someone else (27 Nov: `note`
                  says whom; such lines carry `on_behalf`). Listed after the tax.
    Returns {'lines', 'taxable', 'tax': {...}, 'extras', 'total'} with string amounts, and
    sum(lines) == taxable, taxable + (tax if additive) + extras == total.
    """
    total = _d(total)
    tax = _d(tax_amount)
    extras = [(x[0], x[1], _d(x[2]), x[3] if len(x) > 3 else '') for x in extras if _d(x[2])]
    extras_sum = sum((x[2] for x in extras), ZERO)
    components = _fold_rounding([(c, l, _d(a)) for c, l, a in components])
    inclusive = (tax_mode or 'inclusive') != 'additive'
    taxable = total - extras_sum - tax
    # Inclusive: the gross components contain the tax, so this scales them down to before tax.
    # Additive: they are already before tax and sum to `taxable`, so this changes nothing.
    lines = _scale(components, taxable, currency)
    lines = [(c, l, a) for c, l, a in lines if a or c in ('base', 'distance_time')]
    return {
        'lines': [{'code': c, 'label': l, 'amount': str(a)} for c, l, a in lines],
        'taxable': str(taxable),
        'tax': {'label': tax_label or 'Tax', 'percent': _percent(tax_percent),
                'amount': str(tax), 'included': inclusive},
        'extras': [{'code': c, 'label': l, 'amount': str(a),
                    **({'note': n, 'on_behalf': True} if c == 'trip_extra' else {})} for c, l, a, n in extras],
        **({'on_behalf_title': 'Collected on behalf of others'} if any(x[0] == 'trip_extra' for x in extras)
           else {}),
        'total': str(total),
        'currency': currency,
    }


def _fold_rounding(components):
    """Rounding is never its own line (owner, 10 Dec: "put rounding inside the fare lines"): a
    `rounding` component is added to the largest other line, so the lines still sum to the same
    amount and the rider never reads "Rounding" or "Fare adjustment -1"."""
    rounding = sum((a for c, _, a in components if c == 'rounding'), ZERO)
    rest = [x for x in components if x[0] != 'rounding']
    if not rest:
        return components
    if rounding:
        i = max(range(len(rest)), key=lambda k: abs(rest[k][2]))
        code, label, amount = rest[i]
        rest[i] = (code, label, amount + rounding)
    return rest


def _rounding_tolerance(currency):
    """The most that rounding each line to the rider-facing unit can leave over: up to two whole
    rupees in India (base, metered and demand each rounded, then the total); under one unit elsewhere."""
    return Decimal(2) if whole_units(currency) else Decimal('0.99')


def _percent(value):
    p = _d(value).normalize()
    return format(p, 'f')


def from_quote(fare):
    """The lines for a fare quote (`quote_fare`'s dict): what the choose screen explains."""
    adjustments = fare.get('fare_adjustments') or []
    components = [
        ('base', 'Base fare', fare.get('base_fare')),
        ('distance_time', 'Distance and time', _d(fare.get('distance_fare')) + _d(fare.get('time_fare'))),
    ]
    extras = []
    for a in adjustments:
        code = a.get('code')
        if code == 'tax':
            continue
        if code in UNTAXED_CODES:
            extras.append((code, a.get('label') or code, a.get('amount'), _note(a) if code == 'trip_extra' else ''))
        else:
            components.append((code, a.get('label') or code, a.get('amount')))
    return build(components=components, total=fare.get('total_fare'), tax_amount=fare.get('tax_amount'),
                 tax_mode=fare.get('tax_mode'), tax_percent=fare.get('tax_percent'),
                 tax_label=fare.get('tax_label'), currency=fare.get('currency') or 'INR', extras=extras)


def per_trip_fee(fare_pricing, zone, currency):
    """The flat per-trip fee in this fare, or 0."""
    snap = getattr(fare_pricing, 'per_trip_fee_minor', None)
    if snap is not None:
        from base.money import from_minor
        return from_minor(snap, currency)
    return quantize(_d(getattr(zone, 'per_trip_fee', None) or 0), currency)


def from_receipt(trip, receipt, fare_pricing, tax_percent, tax_label):
    """The lines for an issued receipt: its own total and tax (never recomputed), decomposed from
    the trip's fare snapshot. Whatever the snapshot does not explain is named: under one minor unit
    of the rounding rule it is "Rounding", otherwise a minimum fare or an adjustment."""
    currency = getattr(receipt, 'currency', None) or 'INR'
    total = _d(receipt.total_fare)
    zone = getattr(trip, 'zone', None)
    tax_mode = getattr(zone, 'tax_mode', '') or 'inclusive'
    components = []
    extras = []
    if fare_pricing is not None and getattr(trip, 'end_rule', '') != 'platform_funded' and total:
        base = _d(fare_pricing.base_fare)
        metered = _d(fare_pricing.distance_fare) + _d(fare_pricing.time_fare)
        surge = _d(fare_pricing.surge_multiplier or 1)
        components = [('base', 'Base fare', base), ('distance_time', 'Distance and time', metered)]
        if surge != Decimal('1'):
            from servers.ride.receipts import _demand_line
            components.append(('surge', _demand_line(surge), round_fare((base + metered) * (surge - 1), currency)))
        fee_minor = getattr(fare_pricing, 'rider_platform_fee_minor', 0) or 0
        if fee_minor:
            from base.money import from_minor
            extras.append(('rider_platform_fee', 'Booking fee', from_minor(fee_minor, currency)))
        for line in (getattr(fare_pricing, 'trip_extras', None) or []):
            if line.get('who_pays') == 'rider' and line.get('amount_minor'):
                from base.money import from_minor
                extras.append(('trip_extra', line.get('label') or 'Trip charge',
                               from_minor(int(line['amount_minor']), currency), _note(line)))
        # 27 Nov (step 2): waiting the rider caused is part of the fare (the driver's earnings).
        waiting_minor = getattr(trip, 'waiting_minor', None) or 0
        if waiting_minor:
            from base.money import from_minor
            free = ((getattr(fare_pricing, 'waiting_terms', None) or {}).get('free_minutes'))
            minutes = getattr(trip, 'waiting_minutes', None) or 0
            label = f'Waiting ({minutes} min after {free} free)' if free is not None else f'Waiting ({minutes} min)'
            components.append(('waiting', label, from_minor(int(waiting_minor), currency)))
        # 14 Nov (US receipt): the city's flat per-trip fee is its own line, never left in the
        # residual (it read "Minimum fare adjustment"). The trip's snapshot when it has one, else
        # the zone's fee, which is what the quote added.
        trip_fee = per_trip_fee(fare_pricing, zone, currency)
        if trip_fee:
            extras.append(('per_trip_fee', getattr(zone, 'per_trip_fee_label', '') or 'Regulatory fee', trip_fee))
        gross = total - sum((_d(x[2]) for x in extras), ZERO)
        if tax_mode == 'additive':
            gross -= _d(receipt.gst_amount)
        residual = gross - sum((a for _, _, a in components), ZERO)
        if residual:
            # Within rounding: folded into the fare lines by `build`. Beyond it: a named line.
            small = abs(residual) <= _rounding_tolerance(currency)
            label = ('Rounding' if small
                     else 'Minimum fare adjustment' if residual > 0 else 'Fare adjustment')
            components.append(('rounding' if small else 'adjustment', label, residual))
    elif total:
        components = [('fare', 'Fare', total)]
    return build(components=components, total=total, tax_amount=receipt.gst_amount, tax_mode=tax_mode,
                 tax_percent=tax_percent, tax_label=tax_label, currency=currency, extras=extras)


def in_language(invoice, lang):
    """The invoice in `lang`: its title, line, extra and charge labels and on-behalf-of notes (round 22:
    labels too). Amounts and codes untouched; a label the catalogue does not know (a trip charge named
    in the console, e.g. "Airport fee (BOI)") stays as written."""
    from servers.notifications.i18n_copy import localize

    if not invoice or lang == 'en':
        return invoice

    def labelled(rows):
        return [{**x, 'label': localize(x.get('label'), lang),
                 **({'note': localize(x['note'], lang)} if x.get('note') else {})} for x in rows or []]

    out = {**invoice, 'title': localize(invoice.get('title'), lang),
           'lines': labelled(invoice.get('lines')), 'extras': labelled(invoice.get('extras'))}
    if invoice.get('charges'):
        out['charges'] = labelled(invoice['charges'])
    if 'on_behalf_title' in invoice:
        out['on_behalf_title'] = localize(invoice['on_behalf_title'], lang)
    return out


def _note(line):
    from servers.pricing.trip_charges import on_behalf_note

    return on_behalf_note(line)


def adds_up(invoice):
    """True when the lines sum to the taxable value and the taxable value, the tax (when added)
    and the extras sum to the total, exactly."""
    lines = sum((_d(x['amount']) for x in invoice['lines']), ZERO)
    extras = sum((_d(x['amount']) for x in invoice['extras']), ZERO)
    if invoice.get('taxable') is None:
        # A US receipt (14 Nov): Fare (+ sales tax) + Booking fee = total; total + tip = charged.
        tip = _d(invoice.get('tip') or 0)
        total = _d(invoice['total'])
        return (lines + _d(invoice['tax']['amount']) + extras == total
                and _d(invoice.get('total_charged', total)) == total + tip)
    taxable = _d(invoice['taxable'])
    tax = _d(invoice['tax']['amount'])
    return lines == taxable and taxable + tax + extras == _d(invoice['total'])

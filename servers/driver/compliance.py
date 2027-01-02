"""Which documents a driver must supply, in the country they drive in.

THE BLOCKER THIS REMOVES
------------------------
The operator console's KYC checklist hardcoded five Indian statutory documents and
required `all()` of them:

    rc        Registration Certificate
    insurance
    permit    commercial passenger permit
    fitness   Fitness Certificate
    puc       Pollution Under Control

Three of those have no US equivalent. A US driver cannot obtain a PUC certificate or
a commercial passenger permit, so `all(...)` could never be true, so
`all_vehicle_compliant` was permanently False, so **a US driver could never be
approved**. Not a bad error message — no possible path to approval.

So the required set comes from the country, and compliance means "has everything
their country requires", not "has everything India requires".

HOW A DRIVER'S COUNTRY IS DETERMINED
------------------------------------
From their phone number's country code.

That is deliberate and it is the only signal available at onboarding: a driver being
reviewed for approval has no trips yet, so there is no zone to infer from. The phone
number is E.164 and was normalised at signup against the supported-country registry,
which means it is a reliable discriminator rather than a guess.

A number from a country we do not serve falls back to the deployment default. That is
logged, because it means somebody is being reviewed against the wrong checklist.

WHERE THE DOCUMENTS ARE STORED
------------------------------
`registration` maps onto the existing `rc_doc` column -- India's Registration
Certificate and the US vehicle registration are the same document under two names --
and `inspection` has its own `inspection_doc` column, added for the US safety
inspection.

`unrecordable_documents()` below still exists and still counts an unrecordable
document as NOT compliant. It is empty today, and it is the mechanism that keeps the
next country's new document type from being silently treated as satisfied instead of
blocking approval visibly.
"""

import logging

from base.countries import country_of_phone, get_country

logger = logging.getLogger(__name__)

# How a country's abstract document key maps onto the columns that exist on
# `Vehicle` today. A key absent from here has no column yet.
#
# `registration` and `rc` are the same document under two names -- India's
# Registration Certificate is the US vehicle registration -- so they share a
# column rather than duplicating it.
VEHICLE_DOCUMENT_COLUMNS = {
    'rc': 'rc_doc',
    'registration': 'rc_doc',
    'insurance': 'insurance_doc',
    'permit': 'permit_doc',
    'fitness': 'fitness_doc',
    'puc': 'puc_doc',
    'inspection': 'inspection_doc',
}

DRIVER_DOCUMENT_COLUMNS = {
    'license_front': 'license_doc',
    'license_back': 'license_doc_back',
    # MVAG 2025 (9 Nov): OPTIONAL for approval; the market's driver-records gate (driver.records)
    # decides whether they keep a driver offline.
    'health_insurance': 'health_insurance_doc',
    'term_insurance': 'term_insurance_doc',
    'induction_training': 'induction_training_certificate',
}
#: Driver documents a driver may upload and a reviewer checks, but approval never waits for.
OPTIONAL_DRIVER_DOCUMENTS = ('health_insurance', 'term_insurance', 'induction_training')

# Human labels for the console, so the checklist does not show raw keys.
DOCUMENT_LABELS = {
    'rc': 'Registration Certificate',
    'registration': 'Vehicle registration',
    'insurance': 'Insurance',
    'permit': 'Commercial permit',
    'fitness': 'Fitness certificate',
    'puc': 'Pollution Under Control',
    'inspection': 'Safety inspection',
    'license_front': 'Licence (front)',
    'license_back': 'Licence (back)',
    'health_insurance': 'Health insurance',
    'term_insurance': 'Term insurance',
    'induction_training': 'Induction training certificate',
}


# One line of operator-facing explanation per document, for the console
# checklist. Separate from DOCUMENT_LABELS because the label is a name and this
# is the "what is this and why do we want it" an operator reads.
DOCUMENT_DESCRIPTIONS = {
    'rc': 'Vehicle ownership and registration document issued by the RTO.',
    'registration': 'State vehicle registration showing current ownership.',
    'insurance': 'Valid commercial motor insurance for the vehicle.',
    'permit': 'Commercial passenger permit for the operating region.',
    'fitness': 'Fitness certificate confirming the vehicle is roadworthy.',
    'puc': 'Valid Pollution Under Control certificate.',
    'inspection': 'Periodic safety inspection certificate.',
    'license_front': 'Government-issued driving licence, front.',
    'license_back': 'Government-issued driving licence, reverse.',
    'health_insurance': 'Your health insurance policy (MVAG 2025).',
    'term_insurance': 'Your term life insurance policy (MVAG 2025).',
    'induction_training': 'The certificate from your induction training (MVAG 2025).',
}


def document_label(key):
    return DOCUMENT_LABELS.get(key, key)


def document_description(key):
    return DOCUMENT_DESCRIPTIONS.get(key, '')


def driver_country_code(driver):
    """The country whose rules this driver is reviewed against, or None when it cannot be told.

    The home city's country first (module 15: a driver is placed by the city they work in), then
    the country of their E.164 phone number. NO LONGER INDIA BY DEFAULT: a driver with neither
    gets None, which the console shows as "unknown country". The document checklist for such a
    driver still falls back to the registry default (`get_country(None)`), so they are never
    asked for FEWER documents than a known driver, and the warning below says so.
    """
    home = getattr(driver, 'home_city', None)
    country = getattr(home, 'country', None) if home is not None else None
    if country is not None:
        return country.code
    user = getattr(driver, 'user_id', None)
    phone = getattr(user, 'phone_number', None)
    country = country_of_phone(phone)
    if country is not None:
        return country.code
    logger.warning(
        'driver %s has no home city and a phone number in no supported country: their country '
        'is unknown. Their document checklist falls back to the registry default until a city '
        'is assigned.', getattr(driver, 'pk', None))
    return None


def required_vehicle_documents(driver):
    """Document keys this driver's vehicle must have, for their country, less those their market's
    requirement row explicitly switches off (round 22: Idaho asks no state safety inspection, so the
    setup never offered the upload while approval still demanded it, and no Boise driver could be
    approved). A document no row names stays required."""
    off = _switched_off_by_market(driver)
    return tuple(k for k in get_country(driver_country_code(driver)).vehicle_documents if k not in off)


def _switched_off_by_market(driver):
    try:
        from .requirements import OFF, for_driver

        items = for_driver(driver)['items']
    except Exception:  # noqa: BLE001 - never loosen the check on an error: keep every document
        logger.exception('market requirements unreadable driver=%s', getattr(driver, 'pk', None))
        return set()
    return {key for key, item in items.items()
            if key in MARKET_WAIVABLE and item.get('source') and item.get('need') == OFF}


#: The only country documents a market row may switch off (review of #478): a state safety inspection
#: is a state's choice; registration, insurance and India's permit, fitness and PUC are a legal floor.
MARKET_WAIVABLE = frozenset({'inspection'})


def required_driver_documents(driver):
    """Document keys this driver personally must have, for their country."""
    return tuple(get_country(driver_country_code(driver)).driver_documents)


def _has(obj, column):
    """Is a FileField actually populated?

    Mirrors the console's own `has_document`: a FileField is falsy when empty but
    truthy as an object even with a blank name, so `.name` is what matters.
    """
    if not column:
        return False
    field = getattr(obj, column, None)
    return bool(field and getattr(field, 'name', ''))


def evaluate_vehicle(vehicle, driver):
    """Per-document status for one vehicle, against its driver's country.

    Returns a dict of `key -> {'label', 'required', 'present', 'applicable'}`.

    `applicable=False` means the document has no column on this model yet, so it
    is reported as outstanding-but-unrecordable rather than silently passing.
    Pretending an unrecordable document is satisfied is how an unverified driver
    gets approved.
    """
    out = {}
    for key in required_vehicle_documents(driver):
        column = VEHICLE_DOCUMENT_COLUMNS.get(key)
        out[key] = {
            'label': DOCUMENT_LABELS.get(key, key),
            'required': True,
            'applicable': column is not None,
            'present': _has(vehicle, column) if column else False,
        }
    return out


def evaluate_driver(driver):
    """Per-document status for the driver themselves: the required ones, then the optional MVAG
    2025 records in a market that has driver-records values (`required: False`)."""
    out = {}
    for key in required_driver_documents(driver):
        column = DRIVER_DOCUMENT_COLUMNS.get(key)
        out[key] = {
            'label': DOCUMENT_LABELS.get(key, key),
            'required': True,
            'applicable': column is not None,
            'present': _has(driver, column) if column else False,
        }
    if _records_market(driver):
        for key in OPTIONAL_DRIVER_DOCUMENTS:
            column = DRIVER_DOCUMENT_COLUMNS[key]
            out.setdefault(key, {'label': DOCUMENT_LABELS[key], 'required': False, 'applicable': True,
                                 'present': _has(driver, column)})
    return out


def _records_market(driver):
    try:
        from servers.pricing.regulation_models import MarketRegulation

        return MarketRegulation.objects.filter(country=driver_country_code(driver)).filter(
            health_insurance_min_sum__isnull=False).exists()
    except Exception:  # noqa: BLE001
        return False


def vehicle_is_compliant(vehicle, driver):
    """Does this vehicle have everything its driver's country requires?

    A required document with no column to store it in counts as NOT compliant.
    The alternative -- treating unrecordable as satisfied -- would approve a US
    driver whose safety inspection nobody ever saw.
    """
    checks = evaluate_vehicle(vehicle, driver)
    return bool(checks) and all(
        c['present'] and c['applicable'] for c in checks.values()
    )


def driver_is_compliant(driver):
    checks = {k: c for k, c in evaluate_driver(driver).items() if c['required']}
    return bool(checks) and all(
        c['present'] and c['applicable'] for c in checks.values()
    )


def missing_documents(vehicle, driver):
    """Keys that are required and not satisfied. For an operator-facing message."""
    missing = [k for k, c in evaluate_vehicle(vehicle, driver).items()
               if not (c['present'] and c['applicable'])]
    missing += [k for k, c in evaluate_driver(driver).items()
                if c['required'] and not (c['present'] and c['applicable'])]
    return missing


def unrecordable_documents(driver):
    """Required documents this country needs that have nowhere to be stored.

    Surfaced in the console so the gap is visible to an operator rather than
    being an unexplained permanent block. Today this is the US safety
    inspection.
    """
    return tuple(
        key for key in required_vehicle_documents(driver)
        if VEHICLE_DOCUMENT_COLUMNS.get(key) is None
    )


def registrable_vehicle_types(driver):
    """The classes a driver may register a car as: those with a fare in force in their home city
    (22 Dec, owner: a Boise driver must not be offered 'sedan', priced only in another US city),
    else in their country when the city has no fare or is unknown.

    Round 5 (22 Dec): the add-vehicle form listed every class the platform knows, so a Hyderabad
    driver was offered `standard`/`xl` (Boise classes) and `bike`/`mini` (no fare anywhere), and a
    car registered as one of those could never be booked. A driver whose country is unknown, or a
    country with no fare yet, still gets the whole catalogue so registration is never blocked.
    Ordered by id, the same order the catalogue always used.
    """
    from django.db.models import Q
    from django.utils import timezone

    from servers.pricing.models import RateCard
    from .models import VehicleType

    catalogue = VehicleType.objects.order_by('id')
    country = driver_country_code(driver)
    if not country:
        return list(catalogue)
    now = timezone.now()
    priced = (RateCard.objects
              .filter(is_active=True, zone__is_active=True, zone__country=country,
                      effective_from__lte=now)
              .filter(Q(effective_to__isnull=True) | Q(effective_to__gt=now)))
    city = getattr(driver, 'home_city', None)
    if city is not None:
        in_city = list(catalogue.filter(id__in=priced.filter(
            Q(zone__geo_node=city) | Q(zone__code=city.code)).values_list('vehicle_type_id', flat=True)))
        if in_city:
            return in_city
    in_market = list(catalogue.filter(id__in=priced.values_list('vehicle_type_id', flat=True)))
    return in_market or list(catalogue)

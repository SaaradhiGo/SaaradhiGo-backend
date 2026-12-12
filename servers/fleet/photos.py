"""Handover and damage photos (FLEET-MODEL.md §1.7).

Stored like driver documents: the deployment's private bucket (India's in Mumbai, the US's in
Oregon), opened only through a short-lived signed URL minted on demand. URLs are never logged.
"""
import logging
from datetime import timedelta

from django.utils import timezone

from base.media import resolve_file_input

from .models import HandoverPhoto
from .rules import FleetRefusal

logger = logging.getLogger(__name__)

UPLOAD_KIND = 'fleet_photo'
SIDES = ('front', 'back', 'left', 'right', 'interior', 'dashboard')
DEFAULT_MONTHS = 24


def save_photos(request, handover, damage):
    """Store the photos sent with a handover: `photo_<side>` and `damage_<ref>`, each a file or a
    presigned `fleet_photo` key. Returns how many were stored."""
    if request is None:
        return 0
    wanted = [(f'photo_{side}', side, '') for side in SIDES]
    wanted += [(f"damage_{item['ref']}", 'damage', item['ref']) for item in damage]
    stored = 0
    for field, kind, ref in wanted:
        provided, value, error = resolve_file_input(request, field, kind=UPLOAD_KIND)
        if error:
            raise FleetRefusal('INVALID_PHOTO', 'A photo could not be read. Take it again.', 400, field)
        if provided and value:
            photo = HandoverPhoto(handover=handover, kind=kind, damage_ref=ref, file=value)
            if not isinstance(value, str):
                photo.full_clean(exclude=['handover'])
            photo.save()
            stored += 1
    return stored


def may_view(user, photo):
    """Fleet staff (`fleet.read` at the owner's place) and that fleet owner's own users only."""
    from .access import may

    owner = photo.handover.shift.vehicle.fleet_owner
    if may(user, 'fleet.read', owner):
        return True
    return owner.members.filter(user=user, is_active=True).exists()


def signed_url(photo):
    from servers.driver.document_access import signed_url as sign, url_ttl

    return sign(photo.file), url_ttl()


def retention_months(country):
    from .models import FleetPhotoRetention

    row = FleetPhotoRetention.objects.filter(country=(country or '').upper()).first()
    return row.months if row else DEFAULT_MONTHS


def purge_expired(now=None):
    """Delete photos past their country's retention: the file, then the row. A photo on `hold`
    (open accident, fine or dispute) stays. The handover's numbers are never touched."""
    now = now or timezone.now()
    removed = kept = failed = 0
    by_country = {}
    rows = (HandoverPhoto.objects.select_related('handover__shift__vehicle__fleet_owner')
            .filter(created_at__lt=now - timedelta(days=30)).order_by('id'))
    for photo in rows.iterator():
        country = photo.handover.shift.vehicle.fleet_owner.country
        months = by_country.setdefault(country, retention_months(country))
        if photo.created_at >= now - timedelta(days=round(months * 30.44)):
            continue
        if photo.hold:
            kept += 1
            continue
        try:
            if photo.file:
                photo.file.delete(save=False)
        except Exception:  # noqa: BLE001 - keep the row so the next run retries the file
            logger.exception('fleet_photo_delete_failed photo=%s', photo.id)
            failed += 1
            continue
        photo.delete()
        removed += 1
    logger.info('fleet_photo_retention removed=%s kept_on_hold=%s failed=%s', removed, kept, failed)
    return {'removed': removed, 'kept_on_hold': kept, 'failed': failed}

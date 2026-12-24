"""Profile photos move from the public bucket to the private one (round 14, review of #448).

Since #448 every photo is served through the signed-in API, but `User.avatar` and
`Driver.photo_pending` still lived in the public media bucket, readable by anyone holding the key.
Both columns now use the private document storage; this moves the objects already stored.

For each stored name: copy it to the private store under the SAME key (so the database row needs no
change), check it is there, then delete the public copy. Idempotent: a name already in the private
store only has its public copy removed. A failure is counted and logged per object and never stops
the run (a migration must not block a deploy); re-run with `manage.py move_photos_private`.
"""

import logging

from django.core.files.base import ContentFile

logger = logging.getLogger(__name__)

#: (app label, model, column) of every profile photo column.
COLUMNS = (('auth_user', 'CustomUser', 'avatar'), ('driver', 'Driver', 'photo_pending'))


def stored_names(get_model):
    """Every non-empty stored name in the photo columns; `get_model(app, model)`."""
    names = []
    for app, model, column in COLUMNS:
        rows = (get_model(app, model).objects.exclude(**{f'{column}__isnull': True})
                .exclude(**{column: ''}).values_list(column, flat=True))
        names.extend(str(n) for n in rows if n)
    return sorted(set(names))


def _exists(storage, name):
    try:
        return storage.exists(name)
    except Exception:  # noqa: BLE001 - a store may deny HeadObject (base/storage_backends.py)
        return False


def move_to_private(names, public, private):
    """Move each name from `public` to `private`. Returns counts; never raises for one object."""
    counts = {'moved': 0, 'already_private': 0, 'missing': 0, 'failed': 0}
    for name in names:
        try:
            if _exists(private, name):
                counts['already_private'] += 1
                if _exists(public, name):
                    public.delete(name)
                continue
            if not _exists(public, name):
                counts['missing'] += 1
                logger.warning('photo %s is in neither store', name[:24])
                continue
            with public.open(name, 'rb') as fh:
                data = fh.read()
            saved = private.save(name, ContentFile(data))
            if saved != name or not _exists(private, name):
                raise RuntimeError(f'private copy of {name[:24]} not found under the same key')
            public.delete(name)
            counts['moved'] += 1
        except Exception:  # noqa: BLE001
            counts['failed'] += 1
            logger.exception('photo %s not moved to private storage', name[:24])
    return counts


def run(get_model):
    from base.storage_backends import private_document_storage, public_media_storage

    names = stored_names(get_model)
    if not names:
        return {'moved': 0, 'already_private': 0, 'missing': 0, 'failed': 0}
    counts = move_to_private(names, public_media_storage(), private_document_storage())
    logger.info('profile photos to private storage: %s', counts)
    return counts

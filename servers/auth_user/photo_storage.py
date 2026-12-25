"""Profile photos move from the public bucket to the private one (round 14, review of #448).

Since #448 every photo is served through the signed-in API, but `User.avatar` and
`Driver.photo_pending` still lived in the public media bucket, readable by anyone holding the key.
Both columns now use the private document storage; this moves the objects already stored.

For each stored name: copy it to the private store under the SAME key (so the database row needs no
change), check it is there, then delete the public copy. Idempotent: a name already in the private
store only has its public copy removed. A failure is counted and logged per object and never stops
the run (a migration must not block a deploy); re-run with `manage.py move_photos_private`.

SAME BUCKET, NO MOVE (review of round 14): `PrivateDocumentStorage` uses its own bucket only when
`AWS_S3_PRIVATE_BUCKET_NAME` is set. Without it both storages are the same bucket, so the "public
copy" IS the private copy, and deleting it would delete the only file. When both stores resolve to
the same place nothing is copied or deleted: the run is skipped and counted `skipped_same_bucket`.

Round 15 adds the five vehicle photo columns (VEHICLE_COLUMNS, migration driver/0062).
"""

import logging

from django.core.files.base import ContentFile

logger = logging.getLogger(__name__)

#: (app label, model, column) of every profile photo column.
COLUMNS = (('auth_user', 'CustomUser', 'avatar'), ('driver', 'Driver', 'photo_pending'))
#: Round 15: the vehicle photo columns (`vehicle_pic` is the front).
VEHICLE_COLUMNS = tuple(('driver', 'Vehicle', c) for c in
                        ('vehicle_pic', 'photo_back', 'photo_left', 'photo_right', 'photo_interior'))
ALL_COLUMNS = COLUMNS + VEHICLE_COLUMNS


def stored_names(get_model, columns=COLUMNS):
    """Every non-empty stored name in `columns`; `get_model(app, model)`."""
    names = []
    for app, model, column in columns:
        rows = (get_model(app, model).objects.exclude(**{f'{column}__isnull': True})
                .exclude(**{column: ''}).values_list(column, flat=True))
        names.extend(str(n) for n in rows if n)
    return sorted(set(names))


def _exists(storage, name):
    try:
        return storage.exists(name)
    except Exception:  # noqa: BLE001 - a store may deny HeadObject (base/storage_backends.py)
        return False


def _place(storage):
    """Where a store keeps its objects: bucket, endpoint and key prefix for S3, the folder for the
    file system."""
    bucket = getattr(storage, 'bucket_name', None)
    if bucket is not None:
        return ('s3', bucket, getattr(storage, 'endpoint_url', None) or '', getattr(storage, 'location', '') or '')
    location = getattr(storage, 'location', None)
    if location is not None:
        import os

        return ('fs', os.path.normcase(os.path.abspath(str(location))))
    return ('object', id(storage))


def _size(storage, name):
    try:
        return storage.size(name)
    except Exception:  # noqa: BLE001 - unknown size never confirms a copy
        return None


def _confirmed(private, public, name):
    """The private copy exists under the same key with the public copy's size (owner, 25 Dec:
    never delete a photo unless the private copy is confirmed)."""
    size = _size(private, name)
    return size is not None and size == _size(public, name)


def same_place(public, private):
    """Whether both stores are the same bucket (or folder): then there is nothing to move."""
    return public is private or _place(public) == _place(private)


def empty_counts():
    return {'moved': 0, 'already_private': 0, 'missing': 0, 'failed': 0}


def move_to_private(names, public, private):
    """Move each name from `public` to `private`. Returns counts; never raises for one object.

    Never deletes anything when both stores are the same place (module docstring): the whole run is
    skipped and counted `skipped_same_bucket`."""
    counts = empty_counts()
    if same_place(public, private):
        counts['skipped_same_bucket'] = len(names)
        logger.warning('photo move skipped: public and private storage are the same bucket')
        return counts
    for name in names:
        try:
            if _exists(private, name):
                if _exists(public, name):
                    if not _confirmed(private, public, name):
                        raise RuntimeError(f'private copy of {name[:24]} differs from the public one')
                    public.delete(name)
                counts['already_private'] += 1
                continue
            if not _exists(public, name):
                counts['missing'] += 1
                logger.warning('photo %s is in neither store', name[:24])
                continue
            with public.open(name, 'rb') as fh:
                data = fh.read()
            saved = private.save(name, ContentFile(data))
            if saved != name or _size(private, name) != len(data):
                raise RuntimeError(f'private copy of {name[:24]} not confirmed under the same key')
            public.delete(name)
            counts['moved'] += 1
        except Exception:  # noqa: BLE001
            counts['failed'] += 1
            logger.exception('photo %s not moved to private storage', name[:24])
    return counts


def run(get_model, columns=COLUMNS, *, back=False):
    """Move the stored files of `columns` to private storage (`back=True`: to public, for a
    migration's reverse). Same keys, so no row changes."""
    from base.storage_backends import private_document_storage, public_media_storage

    names = stored_names(get_model, columns)
    if not names:
        return empty_counts()
    public, private = public_media_storage(), private_document_storage()
    counts = move_to_private(names, private, public) if back else move_to_private(names, public, private)
    logger.info('photos to %s storage: %s', 'public' if back else 'private', counts)
    return counts


def delete_public_leftover(name):
    """Best effort: remove a public copy of `name` left behind (account erasure). Never raises;
    does nothing when both stores are the same bucket, where that copy is the only one."""
    if not name:
        return False
    try:
        from base.storage_backends import private_document_storage, public_media_storage

        public = public_media_storage()
        if same_place(public, private_document_storage()) or not _exists(public, name):
            return False
        public.delete(name)
        return True
    except Exception:  # noqa: BLE001 - erasure goes on; the private copy is removed separately
        logger.exception('public leftover of %s not removed', name[:24])
        return False

# Round 14 (24 Dec): profile photos move to the private bucket (review of #448).

import base.media
import base.storage_backends
from django.db import migrations, models


def move_photos(apps, schema_editor):
    """Copy every stored avatar and pending photo to private storage, then delete the public copy.
    Same keys, so no row changes; idempotent; a failure is logged and counted, never raised
    (re-run with `manage.py move_photos_private`). See servers/auth_user/photo_storage.py."""
    from servers.auth_user.photo_storage import run

    counts = run(apps.get_model)
    print(f'\n  profile photos to private storage: {counts}')


def move_photos_back(apps, schema_editor):
    """Reverse (review of round 14): copy the photos back to public storage, so a rollback of the
    AlterFields does not leave rows pointing at a store that no longer holds the file."""
    from servers.auth_user.photo_storage import run

    counts = run(apps.get_model, back=True)
    print(f'\n  profile photos back to public storage: {counts}')


class Migration(migrations.Migration):
    # Object-store copies are not transactional; one slow copy must not hold a DB transaction open.
    atomic = False

    dependencies = [
        ('driver', '0060_telangana_decisions'),
        ('auth_user', '0016_photos_private_storage'),
    ]

    operations = [
        migrations.AlterField(
            model_name='driver',
            name='photo_pending',
            field=models.FileField(blank=True, max_length=512, null=True, storage=base.storage_backends.private_document_storage, upload_to=base.media.PrefixedUUIDPath('driver_photos'), validators=[base.media.validate_image_file, base.media.validate_file_size]),
        ),
        migrations.RunPython(move_photos, move_photos_back, elidable=True),
    ]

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


class Migration(migrations.Migration):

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
        migrations.RunPython(move_photos, migrations.RunPython.noop, elidable=True),
    ]

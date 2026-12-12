"""Fleet model §1.6 step 2: an existing car's approval_status mirrors its driver's.

The one data change of the fleet migration. Driver-owned cars still gate on the driver's
approval, so nothing reads this for them yet; fleet cars are approved per vehicle.
"""
from django.db import migrations


def copy_from_driver(apps, schema_editor):
    Vehicle = apps.get_model('driver', 'Vehicle')
    Vehicle.objects.filter(owner_kind='driver', driver_id__approved=True).update(approval_status='approved')
    Vehicle.objects.filter(owner_kind='driver', driver_id__approved=False,
                           driver_id__doc_status='rejected').update(approval_status='rejected')


class Migration(migrations.Migration):

    dependencies = [
        ('driver', '0057_vehicle_fleet_owner'),
    ]

    operations = [
        migrations.RunPython(copy_from_driver, migrations.RunPython.noop),
    ]

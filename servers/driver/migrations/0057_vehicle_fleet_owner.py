# Fleet model §1.6 steps 2-3 (11 Dec): new Vehicle columns, the PROTECT FK and the owner check.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('driver', '0056_vehicle_fleet_columns'),
        ('fleet', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='vehicle',
            name='fleet_owner',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='vehicles', to='fleet.fleetowner'),
        ),
        migrations.AddField(
            model_name='vehicle',
            name='fuel_type',
            field=models.CharField(blank=True, choices=[('petrol', 'Petrol'), ('diesel', 'Diesel'), ('cng', 'CNG'), ('electric', 'Electric')], max_length=10, null=True),
        ),
        migrations.AddField(
            model_name='vehicle',
            name='owner_kind',
            field=models.CharField(choices=[('driver', 'Driver'), ('fleet', 'Fleet')], default='driver', max_length=10),
        ),
        migrations.AddField(
            model_name='vehicle',
            name='rated_range_km',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='vehicle',
            name='driver_id',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='driver.driver'),
        ),
        migrations.AddConstraint(
            model_name='vehicle',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('driver_id__isnull', False), ('fleet_owner__isnull', True), ('owner_kind', 'driver')), models.Q(('driver_id__isnull', True), ('fleet_owner__isnull', False), ('owner_kind', 'fleet')), _connector='OR'), name='vehicle_one_owner'),
        ),
    ]

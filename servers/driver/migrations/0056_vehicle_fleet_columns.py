# Fleet model §1.6 step 2 (11 Dec): new Vehicle columns.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('driver', '0055_toll_claim'),
    ]

    operations = [
        migrations.AddField(
            model_name='vehicle',
            name='approval_status',
            field=models.CharField(choices=[('pending', 'Pending'), ('approved', 'Approved'), ('rejected', 'Rejected'), ('suspended', 'Suspended')], default='pending', max_length=10),
        ),
        migrations.AddField(
            model_name='vehicle',
            name='battery_kwh',
            field=models.DecimalField(blank=True, decimal_places=1, max_digits=6, null=True),
        ),
    ]

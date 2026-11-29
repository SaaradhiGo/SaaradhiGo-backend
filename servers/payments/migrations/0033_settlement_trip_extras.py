# Step 3 (29 Nov): trip extras paid back to the driver and remitted by the platform. Additive.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0032_card_hold_and_tips'),
    ]

    operations = [
        migrations.AddField(
            model_name='tripsettlement',
            name='extras_paid_back_minor',
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='tripsettlement',
            name='extras_remit_minor',
            field=models.BigIntegerField(blank=True, null=True),
        ),
    ]

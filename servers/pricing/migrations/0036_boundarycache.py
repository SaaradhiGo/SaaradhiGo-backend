# Round 18: boundaries fetched from OpenStreetMap / US Census, cached.

import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('pricing', '0035_marketregulation_fleet_enabled'),
    ]

    operations = [
        migrations.CreateModel(
            name='BoundaryCache',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('ref', models.CharField(max_length=40, unique=True)),
                ('name', models.CharField(max_length=160)),
                ('source', models.CharField(max_length=8)),
                ('credit', models.CharField(max_length=80)),
                ('geometry', models.JSONField(blank=True, null=True)),
                ('centre_lat', models.FloatField()),
                ('centre_lng', models.FloatField()),
                ('category', models.JSONField(blank=True, default=list)),
                ('fetched_at', models.DateTimeField(default=django.utils.timezone.now)),
            ],
            options={'ordering': ['ref']},
        ),
    ]

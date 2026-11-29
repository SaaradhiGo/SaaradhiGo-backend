# Step 3 (29 Nov): a driver's toll claim. Additive: one new table.
import base.media
import base.storage_backends
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('driver', '0054_kyc_reviewer'),
        ('ride', '0043_trip_waiting'),
        ('rider', '0023_rider_public_ref'),
        ('approvals', '0006_request_returned'),
    ]

    operations = [
        migrations.CreateModel(
            name='TollClaim',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('amount_minor', models.BigIntegerField()),
                ('currency', models.CharField(max_length=3)),
                ('plaza', models.CharField(max_length=120)),
                ('note', models.CharField(blank=True, default='', max_length=500)),
                ('receipt', models.FileField(max_length=512, storage=base.storage_backends.private_document_storage,
                                             upload_to=base.media.PrefixedUUIDPath('toll_receipts'),
                                             validators=[base.media.validate_document_file, base.media.validate_file_size])),
                ('status', models.CharField(choices=[('submitted', 'Submitted'), ('sent_for_approval', 'Sent for approval'),
                                                     ('paid', 'Paid back'), ('rejected', 'Not paid')],
                                            db_index=True, default='submitted', max_length=20)),
                ('decision_reason', models.CharField(blank=True, default='', max_length=500)),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('decided_at', models.DateTimeField(blank=True, null=True)),
                ('approval_request', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                       related_name='+', to='approvals.approvalrequest')),
                ('driver', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='toll_claims',
                                             to='driver.driver')),
                ('trip', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='toll_claims',
                                           to='ride.trip')),
                ('wallet_transaction', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                                         related_name='+', to='rider.wallettransaction')),
            ],
            options={'indexes': [models.Index(fields=['status', '-created_at'], name='tollclaim_queue_idx')]},
        ),
    ]

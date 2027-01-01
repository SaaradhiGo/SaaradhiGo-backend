from django.db import migrations, models


class Migration(migrations.Migration):
    """Round 22: a second charge for waiting above the card hold. Every existing row is a fare
    payment; the one-completed-payment rule becomes one per trip and purpose."""

    dependencies = [
        ('payments', '0034_saved_card'),
    ]

    operations = [
        migrations.AddField(
            model_name='payment',
            name='purpose',
            field=models.CharField(choices=[('fare', 'Fare'), ('remainder', 'Remainder above the card hold')],
                                   default='fare', max_length=16),
        ),
        migrations.RemoveConstraint(
            model_name='payment',
            name='one_completed_payment_per_trip',
        ),
        migrations.AddConstraint(
            model_name='payment',
            constraint=models.UniqueConstraint(condition=models.Q(('status', 'completed')),
                                               fields=('trip_id', 'purpose'),
                                               name='one_completed_payment_per_trip_purpose'),
        ),
    ]

"""12 Dec: India commission SMS cut to two variables for DLT. ADDITIVE: a new draft version, old rows kept."""
from django.db import migrations
from django.db.models import Max

REASON = 'Seed (migration): India commission SMS in two variables for DLT (TRAI 16 Feb 2023).'
OLD_BODY = ('SaaradhiGo: from {effective_date} the driver fee for {scope} changes from '
            '{old_rate} to {new_rate}. Contact driver support in the app for details.')


def forward(apps, schema_editor):
    from servers.notifications import seed_data

    Template = apps.get_model('notifications', 'NotificationTemplate')
    Registration = apps.get_model('notifications', 'TemplateRegistration')
    copy = seed_data.COPY[(seed_data.COMMISSION, 'sms')]
    rows = Template.objects.filter(key=seed_data.COMMISSION, channel='sms', country='IN', locale='en')
    latest = rows.order_by('-version').first()
    if latest is None or latest.body != OLD_BODY or latest.status != 'draft':
        return                                  # unseeded, or already edited by a person: leave it
    version = (rows.aggregate(v=Max('version'))['v'] or 0) + 1
    new = Template.objects.create(
        key=latest.key, channel='sms', country='IN', geo_node_id=latest.geo_node_id, locale='en',
        category=latest.category, subject='', title='', body=copy['body'], variables=copy['variables'],
        personal_variables=[], sample_values=copy['sample'], version=version, status='draft',
        reason=REASON, created_by_label='system:migration')
    Registration.objects.create(template=new, provider='msg91',
                                registered_text=seed_data.dlt_text(copy['body']))


class Migration(migrations.Migration):

    dependencies = [('notifications', '0004_daily_report_template')]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]

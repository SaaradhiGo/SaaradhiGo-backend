"""QA only: send ONE plain delivery-test email to the grievance officer mailbox, from the QA sender.
The recipient is fixed in code, never an argument. Prints the SES message id only."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

GRIEVANCE_ADDRESS = 'grievanceofficer@saaradhigo.com'  # public
SUBJECT = 'SaaradhiGo test: grievance officer mailbox'
BODY = ('This is a delivery test of the SaaradhiGo grievance officer mailbox.\n'
        'No action is needed; it was sent once by our QA environment.\n')


class Command(BaseCommand):
    help = 'QA: send one delivery-test email to the grievance officer mailbox.'

    def handle(self, *args, **options):
        if settings.ENVIRONMENT != 'qa' or settings.IS_PRODUCTION:
            raise CommandError('QA only')
        if not (settings.SES_FROM_EMAIL and settings.SES_AWS_REGION):
            raise CommandError('SES is not configured on this server')
        from integrations.email.ses import ses_client

        kwargs = {
            'FromEmailAddress': settings.SES_FROM_EMAIL,
            'Destination': {'ToAddresses': [GRIEVANCE_ADDRESS]},
            'Content': {'Simple': {'Subject': {'Data': SUBJECT, 'Charset': 'UTF-8'},
                                   'Body': {'Text': {'Data': BODY, 'Charset': 'UTF-8'}}}},
        }
        if settings.SES_CONFIGURATION_SET:
            kwargs['ConfigurationSetName'] = settings.SES_CONFIGURATION_SET
        res = ses_client().send_email(**kwargs)
        self.stdout.write(f'qa_grievance_mail_test: message_id={res["MessageId"]}')

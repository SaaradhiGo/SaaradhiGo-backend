"""The Django email backend over SES (12 Dec): raw MIME with both parts, the configuration set,
the server's role when no keys are set, and failures raised unless fail_silently."""
from unittest import mock

import pytest
from django.core.mail import EmailMultiAlternatives

from base.email.backend import SesEmailBackend


@pytest.fixture
def ses(settings):
    settings.SES_AWS_REGION = 'ap-south-1'
    settings.SES_AWS_ACCESS_KEY_ID = ''
    settings.SES_AWS_SECRET_ACCESS_KEY = ''
    settings.SES_CONFIGURATION_SET = 'saaradhigo-qa'
    settings.DEFAULT_FROM_EMAIL = 'SaaradhiGo <no-reply@qa.saaradhigo.com>'
    with mock.patch('boto3.client') as factory:
        yield factory


def _message():
    m = EmailMultiAlternatives('Your receipt', 'Plain text', to=['qa@deeptrics.com'])
    m.attach_alternative('<p>HTML</p>', 'text/html')
    return m


def test_sends_raw_mime_with_both_parts_and_the_configuration_set(ses):
    assert SesEmailBackend().send_messages([_message()]) == 1
    ses.assert_called_once_with('sesv2', region_name='ap-south-1')
    kwargs = ses.return_value.send_email.call_args.kwargs
    raw = kwargs['Content']['Raw']['Data'].decode()
    assert kwargs['ConfigurationSetName'] == 'saaradhigo-qa'
    assert kwargs['Destination'] == {'ToAddresses': ['qa@deeptrics.com']}
    assert kwargs['FromEmailAddress'] == 'SaaradhiGo <no-reply@qa.saaradhigo.com>'
    assert 'text/plain' in raw and 'text/html' in raw and 'Subject: Your receipt' in raw


def test_a_refusal_raises_unless_fail_silently(ses):
    ses.return_value.send_email.side_effect = RuntimeError('MessageRejected')
    with pytest.raises(RuntimeError):
        SesEmailBackend().send_messages([_message()])
    assert SesEmailBackend(fail_silently=True).send_messages([_message()]) == 0


def test_ses_counts_as_configured_on_a_role_only_host(settings):
    from servers.notifications.config import credentials_present
    settings.SES_AWS_ACCESS_KEY_ID = settings.SES_AWS_SECRET_ACCESS_KEY = ''
    settings.SES_AWS_REGION, settings.SES_FROM_EMAIL = 'ap-south-1', 'no-reply@qa.saaradhigo.com'
    assert credentials_present('ses')
    settings.SES_FROM_EMAIL = ''
    assert not credentials_present('ses')

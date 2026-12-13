# QA mail through SES Mumbai (12 Dec): the server's own role sends, never a stored key; bounces and
# complaints reach the backend's signature-checked webhook, and the account suppression list is on.
# The identity itself lives in infra/email. Everything here waits for var.email_enabled.
locals {
  email_from = "SaaradhiGo <no-reply@qa.saaradhigo.com>"
  email      = var.email_enabled ? 1 : 0
}

resource "aws_sesv2_configuration_set" "qa" {
  count                  = local.email
  configuration_set_name = local.name
  reputation_options {
    reputation_metrics_enabled = true
  }
  suppression_options {
    suppressed_reasons = ["BOUNCE", "COMPLAINT"]
  }
}

resource "aws_sns_topic" "ses_events" {
  count = local.email
  name  = "${local.name}-ses-events"
}

resource "aws_sesv2_configuration_set_event_destination" "sns" {
  count                  = local.email
  configuration_set_name = aws_sesv2_configuration_set.qa[0].configuration_set_name
  event_destination_name = "bounces-and-complaints"
  event_destination {
    enabled              = true
    matching_event_types = ["BOUNCE", "COMPLAINT", "REJECT", "DELIVERY"]
    sns_destination {
      topic_arn = aws_sns_topic.ses_events[0].arn
    }
  }
}

# The backend confirms this subscription itself after checking the signature and the topic.
resource "aws_sns_topic_subscription" "ses_webhook" {
  count                           = local.email
  topic_arn                       = aws_sns_topic.ses_events[0].arn
  protocol                        = "https"
  endpoint                        = "https://${local.api_host}/api/v1/notifications/webhooks/ses/"
  endpoint_auto_confirms          = true
  confirmation_timeout_in_minutes = 5
}

resource "aws_iam_role_policy" "server_email" {
  count = local.email
  name  = "${local.name}-server-email"
  role  = aws_iam_role.server.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = ["ses:SendEmail", "ses:SendRawEmail"], Resource = "*"
      # QA can only ever send as qa.saaradhigo.com.
      Condition = { StringLike = { "ses:FromAddress" = "*@qa.saaradhigo.com" } }
    }]
  })
}

resource "aws_ssm_parameter" "email" {
  for_each = var.email_enabled ? {
    EMAIL_BACKEND         = "base.email.backend.SesEmailBackend"
    SES_AWS_REGION        = "ap-south-1"
    SES_FROM_EMAIL        = local.email_from
    DEFAULT_FROM_EMAIL    = local.email_from
    SES_CONFIGURATION_SET = aws_sesv2_configuration_set.qa[0].configuration_set_name
    SES_SNS_TOPIC_ARNS    = aws_sns_topic.ses_events[0].arn
    # QA keeps one sender for both markets; production maps IN -> saaradhigo.in, US -> saaradhigo.com.
    EMAIL_FROM_BY_COUNTRY = jsonencode({ IN = local.email_from, US = local.email_from })
  } : {}
  name  = "${local.ssm_prefix}/backend/${each.key}"
  type  = "String"
  value = each.value
}

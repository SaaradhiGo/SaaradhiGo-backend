# Email: both markets send through SES in Mumbai (ap-south-1) of SaaradhiGo's own account. Its domain
# identities, production access and India's topic + configuration set come from
# infra/bootstrap/new-account.sh (31 Dec); this stack adopts the last two and adds the webhook.
locals {
  email_from = { IN = "SaaradhiGo <no-reply@saaradhigo.com>", US = "SaaradhiGo <no-reply@saaradhigo.com>" }
}

resource "aws_sns_topic" "ses_events" {
  provider = aws.ses
  name     = "${local.name}-ses-events"
}

resource "aws_sesv2_configuration_set" "main" {
  provider               = aws.ses
  configuration_set_name = local.name
  reputation_options {
    reputation_metrics_enabled = true
  }
  suppression_options {
    suppressed_reasons = ["BOUNCE", "COMPLAINT"]
  }
}

resource "aws_sesv2_configuration_set_event_destination" "sns" {
  provider               = aws.ses
  configuration_set_name = aws_sesv2_configuration_set.main.configuration_set_name
  event_destination_name = "ses-events"
  event_destination {
    enabled              = true
    matching_event_types = ["BOUNCE", "COMPLAINT", "DELIVERY", "REJECT"]
    sns_destination {
      topic_arn = aws_sns_topic.ses_events.arn
    }
  }
}

# India's topic, configuration set and event destination already exist (made by new-account.sh).
locals {
  adopt_ses = var.market == "in" ? toset(["in"]) : toset([])
}
import {
  for_each = local.adopt_ses
  to       = aws_sns_topic.ses_events
  id       = "arn:aws:sns:ap-south-1:${var.account_id}:saaradhigo-prod-ses-events"
}
import {
  for_each = local.adopt_ses
  to       = aws_sesv2_configuration_set.main
  id       = "saaradhigo-prod"
}
import {
  for_each = local.adopt_ses
  to       = aws_sesv2_configuration_set_event_destination.sns
  id       = "saaradhigo-prod|ses-events"
}

resource "aws_sns_topic_subscription" "ses_webhook" {
  provider               = aws.ses
  count                  = var.certificate_validated ? 1 : 0
  topic_arn              = aws_sns_topic.ses_events.arn
  protocol               = "https"
  endpoint               = "https://${local.api_host}/api/v1/notifications/webhooks/ses/"
  endpoint_auto_confirms = true
}

# Alarms: emailed to alert_email when set.
resource "aws_sns_topic" "alerts" {
  name = "${local.name}-alerts"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_metric_alarm" "alb_5xx" {
  alarm_name          = "${local.name}-alb-5xx"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  dimensions          = { LoadBalancer = aws_lb.main.arn_suffix }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 25
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "unhealthy" {
  for_each            = { app = aws_lb_target_group.app.arn_suffix, web = aws_lb_target_group.web.arn_suffix }
  alarm_name          = "${local.name}-${each.key}-unhealthy"
  namespace           = "AWS/ApplicationELB"
  metric_name         = "UnHealthyHostCount"
  dimensions          = { LoadBalancer = aws_lb.main.arn_suffix, TargetGroup = each.value }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "db_cpu" {
  alarm_name          = "${local.name}-db-cpu"
  namespace           = "AWS/RDS"
  metric_name         = "CPUUtilization"
  dimensions          = { DBInstanceIdentifier = aws_db_instance.main.identifier }
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 3
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "db_storage" {
  alarm_name          = "${local.name}-db-free-storage"
  namespace           = "AWS/RDS"
  metric_name         = "FreeStorageSpace"
  dimensions          = { DBInstanceIdentifier = aws_db_instance.main.identifier }
  statistic           = "Minimum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5368709120 # 5 GB
  comparison_operator = "LessThanThreshold"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

# The worker group must always have its one instance (Celery and beat run nowhere else).
resource "aws_cloudwatch_metric_alarm" "worker_running" {
  alarm_name          = "${local.name}-worker-not-running"
  namespace           = "AWS/AutoScaling"
  metric_name         = "GroupInServiceInstances"
  dimensions          = { AutoScalingGroupName = aws_autoscaling_group.role["worker"].name }
  statistic           = "Minimum"
  period              = 300
  evaluation_periods  = 2
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

# Root disk at 80% on any instance of a group (CloudWatch agent, user_data.sh.tftpl).
resource "aws_cloudwatch_metric_alarm" "disk" {
  for_each            = local.roles
  alarm_name          = "${local.name}-${each.key}-disk"
  namespace           = "CWAgent"
  metric_name         = "disk_used_percent"
  dimensions          = { AutoScalingGroupName = aws_autoscaling_group.role[each.key].name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  threshold           = 80
  comparison_operator = "GreaterThanOrEqualToThreshold"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

# The domain identities moved to infra/email (12 Dec); never destroy one this stack might hold.
removed {
  from = aws_sesv2_email_identity.domain
  lifecycle {
    destroy = false
  }
}

removed {
  from = aws_sesv2_email_identity_mail_from_attributes.domain
  lifecycle {
    destroy = false
  }
}

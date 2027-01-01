data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

data "aws_caller_identity" "me" {}

# Non-secret values Terraform knows; QA secrets are added beside them as SecureString (Phase 2).
resource "aws_ssm_parameter" "backend" {
  # AUDIT §18 #3: DB_APP_USER is the app's non-owner role, created and granted by deploy.sh.
  for_each = merge(var.app_db_role ? { DB_APP_USER = "saaradhigo_app" } : {}, {
    ENVIRONMENT                = "qa"
    HOSTING_PLATFORM           = "aws"      # /healthz and /version report it (base/health.py)
    DB_HOST                    = "postgres" # the container on the compose network (files/compose.yml)
    DB_NAME                    = "saaradhigo"
    DB_USER                    = "saaradhigo"
    DB_SSLMODE                 = "disable" # never leaves the server
    REDIS_URL                  = "redis://valkey:6379"
    AWS_S3_BUCKET_NAME         = aws_s3_bucket.documents["media"].bucket
    AWS_S3_PRIVATE_BUCKET_NAME = aws_s3_bucket.documents["kyc"].bucket
    BACKEND_URL                = "https://${local.api_host}"
    AWS_S3_REGION              = var.region
    AWS_REGION                 = var.region
    ALLOWED_HOSTS              = "${local.api_host},localhost"
    CSRF_TRUSTED_ORIGINS       = "https://${local.www_host},https://${local.admin_host},https://${local.api_host}"
    CORS_ALLOWED_ORIGINS       = "https://${local.www_host},https://${local.admin_host}"
    FRONTEND_URL               = "https://${local.www_host}"
    NOTIFY_WEBHOOK_BASE_URL    = "https://${local.api_host}"
    DEPLOY_MARKET              = "IN"
    # The rest as on Railway QA (10 Dec); keys and passwords are SecureStrings added by Srini.
    ADMIN_ACCESS_STRICT             = "true"
    ADMIN_MFA_REQUIRED              = "false" # 25 Dec, owner: no two-step sign-in on QA (production refuses to boot with false)
    APPROVALS_SOLO_SUPER_ADMIN      = "True"
    BACKGROUND_CHECK_PROVIDERS_JSON = jsonencode({ US = "fake" })
    CARD_FAKE_ALLOWED               = "1"
    CASHFREE_ENVIRONMENT            = "sandbox"
    DEBUG_ENV                       = "False"
    DJANGO_HSTS_SECONDS             = "0"
    DJANGO_LOG_FORMAT               = "text"
    DJANGO_SECURE_SSL_REDIRECT      = "False" # Caddy redirects to HTTPS
    FARE_SHADOW_ENABLED             = "True"
    GPS_TRAIL_ENABLED               = "True"
    LOG_LEVEL                       = "INFO"
    ONLINE_PAYMENT_ZONES            = "IN-TG-HYD,US-ID-TV"
    PAYMENT_PROVIDERS_JSON          = jsonencode({ IN = "razorpay", US = "stripe" })
    PAYOUT_FAKE_ALLOWED             = "1"
    PAYOUT_PROVIDERS_JSON           = jsonencode({ IN = "razorpay", US = "stripe_connect" })

    # 11 Dec (CTO): QA trips count on the dashboard and in reports; production refuses it at start-up.
    QA_FIGURES_INCLUDE_TEST_ACCOUNTS = "true"

    # India SMS (TRAI DLT, approved on STPL 11 Dec 2026): the entity and the header, not secrets.
    MSG91_DLT_ENTITY_ID = "1701179092181018311"
    MSG91_SENDER_ID     = "SARDGO"

    # 16 Dec: MSG91 template ids and their DLT ids, per kind in base/sms_templates.py.
    MSG91_FLOW_IDS         = jsonencode({ otp_in = "6b22f2f4aa64a2205f0b53a3", contact_added_in = "6b22f30c012d8998360188d2" })
    MSG91_DLT_TEMPLATE_IDS = jsonencode({ otp_in = "1777179741890937377", contact_added_in = "1777179731725766103" })

    # 16 Dec (owner): interim grievance officer, printed on India receipts and driver emails.
    GRIEVANCE_OFFICER_NAME  = "Srinivas GO"
    GRIEVANCE_OFFICER_EMAIL = "grievanceofficer@saaradhigo.com"

    # MSG91 only, never SNS (owner ruling, 14 Dec). Without MSG91 keys QA texts no India number.
    # Real US texts start only when the owner approves, by setting {"US":"twilio"}.
    SMS_DIRECT_PROVIDERS = jsonencode({ IN = "msg91" })

    # 1 Jan 2027 (round 20, owner): India sign-in codes go to ANY +91 number on QA through the DLT
    # template otp_in; 5 an hour and 20 a day per number, 200 a day in all. Trip and marketing texts
    # stay allowlist-only; US stays on fixed test numbers until Twilio is set up.
    SMS_OTP_OPEN_COUNTRIES = "IN"
    SMS_OTP_OPEN_DAILY_CAP = "200"

    # 22 Dec: ride offers as data-only pushes that the driver app (v7+) rings full-screen. On for QA
    # with the v7 test builds; production keeps the plain notification until v7 is the minimum build.
    RINGING_OFFER_PUSH = "true"
  })
  name  = "${local.ssm_prefix}/backend/${each.key}"
  type  = "String"
  value = each.value
}

# QA keeps its database password in SSM (SecureString), not Secrets Manager: the QA deploy role is
# denied Secrets Manager entirely. deploy.sh also hands it to the Postgres container.
resource "aws_ssm_parameter" "db_password" {
  name  = "${local.ssm_prefix}/backend/DB_PASSWORD"
  type  = "SecureString"
  value = random_password.db.result
}

# The app role's password: the backend and worker connect with it; deploy.sh keeps the owner's
# DB_PASSWORD out of their env file and uses it only to migrate and grant.
resource "random_password" "db_app" {
  count   = var.app_db_role ? 1 : 0
  length  = 40
  special = false
}

resource "aws_ssm_parameter" "db_app_password" {
  count = var.app_db_role ? 1 : 0
  name  = "${local.ssm_prefix}/backend/DB_APP_PASSWORD"
  type  = "SecureString"
  value = random_password.db_app[0].result
}

# Signs the web session cookie; without it every web deploy signs everyone out.
resource "random_password" "web_session" {
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "web_session_secret" {
  name  = "${local.ssm_prefix}/web/WEB_SESSION_SECRET"
  type  = "SecureString"
  value = random_password.web_session.result
}

resource "aws_ssm_parameter" "web" {
  for_each = {
    NEXT_PUBLIC_SITE_URL     = "https://${local.www_host}"
    NEXT_PUBLIC_API_BASE_URL = "https://${local.api_host}/api/v1"
    NEXT_PUBLIC_WS_BASE_URL  = "wss://${local.api_host}"
    NODE_ENV                 = "production"
    # Feature flags as on Railway QA (10 Dec).
    NEXT_PUBLIC_FLAG_AUTO_SHARE       = "on"
    NEXT_PUBLIC_FLAG_CALL_DRIVER      = "on"
    NEXT_PUBLIC_FLAG_PICKUP_ETA       = "on"
    NEXT_PUBLIC_FLAG_SHARE_LINK       = "on"
    NEXT_PUBLIC_FLAG_TRUSTED_CONTACTS = "on"
  }
  name  = "${local.ssm_prefix}/web/${each.key}"
  type  = "String"
  value = each.value
}

resource "aws_iam_role" "server" {
  name = "${local.name}-server"
  # Required by the QA deploy role (infra/bootstrap/github-oidc.yml): the ceiling for this role.
  permissions_boundary = "arn:aws:iam::${data.aws_caller_identity.me.account_id}:policy/saaradhigo-qa-boundary"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy_attachment" "server" {
  for_each   = toset(["AmazonSSMManagedInstanceCore", "CloudWatchAgentServerPolicy"])
  role       = aws_iam_role.server.name
  policy_arn = "arn:aws:iam::aws:policy/${each.key}"
}

resource "aws_iam_role_policy" "server" {
  name = "${local.name}-server"
  role = aws_iam_role.server.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
      { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
      Resource = "arn:aws:ecr:${var.region}:${data.aws_caller_identity.me.account_id}:repository/saaradhigo-qa/*" },
      { Effect = "Allow", Action = ["ssm:GetParametersByPath", "ssm:GetParameter"],
      Resource = "arn:aws:ssm:${var.region}:${data.aws_caller_identity.me.account_id}:parameter${local.ssm_prefix}/*" },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"],
      Resource = flatten([for b in aws_s3_bucket.documents : [b.arn, "${b.arn}/*"]]) },
      # Dumps: write and read for restores; no delete (the bucket's 7-day rule expires them).
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:ListBucket"],
      Resource = [aws_s3_bucket.backups.arn, "${aws_s3_bucket.backups.arn}/*"] },
      { Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], Resource = "*" },
    ]
  })
}

resource "aws_iam_instance_profile" "server" {
  name = "${local.name}-server"
  role = aws_iam_role.server.name
}

resource "aws_instance" "server" {
  ami                         = data.aws_ssm_parameter.al2023_arm64.value
  instance_type               = var.instance_type
  subnet_id                   = aws_subnet.public[0].id
  vpc_security_group_ids      = [aws_security_group.server.id]
  iam_instance_profile        = aws_iam_instance_profile.server.name
  user_data_replace_on_change = true
  metadata_options {
    http_tokens = "required" # IMDSv2 only
  }
  root_block_device {
    volume_size = 20 # OS and images; the database has its own volume (data.tf)
    volume_type = "gp3"
    encrypted   = true
  }
  user_data = templatefile("${path.module}/files/user_data.sh.tftpl", {
    compose_version = "v2.29.7"
    compose_sha256  = "6e9fbd5daa20dca5d7d89145081ae8155d68ef2928b497d9f85b54fe0f9dbb2c" # docker-compose-linux-aarch64
    region          = var.region
    ssm_prefix      = local.ssm_prefix
    backup_bucket   = aws_s3_bucket.backups.bucket
    db_volume       = replace(aws_ebs_volume.db.id, "-", "") # its NVMe serial
    compose_b64     = filebase64("${path.module}/files/compose.yml")
    deploy_b64      = filebase64("${path.module}/files/deploy.sh")
    backup_b64      = filebase64("${path.module}/files/db-backup.sh")
    restore_b64     = filebase64("${path.module}/files/db-restore.sh")
    cwagent_b64     = filebase64("${path.module}/files/cloudwatch-agent.json")
    caddyfile_b64 = base64encode(templatefile("${path.module}/files/Caddyfile.tftpl", {
      api_host = local.api_host, www_host = local.www_host, admin_host = local.admin_host
    }))
  })
  # A new AL2023 release must not replace the server on the next apply.
  lifecycle {
    ignore_changes = [ami]
  }
  tags = { Name = "${local.name}-server", role = "qa-server" }
}

# Fixed address, so the DNS records survive a replaced server.
resource "aws_eip" "server" {
  domain   = "vpc"
  instance = aws_instance.server.id
}

# Five alarms, emailed to alert_email when set. The budget action below posts here too.
resource "aws_sns_topic" "alerts" {
  name = "${local.name}-alerts"
}

resource "aws_sns_topic_subscription" "alerts_email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

locals {
  alarms = {
    instance-status = { ns = "AWS/EC2", metric = "StatusCheckFailed", dims = { InstanceId = aws_instance.server.id }, stat = "Maximum", op = "GreaterThanThreshold", threshold = 0 }
    cpu             = { ns = "AWS/EC2", metric = "CPUUtilization", dims = { InstanceId = aws_instance.server.id }, stat = "Average", op = "GreaterThanThreshold", threshold = 85 }
    disk            = { ns = "CWAgent", metric = "disk_used_percent", dims = { InstanceId = aws_instance.server.id }, stat = "Maximum", op = "GreaterThanOrEqualToThreshold", threshold = 80 }
    memory          = { ns = "CWAgent", metric = "mem_used_percent", dims = { InstanceId = aws_instance.server.id }, stat = "Maximum", op = "GreaterThanThreshold", threshold = 90 }
    db-backup       = { ns = "SaaradhiGo/QA", metric = "DbBackupSucceeded", dims = {}, stat = "Sum", op = "LessThanThreshold", threshold = 1, period = 86400, evaluations = 1, missing = "breaching" }
  }
}

resource "aws_cloudwatch_metric_alarm" "qa" {
  for_each            = local.alarms
  alarm_name          = "${local.name}-${each.key}"
  namespace           = each.value.ns
  metric_name         = each.value.metric
  dimensions          = each.value.dims
  statistic           = each.value.stat
  period              = lookup(each.value, "period", 300)
  evaluation_periods  = lookup(each.value, "evaluations", 2)
  threshold           = each.value.threshold
  comparison_operator = each.value.op
  treat_missing_data  = lookup(each.value, "missing", "missing")
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

# The money brake (Srini, 10 Dec): when the account's actual spend reaches 100% of the monthly
# budget, AWS Budgets stops the QA server on its own. Start it again from the EC2 console.
resource "aws_sns_topic_policy" "alerts" {
  arn = aws_sns_topic.alerts.arn
  policy = jsonencode({
    Version = "2012-10-17"
    # This replaces the topic's whole policy: keep the owner's default rights and CloudWatch's
    # publishing (the alarms), and add Budgets.
    Statement = [
      {
        Sid       = "Owner", Effect = "Allow", Principal = { AWS = "*" }, Resource = aws_sns_topic.alerts.arn,
        Action    = ["SNS:GetTopicAttributes", "SNS:SetTopicAttributes", "SNS:AddPermission", "SNS:RemovePermission", "SNS:DeleteTopic", "SNS:Subscribe", "SNS:ListSubscriptionsByTopic", "SNS:Publish"],
        Condition = { StringEquals = { "AWS:SourceOwner" = data.aws_caller_identity.me.account_id } }
      },
      {
        Sid       = "Alarms", Effect = "Allow", Principal = { Service = "cloudwatch.amazonaws.com" }, Action = "SNS:Publish",
        Resource  = aws_sns_topic.alerts.arn,
        Condition = { ArnLike = { "aws:SourceArn" = "arn:aws:cloudwatch:${var.region}:${data.aws_caller_identity.me.account_id}:alarm:*" } }
      },
      {
        Sid       = "Budgets", Effect = "Allow", Principal = { Service = "budgets.amazonaws.com" }, Action = "SNS:Publish",
        Resource  = aws_sns_topic.alerts.arn,
        Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.me.account_id } }
      },
    ]
  })
}

resource "aws_iam_role" "budget_stop" {
  name                 = "${local.name}-budget-stop"
  permissions_boundary = "arn:aws:iam::${data.aws_caller_identity.me.account_id}:policy/saaradhigo-qa-boundary"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow", Principal = { Service = "budgets.amazonaws.com" }, Action = "sts:AssumeRole",
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.me.account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "budget_stop" {
  name = "${local.name}-budget-stop"
  role = aws_iam_role.budget_stop.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ec2:StopInstances", Resource = aws_instance.server.arn },
      { Effect = "Allow", Action = ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus", "ssm:StartAutomationExecution", "ssm:GetAutomationExecution"], Resource = "*" },
    ]
  })
}

resource "aws_budgets_budget_action" "stop_qa" {
  budget_name        = var.budget_name
  action_type        = "RUN_SSM_DOCUMENTS"
  approval_model     = "AUTOMATIC"
  notification_type  = "ACTUAL"
  execution_role_arn = aws_iam_role.budget_stop.arn
  action_threshold {
    action_threshold_type  = "PERCENTAGE"
    action_threshold_value = 100
  }
  definition {
    ssm_action_definition {
      action_sub_type = "STOP_EC2_INSTANCES"
      region          = var.region
      instance_ids    = [aws_instance.server.id]
    }
  }
  subscriber {
    subscription_type = "SNS"
    address           = aws_sns_topic.alerts.arn
  }
  depends_on = [aws_sns_topic_policy.alerts, aws_iam_role_policy.budget_stop]
}

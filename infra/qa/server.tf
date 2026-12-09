data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

data "aws_caller_identity" "me" {}

# Non-secret values Terraform knows; QA secrets are added beside them as SecureString (Phase 2).
resource "aws_ssm_parameter" "backend" {
  for_each = {
    ENVIRONMENT             = "qa"
    DB_HOST                 = aws_db_instance.main.address
    DB_NAME                 = aws_db_instance.main.db_name
    DB_USER                 = aws_db_instance.main.username
    DB_SSLMODE              = "require"
    REDIS_URL               = "redis://valkey:6379"
    AWS_S3_BUCKET_NAME      = aws_s3_bucket.media.bucket
    AWS_S3_REGION           = var.region
    AWS_REGION              = var.region
    ALLOWED_HOSTS           = local.api_host
    CSRF_TRUSTED_ORIGINS    = "https://${local.www_host},https://${local.admin_host},https://${local.api_host}"
    CORS_ALLOWED_ORIGINS    = "https://${local.www_host},https://${local.admin_host}"
    FRONTEND_URL            = "https://${local.www_host}"
    NOTIFY_WEBHOOK_BASE_URL = "https://${local.api_host}"
    DEPLOY_MARKET           = "IN"
  }
  name  = "${local.ssm_prefix}/backend/${each.key}"
  type  = "String"
  value = each.value
}

# QA keeps its database password in SSM (SecureString), not Secrets Manager: the QA deploy role is
# denied Secrets Manager entirely, so it can never read production's RDS-managed secret.
resource "aws_ssm_parameter" "db_password" {
  name  = "${local.ssm_prefix}/backend/DB_PASSWORD"
  type  = "SecureString"
  value = random_password.db.result
}

resource "aws_ssm_parameter" "web" {
  for_each = {
    NEXT_PUBLIC_SITE_URL     = "https://${local.www_host}"
    NEXT_PUBLIC_API_BASE_URL = "https://${local.api_host}/api/v1"
    NEXT_PUBLIC_WS_BASE_URL  = "wss://${local.api_host}"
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
      Resource = [aws_s3_bucket.media.arn, "${aws_s3_bucket.media.arn}/*"] },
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
    volume_size = 30 # four containers and Valkey (plan section 10)
    volume_type = "gp3"
    encrypted   = true
  }
  user_data = templatefile("${path.module}/files/user_data.sh.tftpl", {
    compose_version = "v2.29.7"
    compose_sha256  = "6e9fbd5daa20dca5d7d89145081ae8155d68ef2928b497d9f85b54fe0f9dbb2c" # docker-compose-linux-aarch64
    region          = var.region
    ssm_prefix      = local.ssm_prefix
    compose_b64     = filebase64("${path.module}/files/compose.yml")
    deploy_b64      = filebase64("${path.module}/files/deploy.sh")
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

# Five alarms (plan section 2), emailed to alert_email when set.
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
    disk            = { ns = "CWAgent", metric = "disk_used_percent", dims = { InstanceId = aws_instance.server.id }, stat = "Maximum", op = "GreaterThanThreshold", threshold = 85 }
    db-cpu          = { ns = "AWS/RDS", metric = "CPUUtilization", dims = { DBInstanceIdentifier = aws_db_instance.main.identifier }, stat = "Average", op = "GreaterThanThreshold", threshold = 80 }
    db-free-storage = { ns = "AWS/RDS", metric = "FreeStorageSpace", dims = { DBInstanceIdentifier = aws_db_instance.main.identifier }, stat = "Minimum", op = "LessThanThreshold", threshold = 2147483648 } # 2 GB
  }
}

resource "aws_cloudwatch_metric_alarm" "qa" {
  for_each            = local.alarms
  alarm_name          = "${local.name}-${each.key}"
  namespace           = each.value.ns
  metric_name         = each.value.metric
  dimensions          = each.value.dims
  statistic           = each.value.stat
  period              = 300
  evaluation_periods  = 2
  threshold           = each.value.threshold
  comparison_operator = each.value.op
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

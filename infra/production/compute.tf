# Two auto-scaling groups in the public subnets (no NAT; plan section 4), Graviton (arm64) AL2023:
#   app     backend (HTTP and websockets on uvicorn, :8000) AND web (Next.js, :3000) on every
#           instance; the ALB routes api. to :8000 and www./admin. to :3000 (edge.tf)
#   worker  Celery with beat embedded: exactly ONE instance, or every scheduled task double-fires
# Configuration comes from SSM Parameter Store at boot: <ssm_prefix>/<backend|web>/<NAME>; the
# images are the digests CI records in <ssm_prefix>/deploy/<backend|web>_image. A deploy records a
# new digest and starts an instance refresh; nothing is changed on a host by hand.

data "aws_ssm_parameter" "al2023_arm64" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64"
}

data "aws_caller_identity" "me" {}

locals {
  # India SMS (TRAI DLT, approved on STPL 11 Dec 2026): the entity and the header, not secrets.
  # MSG91 only, never SNS (owner ruling, 14 Dec); the backend refuses to start otherwise.
  # 16 Dec: MSG91 template ids and their DLT ids per kind (base/sms_templates.py); interim grievance officer.
  # SMS_DIRECT_PROVIDERS: real US texts start only when the owner approves, by setting {"US":"twilio"}.
  india_sms = {
    MSG91_DLT_ENTITY_ID     = "1701179092181018311"
    MSG91_SENDER_ID         = "SARDGO"
    SMS_DIRECT_PROVIDERS    = jsonencode({ IN = "msg91" })
    MSG91_FLOW_IDS          = jsonencode({ otp_in = "6b22f2f4aa64a2205f0b53a3", contact_added_in = "6b22f30c012d8998360188d2" })
    MSG91_DLT_TEMPLATE_IDS  = jsonencode({ otp_in = "1777179741890937377", contact_added_in = "1777179731725766103" })
    GRIEVANCE_OFFICER_NAME  = "Srinivas GO"
    GRIEVANCE_OFFICER_EMAIL = "grievanceofficer@saaradhigo.in"
  }
  registry = "${data.aws_caller_identity.me.account_id}.dkr.ecr.${var.region}.amazonaws.com"
  log_root = "/saaradhigo/${var.market == "in" ? "production" : "production-${var.market}"}"
  backend_cmd = join(" ", [
    "sh -c 'python manage.py collectstatic --noinput &&",
    # 3 workers, not 4: the instance (2 GiB) also runs the web container.
    "uvicorn base.asgi:application --host 0.0.0.0 --port 8000 --workers 3",
    "--proxy-headers --forwarded-allow-ips=* --ws-ping-interval 20'",
  ])
  # AUDIT §18 #3: the app's non-owner database role (the migrate step creates and grants it).
  db_app_user = var.app_db_role ? { DB_APP_USER = "saaradhigo_app" } : {}
  roles = {
    app = {
      instance_type = var.app_instance_type, min = var.web_ready ? 2 : 0, max = 4,
      target_groups = [aws_lb_target_group.app.arn, aws_lb_target_group.web.arn],
      containers = [
        { name = "backend", image = "backend", ports = "-p 8000:8000", command = local.backend_cmd },
        { name = "web", image = "web", ports = "-p 3000:3000", command = "" },
      ]
    }
    worker = {
      instance_type = var.worker_instance_type, min = 1, max = 1, target_groups = [],
      # 4, not 8: eight prefork processes are about 1.2 GB on a 2 GiB instance (plan section 10).
      containers = [
        { name = "worker", image = "backend", ports = "", command = "celery -A base worker -B -l INFO --concurrency 4" },
      ]
    }
  }
}

# Non-secret values Terraform knows; secrets are added beside them as SecureString.
resource "aws_ssm_parameter" "backend" {
  for_each = merge(var.market == "in" ? local.india_sms : {}, local.db_app_user, {
    ENVIRONMENT             = "production"
    HOSTING_PLATFORM        = "aws" # /healthz and /version report it (base/health.py)
    DB_HOST                 = aws_db_instance.main.address
    DB_NAME                 = aws_db_instance.main.db_name
    DB_USER                 = aws_db_instance.main.username
    DB_SSLMODE              = "require"
    REDIS_URL               = "redis://${aws_elasticache_replication_group.main.primary_endpoint_address}:6379"
    AWS_S3_BUCKET_NAME      = aws_s3_bucket.media.bucket
    AWS_S3_REGION           = var.region
    AWS_REGION              = var.region
    ALLOWED_HOSTS           = local.api_host
    CSRF_TRUSTED_ORIGINS    = "https://${local.www_host},https://${local.admin_host},https://${local.api_host}"
    CORS_ALLOWED_ORIGINS    = "https://${local.www_host},https://${local.admin_host}"
    FRONTEND_URL            = "https://${local.www_host}"
    NOTIFY_WEBHOOK_BASE_URL = "https://${local.api_host}"
    # 14 Nov: which market this regional deployment serves (riders and drivers are routed by it).
    DEPLOY_MARKET = upper(var.market)
    # AUDIT §18 #1: no unscoped legacy access; the settings boot guard refuses false.
    ADMIN_ACCESS_STRICT = "true"
    # Email through SES Mumbai with the instance role (no stored key); sender by recipient's market.
    EMAIL_BACKEND         = "base.email.backend.SesEmailBackend"
    SES_AWS_REGION        = "ap-south-1"
    SES_FROM_EMAIL        = local.email_from[upper(var.market)]
    DEFAULT_FROM_EMAIL    = local.email_from[upper(var.market)]
    SES_CONFIGURATION_SET = aws_sesv2_configuration_set.main.configuration_set_name
    SES_SNS_TOPIC_ARNS    = aws_sns_topic.ses_events.arn
    EMAIL_FROM_BY_COUNTRY = jsonencode(local.email_from)
  })
  name  = "${local.ssm_prefix}/backend/${each.key}"
  type  = "String"
  value = each.value
}

# The app role's password, read into backend.env at boot. SSM like the other app secrets: the
# instance boundary lets instances read only RDS-managed secrets from Secrets Manager.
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

resource "aws_iam_role" "instance" {
  name = "${local.name}-instance"
  # Required by the deploy role (infra/bootstrap/github-oidc.yml): the ceiling for this role.
  permissions_boundary = "arn:aws:iam::${data.aws_caller_identity.me.account_id}:policy/saaradhigo-prod-boundary"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_iam_role_policy_attachment" "ssm_core" {
  role       = aws_iam_role.instance.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_role_policy_attachment" "cloudwatch" {
  role       = aws_iam_role.instance.name
  policy_arn = "arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy"
}

resource "aws_iam_role_policy" "instance" {
  name = "${local.name}-instance"
  role = aws_iam_role.instance.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = "*" },
      # Production's own registries (QA has saaradhigo-qa/*), created by infra/scripts/ensure-registry.sh.
      { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
      Resource = "arn:aws:ecr:${var.region}:${data.aws_caller_identity.me.account_id}:repository/saaradhigo/*" },
      { Effect = "Allow", Action = ["ssm:GetParametersByPath", "ssm:GetParameter"],
      Resource = "arn:aws:ssm:${var.region}:${data.aws_caller_identity.me.account_id}:parameter${local.ssm_prefix}/*" },
      { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"],
      Resource = aws_db_instance.main.master_user_secret[0].secret_arn },
      { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"],
      Resource = [aws_s3_bucket.media.arn, "${aws_s3_bucket.media.arn}/*"] },
      { Effect = "Allow", Action = ["ses:SendEmail", "ses:SendRawEmail"], Resource = "*",
      Condition = { StringLike = { "ses:FromAddress" = ["*@saaradhigo.in", "*@saaradhigo.com"] } } },
      { Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], Resource = "*" },
    ]
  })
}

resource "aws_iam_instance_profile" "instance" {
  name = "${local.name}-instance"
  role = aws_iam_role.instance.name
}

resource "aws_launch_template" "role" {
  for_each      = local.roles
  name          = "${local.name}-${each.key}"
  image_id      = data.aws_ssm_parameter.al2023_arm64.value
  instance_type = each.value.instance_type
  iam_instance_profile {
    arn = aws_iam_instance_profile.instance.arn
  }
  network_interfaces {
    associate_public_ip_address = true # outbound to ECR, SSM and vendors; inbound only from the ALB
    security_groups             = [aws_security_group.app.id]
    delete_on_termination       = true
  }
  metadata_options {
    http_tokens = "required" # IMDSv2 only
  }
  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size = 20 # AL2023 plus two images (plan section 10)
      volume_type = "gp3"
      encrypted   = true
    }
  }
  user_data = base64encode(templatefile("${path.module}/user_data.sh.tftpl", {
    region     = var.region
    registry   = local.registry
    ssm_prefix = local.ssm_prefix
    log_root   = local.log_root
    db_secret  = aws_db_instance.main.master_user_secret[0].secret_arn
    containers = each.value.containers
  }))
  tag_specifications {
    resource_type = "instance"
    tags          = { Name = "${local.name}-${each.key}", role = each.key }
  }
}

resource "aws_autoscaling_group" "role" {
  for_each = local.roles

  # Instances read SSM at boot (user_data): create the parameters first on a fresh build.
  depends_on = [aws_ssm_parameter.backend, aws_ssm_parameter.db_app_password, aws_ssm_parameter.web]

  name                      = "${local.name}-${each.key}"
  min_size                  = each.value.min
  max_size                  = each.value.max
  vpc_zone_identifier       = aws_subnet.public[*].id
  target_group_arns         = each.value.target_groups
  health_check_type         = length(each.value.target_groups) > 0 ? "ELB" : "EC2"
  health_check_grace_period = 240
  enabled_metrics           = ["GroupInServiceInstances"]
  launch_template {
    id      = aws_launch_template.role[each.key].id
    version = aws_launch_template.role[each.key].latest_version
  }
  # A launch template change rolls the group; a deploy (new digest in SSM) starts its own refresh.
  instance_refresh {
    strategy = "Rolling"
    preferences {
      min_healthy_percentage = each.key == "worker" ? 0 : 50
    }
  }
  # Raising min_size raises the group to it; scaling decides the rest, so applies don't fight it.
  lifecycle {
    ignore_changes = [desired_capacity]
  }
  tag {
    key                 = "Name"
    value               = "${local.name}-${each.key}"
    propagate_at_launch = true
  }
}

resource "aws_autoscaling_policy" "cpu" {
  for_each               = { for k, v in local.roles : k => v if v.max > v.min }
  name                   = "${local.name}-${each.key}-cpu"
  autoscaling_group_name = aws_autoscaling_group.role[each.key].name
  policy_type            = "TargetTrackingScaling"
  target_tracking_configuration {
    predefined_metric_specification {
      predefined_metric_type = "ASGAverageCPUUtilization"
    }
    target_value = 60
  }
}

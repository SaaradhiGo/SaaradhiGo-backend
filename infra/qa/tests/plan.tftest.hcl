# A `terraform plan` of the QA server with the AWS provider mocked (no credentials): checks the
# wiring and plan section 2's sizes. Run: terraform init -backend=false && terraform test (infra/qa).
mock_provider "aws" {
  mock_data "aws_availability_zones" {
    defaults = { names = ["zone-a", "zone-b", "zone-c"] }
  }
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { value = "ami-0123456789abcdef0" }
  }
}

run "qa_single_server" {
  command = plan
  assert {
    condition     = aws_instance.server.instance_type == "t4g.medium" && aws_instance.server.root_block_device[0].volume_size == 20 && aws_instance.server.root_block_device[0].encrypted
    error_message = "One t4g.medium with a 20 GB encrypted root disk"
  }
  assert {
    condition     = aws_ebs_volume.db.size == 10 && aws_ebs_volume.db.encrypted && aws_ebs_volume.db.type == "gp3" && aws_ebs_volume.db.availability_zone == aws_subnet.public[0].availability_zone
    error_message = "The database has its own encrypted 10 GB volume in the server's zone"
  }
  assert {
    condition     = aws_volume_attachment.db.stop_instance_before_detaching
    error_message = "The server stops (Postgres shuts down cleanly) before the volume moves"
  }
  assert {
    condition     = aws_ssm_parameter.backend["AWS_S3_PRIVATE_BUCKET_NAME"].value == "saaradhigo-qa-kyc" && aws_ssm_parameter.backend["DB_HOST"].value == "postgres" && aws_ssm_parameter.backend["DB_SSLMODE"].value == "disable"
    error_message = "The app connects to the Postgres container on the compose network"
  }
  assert {
    condition     = one([for r in aws_s3_bucket_lifecycle_configuration.backups.rule : r.expiration[0].days]) == 7 && aws_s3_bucket_public_access_block.backups.restrict_public_buckets
    error_message = "Nightly dumps are private and kept 7 days"
  }
  assert {
    condition     = aws_budgets_budget_action.stop_qa.approval_model == "AUTOMATIC" && aws_budgets_budget_action.stop_qa.action_threshold[0].action_threshold_value == 100 && aws_budgets_budget_action.stop_qa.notification_type == "ACTUAL" && aws_budgets_budget_action.stop_qa.definition[0].ssm_action_definition[0].action_sub_type == "STOP_EC2_INSTANCES"
    error_message = "At 100% of actual spend the budget stops the QA server on its own"
  }
  assert {
    condition     = aws_iam_role.budget_stop.permissions_boundary == "arn:aws:iam::123456789012:policy/saaradhigo-qa-boundary"
    error_message = "The budget's stop role carries the QA permissions boundary"
  }
  assert {
    condition     = alltrue([for b in aws_s3_bucket_public_access_block.documents : b.block_public_policy && b.restrict_public_buckets]) && length(aws_s3_bucket.documents) == 2
    error_message = "QA media and KYC buckets are private"
  }
  assert {
    condition     = length(aws_cloudwatch_metric_alarm.qa) == 5
    error_message = "Five QA alarms"
  }
  assert {
    condition     = aws_cloudwatch_metric_alarm.qa["disk"].threshold == 80 && aws_cloudwatch_metric_alarm.qa["disk"].comparison_operator == "GreaterThanOrEqualToThreshold"
    error_message = "QA disk alarm at 80%"
  }
  assert {
    condition     = strcontains(templatefile("files/Caddyfile.tftpl", { api_host = local.api_host, www_host = local.www_host, admin_host = local.admin_host }), "admin.qa.saaradhigo.com")
    error_message = "Caddy serves admin.qa."
  }
  assert {
    condition     = aws_iam_role.server.permissions_boundary == "arn:aws:iam::123456789012:policy/saaradhigo-qa-boundary"
    error_message = "The QA server role carries the QA permissions boundary"
  }
  assert {
    condition     = aws_ssm_parameter.db_password.type == "SecureString" # gitleaks:allow (a type name, not a secret)
    error_message = "QA's database password is in SSM, not Secrets Manager"
  }
  assert {
    condition     = aws_ssm_parameter.backend["REDIS_URL"].value == "redis://valkey:6379"
    error_message = "QA uses the Valkey container"
  }
}

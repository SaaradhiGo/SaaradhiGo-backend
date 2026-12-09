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
    condition     = aws_instance.server.instance_type == "t4g.medium" && aws_instance.server.root_block_device[0].volume_size == 30 && aws_instance.server.root_block_device[0].encrypted
    error_message = "One t4g.medium with a 30 GB encrypted disk"
  }
  assert {
    condition     = aws_db_instance.main.instance_class == "db.t4g.micro" && aws_db_instance.main.engine_version == "16" && aws_db_instance.main.storage_encrypted && aws_db_instance.main.backup_retention_period == 7 && aws_db_instance.main.allocated_storage == 20
    error_message = "RDS PG16 db.t4g.micro, 20 GB, encrypted, 7-day PITR"
  }
  assert {
    condition     = aws_s3_bucket_public_access_block.media.block_public_policy && aws_s3_bucket_public_access_block.media.restrict_public_buckets
    error_message = "QA documents bucket is private"
  }
  assert {
    condition     = length(aws_cloudwatch_metric_alarm.qa) == 5
    error_message = "Five QA alarms"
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
    condition     = aws_ssm_parameter.db_password.type == "SecureString" && aws_db_instance.main.manage_master_user_password != true # gitleaks:allow (a type name, not a secret)
    error_message = "QA's database password is in SSM, not Secrets Manager"
  }
  assert {
    condition     = aws_ssm_parameter.backend["REDIS_URL"].value == "redis://valkey:6379"
    error_message = "QA uses the Valkey container"
  }
}

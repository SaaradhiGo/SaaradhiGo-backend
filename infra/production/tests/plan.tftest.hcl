# A real `terraform plan` of both regional deployments in CI, without AWS credentials: the AWS
# provider is mocked, so this checks the stack's wiring and the per-market differences, not AWS
# itself. Run: terraform init -backend=false && terraform test (infra/production).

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
  mock_resource "aws_acm_certificate" {
    defaults = {
      arn = "arn:aws:acm:region:123456789012:certificate/mock"
      domain_validation_options = [{
        domain_name          = "www.saaradhigo.com", resource_record_name = "_x.www.saaradhigo.com.",
        resource_record_type = "CNAME", resource_record_value = "_y.acm-validations.aws."
      }]
    }
  }
}

mock_provider "aws" {
  alias = "dr"
}

# India adopts the SES topic and configuration set new-account.sh made; a mock cannot import.
override_resource {
  target = aws_sns_topic.ses_events
  values = { arn = "arn:aws:sns:ap-south-1:965734827269:saaradhigo-prod-ses-events" }
}
override_resource {
  target = aws_sesv2_configuration_set.main
}
override_resource {
  target = aws_sesv2_configuration_set_event_destination.sns
}

mock_provider "aws" {
  alias = "ses"
}

run "india_ap_south_1" {
  command = plan
  variables {
    market   = "in"
    region   = "ap-south-1"
    vpc_cidr = "10.40.0.0/16"
  }
  assert {
    condition     = aws_vpc.main.cidr_block == "10.40.0.0/16"
    error_message = "India VPC CIDR"
  }
  assert {
    condition     = aws_acm_certificate.main.domain_name == "www.saaradhigo.com"
    error_message = "India serves www.saaradhigo.com"
  }
  assert {
    condition     = contains(aws_acm_certificate.main.subject_alternative_names, "saaradhigo.com") && aws_ssm_parameter.backend["SES_FROM_EMAIL"].value == "SaaradhiGo <no-reply@saaradhigo.com>" && aws_ssm_parameter.backend["SES_AWS_REGION"].value == "ap-south-1" && aws_ssm_parameter.backend["MSG91_SENDER_ID"].value == "SARDGO" && aws_ssm_parameter.backend["MSG91_DLT_ENTITY_ID"].value == "1701179092181018311"
    error_message = "India's certificate is on saaradhigo.com and it sends as saaradhigo.com through SES Mumbai"
  }
  assert {
    condition     = jsondecode(aws_ssm_parameter.backend["MSG91_FLOW_IDS"].value).otp_in == "6b22f2f4aa64a2205f0b53a3" && jsondecode(aws_ssm_parameter.backend["MSG91_DLT_TEMPLATE_IDS"].value).contact_added_in == "1777179731725766103" && aws_ssm_parameter.backend["GRIEVANCE_OFFICER_EMAIL"].value == "grievanceofficer@saaradhigo.com"
    error_message = "India carries the MSG91 template ids and the grievance officer"
  }
  assert {
    condition     = aws_db_instance.main.identifier == "saaradhigo-prod-db" && !aws_db_instance.main.multi_az && aws_db_instance.main.storage_encrypted && aws_db_instance.main.deletion_protection && aws_db_instance.main.backup_retention_period == 7 && aws_db_instance.main.instance_class == "db.t4g.small" && aws_db_instance.main.engine_version == "16"
    error_message = "India database: PG16 db.t4g.small Single-AZ, encrypted, 7-day PITR, deletion protected"
  }
  assert {
    condition     = aws_db_instance_automated_backups_replication.dr.retention_period == 7
    error_message = "Backups are copied to the DR region and kept 7 days"
  }
  assert {
    condition     = aws_iam_role.instance.permissions_boundary == "arn:aws:iam::123456789012:policy/saaradhigo-prod-boundary"
    error_message = "The instance role carries the production permissions boundary"
  }
  assert {
    condition     = aws_elasticache_replication_group.main.engine == "valkey" && startswith(aws_elasticache_replication_group.main.engine_version, "8")
    error_message = "Cache is Valkey 8"
  }
  assert {
    condition     = alltrue([for k, lt in aws_launch_template.role : startswith(lt.instance_type, "t4g.") && lt.block_device_mappings[0].ebs[0].volume_size == 20])
    error_message = "Every launch template is Graviton t4g with a 20 GB disk"
  }
  assert {
    condition     = length(aws_autoscaling_group.role) == 2 && length(local.roles["app"].target_groups) == 2 && length(local.roles["app"].containers) == 2
    error_message = "One app group (backend + web, two target groups) and one worker group; no separate web group"
  }
  assert {
    condition     = strcontains(local.roles["worker"].containers[0].command, "-B") && strcontains(local.roles["worker"].containers[0].command, "--concurrency 4")
    error_message = "Celery runs with --concurrency 4 on the 2 GiB worker"
  }
  assert {
    condition     = aws_autoscaling_group.role["app"].min_size == 0
    error_message = "No app instances until the web image exists (both health checks must pass)"
  }
  assert {
    condition     = contains(aws_acm_certificate.main.subject_alternative_names, "admin.saaradhigo.com")
    error_message = "The certificate covers admin."
  }
  assert {
    condition     = aws_s3_bucket_public_access_block.media.block_public_acls && aws_s3_bucket_public_access_block.media.restrict_public_buckets
    error_message = "Documents bucket is private"
  }
  assert {
    condition     = aws_autoscaling_group.role["worker"].max_size == 1
    error_message = "Exactly one Celery worker with beat"
  }
  assert {
    condition     = !contains(keys(aws_ssm_parameter.backend), "DB_APP_USER") && length(aws_ssm_parameter.db_app_password) == 0
    error_message = "AUDIT 18 #3: the app role stays off in production until a later release switches it on"
  }
  assert {
    condition     = length(aws_lb_listener.https) == 0
    error_message = "No HTTPS listener until the certificate is validated"
  }
}

run "usa_us_west_2" {
  command = plan
  variables {
    market    = "us"
    region    = "us-west-2"
    vpc_cidr  = "10.41.0.0/16"
    dr_region = "us-east-2"
  }
  assert {
    condition     = aws_vpc.main.cidr_block == "10.41.0.0/16"
    error_message = "US VPC CIDR"
  }
  assert {
    condition     = aws_acm_certificate.main.domain_name == "www.us.saaradhigo.com" && contains(aws_acm_certificate.main.subject_alternative_names, "us.saaradhigo.com") && !contains(aws_acm_certificate.main.subject_alternative_names, "saaradhigo.com")
    error_message = "USA serves us.saaradhigo.com and never claims India's hosts"
  }
  assert {
    condition     = aws_db_instance.main.identifier == "saaradhigo-prod-us-db" && aws_s3_bucket.media.bucket != "saaradhigo-prod-media"
    error_message = "USA has its own database and storage"
  }
  assert {
    condition     = aws_ssm_parameter.backend["DEPLOY_MARKET"].value == "US"
    error_message = "USA instances are told they serve the US market"
  }
  assert {
    condition     = aws_ssm_parameter.backend["SES_FROM_EMAIL"].value == "SaaradhiGo <no-reply@saaradhigo.com>" && aws_ssm_parameter.backend["SES_AWS_REGION"].value == "ap-south-1" && !contains(keys(aws_ssm_parameter.backend), "MSG91_SENDER_ID") && !contains(keys(aws_ssm_parameter.backend), "GRIEVANCE_OFFICER_NAME")
    error_message = "USA sends as saaradhigo.com through SES Mumbai, never a US region (12 Dec)"
  }
}

run "https_after_certificate_validation" {
  command = plan
  variables {
    certificate_validated = true
    web_ready             = true
  }
  assert {
    condition     = length(aws_lb_listener.https) == 1 && length(aws_lb_listener_rule.api) == 1 && length(aws_lb_listener_rule.web) == 1
    error_message = "HTTPS and the api and www/admin host rules come up once the certificate is validated"
  }
  assert {
    condition     = anytrue([for c in aws_lb_listener_rule.web[0].condition : contains(flatten([for h in c.host_header : h.values]), "admin.saaradhigo.com")])
    error_message = "admin. goes to the web target group"
  }
  assert {
    condition     = aws_autoscaling_group.role["app"].min_size == 2
    error_message = "Two app instances once the web image exists"
  }
}

run "app_db_role_switched_on" {
  command = plan
  variables {
    app_db_role = true
  }
  assert {
    condition     = aws_ssm_parameter.backend["DB_APP_USER"].value == "saaradhigo_app" && aws_ssm_parameter.backend["DB_USER"].value != "saaradhigo_app" && aws_ssm_parameter.db_app_password[0].type == "SecureString" && aws_ssm_parameter.db_app_password[0].name == "/saaradhigo/production/backend/DB_APP_PASSWORD" # gitleaks:allow (a type name, not a secret)
    error_message = "AUDIT 18 #3: switched on, the app connects as saaradhigo_app, its password a SecureString in the backend path"
  }
}

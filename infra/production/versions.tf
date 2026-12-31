# Production on AWS, one state per market (India in Mumbai now; the USA in Oregon at its launch):
# ALB (TLS, WAF, host rules) -> one EC2 app group running the backend AND the web containers, plus
# one Celery worker with beat -> RDS Postgres 16, ElastiCache Valkey 8, S3, SSM Parameter Store, SES.
# Applied ONLY by CI on main (.github/workflows/deploy.yml, job `deploy`) through the GitHub OIDC
# role in infra/bootstrap. Never applied by hand.
terraform {
  required_version = ">= 1.10.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.73, < 7.0" # 5.73 adds the valkey engine to ElastiCache
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
  # State per environment: CI creates the bucket in the environment's own region and passes
  # bucket, key and region with -backend-config (infra/scripts/ensure-state.sh). Locking is the
  # S3 lock file (Terraform >= 1.10), so there is no DynamoDB table.
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { project = "saaradhigo", environment = "production", market = var.market, managed_by = "terraform" }
  }
}

# Email for both markets goes through SES in Mumbai (12 Dec, Srini): one account, one region.
provider "aws" {
  alias               = "ses"
  region              = "ap-south-1"
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { project = "saaradhigo", environment = "production", market = var.market, managed_by = "terraform" }
  }
}

# The market's backup-copy region, inside the same country: ap-south-2 (Hyderabad) for India,
# us-east-2 (Ohio) for the USA.
provider "aws" {
  alias               = "dr"
  region              = var.dr_region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { project = "saaradhigo", environment = "production", market = var.market, managed_by = "terraform" }
  }
}

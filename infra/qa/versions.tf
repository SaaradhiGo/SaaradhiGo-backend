# Lean QA on AWS Mumbai (plan section 2, 10 Dec): ONE t4g.medium with an Elastic IP running backend,
# Celery with beat, Valkey, web and PostgreSQL 16 (own volume, dumped nightly to S3) under docker
# compose, Caddy on 80/443 for Let's Encrypt TLS. No RDS, ALB or WAF. Test data only. Applied only by CI from dev
# (.github/workflows/deploy.yml, job `deploy-qa`) through the QA OIDC role; never by hand.
terraform {
  required_version = ">= 1.10.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.73, < 7.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
  # Bucket, key and region come from -backend-config (infra/scripts/ensure-state.sh).
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { project = "saaradhigo", environment = "qa", managed_by = "terraform" }
  }
}

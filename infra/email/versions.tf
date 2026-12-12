# Email (12 Dec, Srini): ONE SES account in Mumbai (ap-south-1) sends for QA, India and the US.
# This root owns the three domain identities so neither the QA nor a production stack can delete
# them. Applied by CI in the QA deploy job (QA role, its own state key); never by hand.
terraform {
  required_version = ">= 1.10.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = ">= 5.73, < 7.0"
    }
  }
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = "ap-south-1"
  default_tags {
    tags = { project = "saaradhigo", environment = "shared", managed_by = "terraform" }
  }
}

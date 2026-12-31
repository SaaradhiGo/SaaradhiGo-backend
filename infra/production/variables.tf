variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "dr_region" {
  description = "Where RDS automated backups are replicated, in the same country (ap-south-2 for India, us-east-2 for the USA)."
  type        = string
  default     = "ap-south-2"
}

variable "account_id" {
  description = "SaaradhiGo's own AWS member account (31 Dec 2026). Every provider refuses any other account."
  type        = string
  default     = "965734827269"
}

# 14 Nov (owner ruling): one codebase, two regional deployments, each with its own database and
# storage so each country's data stays in its region and with its own company:
#   in  AWS Mumbai (ap-south-1)  DeepTrics Software Solutions Pvt Ltd, Razorpay
#   us  AWS Oregon (us-west-2)   DeepTrics LLC, Stripe (built at the US launch)
# Select with -var-file=regions/<market>.tfvars and the state backend in deploy.yml.
variable "market" {
  description = "in | us: which regional deployment this state describes."
  type        = string
  default     = "in"
  validation {
    condition     = contains(["in", "us"], var.market)
    error_message = "market must be in or us."
  }
}

variable "vpc_cidr" {
  type    = string
  default = "10.40.0.0/16"
}

variable "web_ready" {
  description = "True once the web repo has recorded a web image in SSM (<ssm_prefix>/deploy/web_image). Until then the app group stays at 0 instances, because every app instance must pass both the api and the web health checks."
  type        = bool
  default     = false
}

variable "certificate_validated" {
  description = "False until Srini has added the ACM validation CNAMEs at GoDaddy. While false, the ALB serves HTTP only and HTTPS is not created."
  type        = bool
  default     = false
}

variable "alert_email" {
  description = "Where CloudWatch alarms are emailed. Empty: alarms are created without a subscriber."
  type        = string
  default     = ""
}

variable "app_db_role" {
  description = "AUDIT §18 #3: the web and Celery connect as a non-owner role (DB_APP_USER/DB_APP_PASSWORD) that the migrate step creates and grants. Off until a release after the one that ships the code (apply refreshes instances before migrate creates the role). Once on, an image from before it cannot run: turn it off before rolling back to one."
  type        = bool
  default     = false
}

variable "app_instance_type" {
  description = "Graviton (arm64). Each app instance runs the backend and the web containers."
  type        = string
  default     = "t4g.small"
}

variable "worker_instance_type" {
  type    = string
  default = "t4g.small"
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.small"
}

variable "db_multi_az" {
  description = "Single-AZ at launch (plan section 2); Multi-AZ is the first upgrade (section 6)."
  type        = bool
  default     = false
}

variable "cache_node_type" {
  type    = string
  default = "cache.t4g.micro"
}

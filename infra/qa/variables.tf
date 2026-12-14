variable "region" {
  type    = string
  default = "ap-south-1"
}

variable "domain" {
  type    = string
  default = "saaradhigo.com"
}

variable "vpc_cidr" {
  type    = string
  default = "10.50.0.0/16"
}

variable "instance_type" {
  type    = string
  default = "t4g.medium"
}

variable "db_volume_gb" {
  description = "The database volume (PostgreSQL data only); the root disk holds the OS and images."
  type        = number
  default     = 10
}

variable "budget_name" {
  description = "The account's monthly budget, created by Srini in the console; its 100% action stops the QA server."
  type        = string
  default     = "saaradhigo-monthly"
}

variable "alert_email" {
  description = "Where QA alarms are emailed. Empty: alarms are created without a subscriber."
  type        = string
  default     = ""
}

variable "email_enabled" {
  description = "SES sending for QA (infra/qa/email.tf). Off until the bootstrap stack grants the QA role SES (12 Dec)."
  type        = bool
  default     = false
}

variable "app_db_role" {
  description = "AUDIT §18 #3: the backend and worker connect as a non-owner role (DB_APP_USER/DB_APP_PASSWORD) that deploy.sh creates and grants. False removes both parameters, and the app falls back to the owner."
  type        = bool
  default     = true
}

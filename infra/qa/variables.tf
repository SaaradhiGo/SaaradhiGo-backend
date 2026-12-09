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

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "alert_email" {
  description = "Where QA alarms are emailed. Empty: alarms are created without a subscriber."
  type        = string
  default     = ""
}

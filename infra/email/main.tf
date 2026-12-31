variable "dmarc_report_address" {
  description = "Where DMARC aggregate reports go (an inbox we own)."
  type        = string
  default     = "qa@deeptrics.com"
}

variable "domains" {
  description = "Domain identities this account sends from."
  type        = set(string)
  # QA account (668506406280): qa.saaradhigo.com, plus saaradhigo.com which it already holds.
  # SaaradhiGo's own account (965734827269, job prod-email): saaradhigo.com (US PROD) and
  # saaradhigo.in (India PROD). Both domains are ours (Srini, 31 Dec).
  default = ["qa.saaradhigo.com", "saaradhigo.com"]
}

variable "adopt_saaradhigo_com" {
  description = "Import the saaradhigo.com identity that infra/production first made (QA account only)."
  type        = bool
  default     = true
}

locals {
  domains = var.domains
  # DMARC sits on each organisational domain; qa.saaradhigo.com inherits saaradhigo.com's.
  dmarc_domains = toset([for d in var.domains : d if !startswith(d, "qa.")])
  report_domain = split("@", var.dmarc_report_address)[1]
}

resource "aws_sesv2_email_identity" "domain" {
  for_each       = local.domains
  email_identity = each.key
  lifecycle {
    prevent_destroy = true
  }
}

# saaradhigo.com was first created by infra/production (released there by a `removed` block): adopt it.
import {
  for_each = var.adopt_saaradhigo_com ? toset(["saaradhigo.com"]) : toset([])
  to       = aws_sesv2_email_identity.domain[each.key]
  id       = each.key
}

resource "aws_sesv2_email_identity_mail_from_attributes" "domain" {
  for_each               = local.domains
  email_identity         = aws_sesv2_email_identity.domain[each.key].email_identity
  mail_from_domain       = "mail.${each.key}"
  behavior_on_mx_failure = "USE_DEFAULT_VALUE"
}

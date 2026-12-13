variable "dmarc_report_address" {
  description = "Where DMARC aggregate reports go (an inbox we own)."
  type        = string
  default     = "qa@deeptrics.com"
}

locals {
  # QA sends from qa.saaradhigo.com; production India from saaradhigo.in, the US from saaradhigo.com.
  domains = toset(["qa.saaradhigo.com", "saaradhigo.in", "saaradhigo.com"])
  # DMARC sits on each organisational domain; qa.saaradhigo.com inherits saaradhigo.com's.
  dmarc_domains = toset(["saaradhigo.in", "saaradhigo.com"])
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
  to = aws_sesv2_email_identity.domain["saaradhigo.com"]
  id = "saaradhigo.com"
}

resource "aws_sesv2_email_identity_mail_from_attributes" "domain" {
  for_each               = local.domains
  email_identity         = aws_sesv2_email_identity.domain[each.key].email_identity
  mail_from_domain       = "mail.${each.key}"
  behavior_on_mx_failure = "USE_DEFAULT_VALUE"
}

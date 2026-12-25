variable "dmarc_report_address" {
  description = "Where DMARC aggregate reports go (an inbox we own)."
  type        = string
  default     = "qa@deeptrics.com"
}

locals {
  # QA sends from qa.saaradhigo.com; production (India and the US) from saaradhigo.com.
  # Round 17: saaradhigo.in was never ours and is gone from here. If the next apply still holds its
  # identity in state, run `terraform state rm 'aws_sesv2_email_identity.domain["saaradhigo.in"]'
  # 'aws_sesv2_email_identity_mail_from_attributes.domain["saaradhigo.in"]'` first (prevent_destroy),
  # then delete the unverified identity in the SES console.
  domains = toset(["qa.saaradhigo.com", "saaradhigo.com"])
  # DMARC sits on the organisational domain; qa.saaradhigo.com inherits saaradhigo.com's.
  dmarc_domains = toset(["saaradhigo.com"])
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

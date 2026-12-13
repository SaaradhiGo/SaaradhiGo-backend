# Everything GoDaddy needs, one row per record. Host names are relative to the zone they live in.
output "dns_records_for_godaddy" {
  value = concat(
    flatten([for d in sort(tolist(local.domains)) : concat(
      [for t in try(aws_sesv2_email_identity.domain[d].dkim_signing_attributes[0].tokens, []) : {
        zone  = d == "qa.saaradhigo.com" ? "saaradhigo.com" : d, type = "CNAME",
        host  = d == "qa.saaradhigo.com" ? "${t}._domainkey.qa" : "${t}._domainkey",
        value = "${t}.dkim.amazonses.com", why = "SES DKIM for ${d}"
      }],
      [
        { zone = d == "qa.saaradhigo.com" ? "saaradhigo.com" : d, type = "MX",
          host = d == "qa.saaradhigo.com" ? "mail.qa" : "mail",
        value = "10 feedback-smtp.ap-south-1.amazonses.com", why = "SES MAIL FROM for ${d} (bounces)" },
        { zone = d == "qa.saaradhigo.com" ? "saaradhigo.com" : d, type = "TXT",
          host = d == "qa.saaradhigo.com" ? "mail.qa" : "mail",
        value = "v=spf1 include:amazonses.com ~all", why = "SPF for the MAIL FROM of ${d}" },
      ],
    )]),
    [for d in sort(tolist(local.dmarc_domains)) : {
      zone  = d, type = "TXT", host = "_dmarc",
      value = "v=DMARC1; p=none; rua=mailto:${var.dmarc_report_address}; fo=1", why = "DMARC for ${d} and its subdomains, report only"
    }],
    # The report inbox's domain must agree to receive another domain's reports (RFC 7489 7.1).
    [for d in sort(tolist(local.dmarc_domains)) : {
      zone  = local.report_domain, type = "TXT", host = "${d}._report._dmarc",
      value = "v=DMARC1", why = "lets ${local.report_domain} receive DMARC reports for ${d}"
    }],
  )
}

output "identities" {
  value = { for d in local.domains : d => aws_sesv2_email_identity.domain[d].arn }
}

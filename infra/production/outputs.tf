# Everything Srini adds at GoDaddy comes from here (CI prints it in the run summary).
output "dns_records_for_godaddy" {
  description = "Records to add in the DNS of this market's domain (saaradhigo.com for India, us.saaradhigo.com for the USA)."
  value = concat(
    [
      # Names are relative to the GoDaddy zone saaradhigo.com ("www" for India, "www.us" for the USA).
      { type = "CNAME", name = trimsuffix(local.www_host, ".saaradhigo.com"), value = aws_lb.main.dns_name, why = "the website" },
      { type = "CNAME", name = trimsuffix(local.api_host, ".saaradhigo.com"), value = aws_lb.main.dns_name, why = "the API and the apps" },
      { type = "CNAME", name = trimsuffix(local.admin_host, ".saaradhigo.com"), value = aws_lb.main.dns_name, why = "the operations console" },
    ],
    [for o in aws_acm_certificate.main.domain_validation_options : {
      type  = o.resource_record_type, name = trimsuffix(o.resource_record_name, ".saaradhigo.com."),
      value = o.resource_record_value, why = "TLS certificate validation (${o.domain_name})"
    }],
    # Email (DKIM, MAIL FROM, DMARC) records come from infra/email for every domain.
  )
}

output "alb_dns_name" {
  value = aws_lb.main.dns_name
}

output "ecr_registry" {
  value = local.registry
}

output "asg_names" {
  value = { for k, g in aws_autoscaling_group.role : k => g.name }
}

output "ses_configuration_set" {
  value = aws_sesv2_configuration_set.main.configuration_set_name
}

output "db_identifier" {
  value = aws_db_instance.main.identifier
}

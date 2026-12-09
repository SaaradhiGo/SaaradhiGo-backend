output "dns_records_for_godaddy" {
  description = "A records for the QA hosts (Caddy gets their certificates once these resolve)."
  value = [for h in [local.api_host, local.www_host, local.admin_host] : {
    type = "A", name = trimsuffix(h, ".${var.domain}"), value = aws_eip.server.public_ip, why = "QA server"
  }]
}

output "server_instance_id" {
  value = aws_instance.server.id
}

output "db_identifier" {
  value = aws_db_instance.main.identifier
}

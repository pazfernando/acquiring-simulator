output "vpc_id" {
  value = aws_vpc.this.id
}

output "vpc_cidr" {
  value = aws_vpc.this.cidr_block
}

output "public_subnet_ids" {
  value = aws_subnet.public[*].id
}

output "private_subnet_ids" {
  value = aws_subnet.private[*].id
}

output "alb_security_group_id" {
  value = aws_security_group.alb.id
}

output "app_security_group_id" {
  value = aws_security_group.app.id
  depends_on = [
    aws_route_table_association.public,
    aws_vpc_security_group_egress_rule.app_to_https,
    aws_vpc_security_group_egress_rule.app_to_db,
    aws_vpc_security_group_ingress_rule.app_from_alb,
    aws_vpc_security_group_ingress_rule.db_from_app,
    aws_vpc_endpoint.interface,
  ]
}

output "db_security_group_id" {
  value = aws_security_group.db.id
}

output "flow_log_group_name" {
  value = aws_cloudwatch_log_group.flow.name
}

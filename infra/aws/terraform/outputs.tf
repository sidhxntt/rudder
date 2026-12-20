# Everything infra/aws/scripts/bootstrap-platform.sh needs. None of these
# values is a credential.

output "cluster_name" {
  value = aws_eks_cluster.rudder.name
}

output "cluster_region" {
  value = var.region
}

output "cluster_arn" {
  value = aws_eks_cluster.rudder.arn
}

output "cluster_endpoint" {
  value     = aws_eks_cluster.rudder.endpoint
  sensitive = true
}

# RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR. It covers the control-plane
# subnets only (see network.tf), never a /32 that an upgrade would invalidate.
output "control_plane_endpoint_cidr" {
  value = local.control_plane_cidr
}

output "ecr_registry" {
  value = "${local.account_id}.dkr.ecr.${var.region}.amazonaws.com"
}

# RUDDER_REGISTRY. Per-service repositories are created below this prefix.
output "ecr_repository_prefix" {
  value = "${local.account_id}.dkr.ecr.${var.region}.amazonaws.com/rudder"
}

output "control_plane_repository_url" {
  value = aws_ecr_repository.control_plane.repository_url
}

output "backup_bucket" {
  value = aws_s3_bucket.backups.bucket
}

output "dns_zone_id" {
  value = aws_route53_zone.rudder.zone_id
}

output "dns_name_servers" {
  value = aws_route53_zone.rudder.name_servers
}

output "runtime_role_arn" {
  value = aws_iam_role.runtime.arn
}

output "backup_role_arn" {
  value = aws_iam_role.backup.arn
}

output "backup_identity_broker_role_arn" {
  value = aws_iam_role.backup_identity_broker.arn
}

output "cert_manager_role_arn" {
  value = aws_iam_role.cert_manager.arn
}

output "external_dns_role_arn" {
  value = aws_iam_role.external_dns.arn
}

output "secret_sync_role_arn" {
  value = aws_iam_role.secret_sync.arn
}

output "control_plane_runtime_secret_name" {
  value = aws_secretsmanager_secret.control_plane_runtime.name
}

output "control_plane_runtime_secret_arn" {
  value = aws_secretsmanager_secret.control_plane_runtime.arn
}

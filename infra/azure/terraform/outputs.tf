# Everything infra/azure/scripts/bootstrap-platform.sh needs. No output holds
# a credential: there is no kubeconfig, storage key, client secret or
# connection string anywhere in this root.

output "tenant_id" {
  value = data.azurerm_client_config.current.tenant_id
}

output "resource_group_name" {
  value = azurerm_resource_group.rudder.name
}

output "location" {
  value = azurerm_resource_group.rudder.location
}

output "cluster_name" {
  value = azurerm_kubernetes_cluster.rudder.name
}

output "node_resource_group" {
  value = azurerm_kubernetes_cluster.rudder.node_resource_group
}

output "oidc_issuer_url" {
  value = azurerm_kubernetes_cluster.rudder.oidc_issuer_url
}

output "registry" {
  description = "RUDDER_REGISTRY: the ACR login server plus the rudder repository prefix."
  value       = "${azurerm_container_registry.rudder.login_server}/rudder"
}

output "registry_name" {
  value = azurerm_container_registry.rudder.name
}

output "backup_storage_account" {
  value = azurerm_storage_account.backups.name
}

output "backup_container" {
  value = azurerm_storage_container.backups.name
}

output "backup_identity_name" {
  value = azurerm_user_assigned_identity.backup.name
}

output "backup_client_id" {
  value = azurerm_user_assigned_identity.backup.client_id
}

output "runtime_client_id" {
  value = azurerm_user_assigned_identity.runtime.client_id
}

output "backup_identity_broker_client_id" {
  value = azurerm_user_assigned_identity.backup_identity_broker.client_id
}

output "cert_manager_client_id" {
  value = azurerm_user_assigned_identity.cert_manager.client_id
}

output "external_dns_client_id" {
  value = azurerm_user_assigned_identity.external_dns.client_id
}

output "secret_sync_client_id" {
  value = azurerm_user_assigned_identity.secret_sync.client_id
}

output "dns_zone_name" {
  value = azurerm_dns_zone.rudder.name
}

output "dns_name_servers" {
  value = azurerm_dns_zone.rudder.name_servers
}

output "key_vault_name" {
  value = azurerm_key_vault.rudder.name
}

output "key_vault_uri" {
  value = azurerm_key_vault.rudder.vault_uri
}

output "control_plane_runtime_secret_name" {
  description = "Key Vault secret the operator creates out of band; Terraform never writes it."
  value       = "rudder-control-plane-runtime"
}

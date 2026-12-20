# ACR Basic bills a fixed amount per day for as long as the registry exists,
# even when it is idle and empty. scripts/azure-leftovers.sh lists it with its
# size. Images are pushed by the control plane's in-cluster BuildKit client
# with a short-lived Entra token (AcrPush on the runtime identity, identity.tf);
# no admin user or repository-scoped token exists.
resource "azurerm_container_registry" "rudder" {
  name                = local.registry_name
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  sku                 = "Basic"
  admin_enabled       = false
  tags                = local.tags
}

# Nodes pull release images with the AKS-created kubelet identity, the
# equivalent of the GKE node service account's Artifact Registry reader role.
resource "azurerm_role_assignment" "kubelet_acr_pull" {
  scope                            = azurerm_container_registry.rudder.id
  role_definition_name             = "AcrPull"
  principal_id                     = azurerm_kubernetes_cluster.rudder.kubelet_identity[0].object_id
  skip_service_principal_aad_check = true
}

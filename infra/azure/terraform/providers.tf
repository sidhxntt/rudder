provider "azurerm" {
  subscription_id = var.subscription_id

  # Shared-key access is disabled on every storage account this root creates
  # (storage.tf), so the provider must use Microsoft Entra ID for any storage
  # data-plane call. The backups container itself is created through Azure
  # Resource Manager (storage_account_id), which needs no data-plane role.
  storage_use_azuread = true

  # The azurerm 5.x default registers no resource providers. Register exactly
  # the ones this root uses, the Azure equivalent of the explicit API list in
  # infra/gcp/terraform/services.tf. Registration is free and is never undone
  # on destroy.
  resource_providers_to_register = [
    "Microsoft.Authorization",
    "Microsoft.Consumption",
    "Microsoft.ContainerRegistry",
    "Microsoft.ContainerService",
    "Microsoft.KeyVault",
    "Microsoft.ManagedIdentity",
    "Microsoft.Network",
    "Microsoft.Storage",
  ]

  features {
    resource_group {
      # Refuse to delete a resource group that still holds resources Terraform
      # does not know about, for example a disk or public IP that Kubernetes
      # created. Those must be found (scripts/azure-leftovers.sh) and removed
      # deliberately, not swept away with the group.
      prevent_deletion_if_contains_resources = true
    }

    key_vault {
      # Purge protection is off (identity.tf), so a destroy may purge the
      # soft-deleted vault. Teardown then completes and the vault name is free
      # for the next resume instead of being blocked for the retention period.
      purge_soft_delete_on_destroy    = true
      recover_soft_deleted_key_vaults = true
    }
  }
}

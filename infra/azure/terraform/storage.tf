resource "azurerm_storage_account" "backups" {
  name                     = local.storage_account_name
  location                 = azurerm_resource_group.rudder.location
  resource_group_name      = azurerm_resource_group.rudder.name
  account_kind             = "StorageV2"
  account_tier             = "Standard"
  account_replication_type = "LRS"

  # No account keys and no SAS: CloudNativePG reaches the container with the
  # backup identity through Entra Workload ID (azureCredentials
  # .inheritFromAzureAD), and nothing else needs access.
  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  https_traffic_only_enabled      = true
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false

  blob_properties {
    # Versioning keeps overwritten and deleted backup objects as noncurrent
    # versions, which the management policy below expires.
    versioning_enabled = true

    delete_retention_policy {
      days = 7
    }

    container_delete_retention_policy {
      days = 7
    }
  }

  tags = local.tags
}

# Created through Azure Resource Manager (storage_account_id), so neither
# Terraform nor the operator needs a blob data-plane role for it.
resource "azurerm_storage_container" "backups" {
  name                  = "backups"
  storage_account_id    = azurerm_storage_account.backups.id
  container_access_type = "private"
}

# CloudNativePG writes every backup and WAL object below
# https://<account>.blob.core.windows.net/backups/rudder/<namespace>/<cluster>
# (destinationPath = destination_root + /rudder/<ns>/<cluster>). Blob
# lifecycle prefixes start with the container name, so the prefix is
# "backups/rudder/". A different prefix would never match, which is the bug
# the GCP root once had.
resource "azurerm_storage_management_policy" "backups" {
  storage_account_id = azurerm_storage_account.backups.id

  rule {
    name    = "expire-noncurrent-backup-versions"
    enabled = true

    filters {
      blob_types   = ["blockBlob"]
      prefix_match = ["backups/rudder/"]
    }

    actions {
      version {
        delete_after_days_since_creation = var.backup_retention_days
      }
    }
  }
}

# Deletion guard for backup data, the equivalent of force_destroy = false on
# the GCS bucket. Locks act on Azure Resource Manager only, so CNPG can still
# write and prune blobs.
resource "azurerm_management_lock" "storage" {
  count = var.deletion_protection ? 1 : 0

  name       = "${local.storage_account_name}-cannot-delete"
  scope      = azurerm_storage_account.backups.id
  lock_level = "CanNotDelete"
  notes      = "Rudder backup deletion guard. Remove with -var deletion_protection=false before a planned teardown."
}

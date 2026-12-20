data "azurerm_client_config" "current" {}

# ---- user-assigned managed identities (UAMIs) ------------------------------
# One identity per job, mirroring the separate Google service accounts in
# infra/gcp/terraform/identity.tf. None of them has a secret: each is reached
# only through a federated identity credential (FIC) on a Kubernetes
# ServiceAccount token issued by this cluster's OIDC issuer.

# AKS control-plane identity. Pre-created so its subnet grant exists before
# the cluster is created (cluster.tf depends on it).
resource "azurerm_user_assigned_identity" "cluster" {
  name                = "${var.cluster_name}-control-plane"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}

resource "azurerm_user_assigned_identity" "runtime" {
  name                = "rudder-runtime"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}

# CloudNativePG backup identity. It has no static FIC: the backup identity
# broker adds one per environment (rudder-<sha256(namespace/sa)[:16]>), up to
# Azure's limit of 20 FICs per managed identity.
resource "azurerm_user_assigned_identity" "backup" {
  name                = "rudder-backup"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}

# Deliberately separate from the runtime identity. It owns only the small
# permission to add and remove FICs on the backup identity.
resource "azurerm_user_assigned_identity" "backup_identity_broker" {
  name                = "rudder-backup-identity-broker"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}

resource "azurerm_user_assigned_identity" "cert_manager" {
  name                = "rudder-cert-manager"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}

resource "azurerm_user_assigned_identity" "external_dns" {
  name                = "rudder-external-dns"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}

resource "azurerm_user_assigned_identity" "secret_sync" {
  name                = "rudder-secret-sync"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}

# ---- static federated identity credentials for platform ServiceAccounts ----
# ServiceAccount names match infra/azure/kubernetes/*.yaml and the Helm
# releases in infra/azure/scripts/bootstrap-platform.sh. The audience is the
# fixed Entra token-exchange audience that Workload ID projects into Pods.
locals {
  workload_identity_audience = "api://AzureADTokenExchange"

  platform_federations = {
    runtime = {
      identity_id = azurerm_user_assigned_identity.runtime.id
      subject     = "system:serviceaccount:rudder-system:rudder-control-plane"
    }
    backup_identity_broker = {
      identity_id = azurerm_user_assigned_identity.backup_identity_broker.id
      subject     = "system:serviceaccount:rudder-system:rudder-backup-identity-broker"
    }
    cert_manager = {
      identity_id = azurerm_user_assigned_identity.cert_manager.id
      subject     = "system:serviceaccount:cert-manager:cert-manager"
    }
    external_dns = {
      identity_id = azurerm_user_assigned_identity.external_dns.id
      subject     = "system:serviceaccount:external-dns:external-dns"
    }
    secret_sync = {
      identity_id = azurerm_user_assigned_identity.secret_sync.id
      subject     = "system:serviceaccount:rudder-system:rudder-secret-sync"
    }
  }
}

resource "azurerm_federated_identity_credential" "platform" {
  for_each = local.platform_federations

  name                      = "rudder-${replace(each.key, "_", "-")}"
  user_assigned_identity_id = each.value.identity_id
  issuer                    = azurerm_kubernetes_cluster.rudder.oidc_issuer_url
  subject                   = each.value.subject
  audience                  = [local.workload_identity_audience]
}

# ---- role assignments ------------------------------------------------------

# The control-plane identity joins node NICs and the load balancer to the
# node subnet.
resource "azurerm_role_assignment" "cluster_subnet_network_contributor" {
  scope                            = azurerm_subnet.nodes.id
  role_definition_name             = "Network Contributor"
  principal_id                     = azurerm_user_assigned_identity.cluster.principal_id
  skip_service_principal_aad_check = true
}

# The control plane pushes images through its in-cluster BuildKit client
# (registry_credentials() exchanges this identity's Entra token for an ACR
# refresh token). Unlike GKE there is no separate publisher identity; see the
# design's Risks table. Scoped to the one registry.
resource "azurerm_role_assignment" "runtime_acr_push" {
  scope                            = azurerm_container_registry.rudder.id
  role_definition_name             = "AcrPush"
  principal_id                     = azurerm_user_assigned_identity.runtime.principal_id
  skip_service_principal_aad_check = true
}

# CNPG/Barman creates, lists, replaces and prunes backup and WAL blobs. The
# grant is scoped to the backups container, not the account.
resource "azurerm_role_assignment" "backup_blob_contributor" {
  scope                            = azurerm_storage_container.backups.id
  role_definition_name             = "Storage Blob Data Contributor"
  principal_id                     = azurerm_user_assigned_identity.backup.principal_id
  skip_service_principal_aad_check = true
}

# Azure custom roles cannot list a single resource as an assignable scope, so
# the definition is assignable in this resource group only, and the one
# assignment below is scoped to the backup identity itself. The broker can
# read, add and delete FICs on rudder-backup and nothing else. It deletes only
# FICs it created (deterministic name, this cluster's issuer): a deleted
# environment's, when the control plane unbinds it, or a stale one when the
# identity is at Azure's 20-FIC cap. It cannot create identities or grant
# roles. No control-plane or node identity holds this role.
resource "azurerm_role_definition" "backup_identity_broker" {
  name        = "Rudder backup identity broker (${var.cluster_name})"
  scope       = azurerm_resource_group.rudder.id
  description = "Read, add and delete federated identity credentials on the dedicated CloudNativePG backup identity."

  permissions {
    actions = [
      "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials/read",
      "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials/write",
      "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials/delete",
    ]
    not_actions = []
  }

  assignable_scopes = [azurerm_resource_group.rudder.id]
}

resource "azurerm_role_assignment" "backup_identity_broker_fic_writer" {
  scope                            = azurerm_user_assigned_identity.backup.id
  role_definition_id               = azurerm_role_definition.backup_identity_broker.role_definition_resource_id
  principal_id                     = azurerm_user_assigned_identity.backup_identity_broker.principal_id
  skip_service_principal_aad_check = true
}

# cert-manager writes DNS-01 TXT records in Rudder's delegated zone only.
resource "azurerm_role_assignment" "cert_manager_dns_zone_contributor" {
  scope                            = azurerm_dns_zone.rudder.id
  role_definition_name             = "DNS Zone Contributor"
  principal_id                     = azurerm_user_assigned_identity.cert_manager.principal_id
  skip_service_principal_aad_check = true
}

# ExternalDNS mutates records in the one delegated zone.
resource "azurerm_role_assignment" "external_dns_dns_zone_contributor" {
  scope                            = azurerm_dns_zone.rudder.id
  role_definition_name             = "DNS Zone Contributor"
  principal_id                     = azurerm_user_assigned_identity.external_dns.principal_id
  skip_service_principal_aad_check = true
}

# ExternalDNS discovers its zone by listing the zones in this resource group.
# The ExternalDNS Azure tutorial grants Reader on the group for that; this
# custom role grants only DNS zone read, the equivalent of the GCP root's
# project-wide roles/dns.reader. Mutation stays limited to the zone above.
resource "azurerm_role_definition" "dns_zone_reader" {
  name        = "Rudder DNS zone reader (${var.cluster_name})"
  scope       = azurerm_resource_group.rudder.id
  description = "List and read Azure DNS zones in the Rudder resource group."

  permissions {
    actions = [
      "Microsoft.Network/dnsZones/read",
    ]
    not_actions = []
  }

  assignable_scopes = [azurerm_resource_group.rudder.id]
}

resource "azurerm_role_assignment" "external_dns_zone_reader" {
  scope                            = azurerm_resource_group.rudder.id
  role_definition_id               = azurerm_role_definition.dns_zone_reader.role_definition_resource_id
  principal_id                     = azurerm_user_assigned_identity.external_dns.principal_id
  skip_service_principal_aad_check = true
}

# External Secrets reads the runtime secret through this identity. The vault
# holds only that secret, so a vault-scoped reader grant is the same blast
# radius as the GCP per-secret binding.
resource "azurerm_role_assignment" "secret_sync_key_vault_secrets_user" {
  scope                            = azurerm_key_vault.rudder.id
  role_definition_name             = "Key Vault Secrets User"
  principal_id                     = azurerm_user_assigned_identity.secret_sync.principal_id
  skip_service_principal_aad_check = true
}

# Operators. Local accounts are disabled, so kubectl access exists only
# through this Azure RBAC grant. Operators also set and rotate the runtime
# secret, which needs a Key Vault data-plane role on an RBAC vault.
resource "azurerm_role_assignment" "operator_cluster_admin" {
  for_each = toset(var.operator_principal_ids)

  scope                = azurerm_kubernetes_cluster.rudder.id
  role_definition_name = "Azure Kubernetes Service RBAC Cluster Admin"
  principal_id         = each.value
}

resource "azurerm_role_assignment" "operator_key_vault_secrets_officer" {
  for_each = toset(var.operator_principal_ids)

  scope                = azurerm_key_vault.rudder.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = each.value
}

# ---- runtime secret store ----------------------------------------------------

# Key Vault with Azure RBAC. Terraform creates the vault but never a secret:
# Azure has no empty secret container like Secret Manager, and a value set
# here would land in Terraform state. Operators add the JSON secret
# rudder-control-plane-runtime out of band (docs/aks-operations.md).
#
# purge_protection_enabled = false is deliberate. With purge protection on, a
# deleted vault cannot be purged until soft_delete_retention_days pass, so a
# same-day teardown could not finish and the name would stay blocked. The
# 7-day soft-delete window still protects against an accidental delete.
resource "azurerm_key_vault" "rudder" {
  name                          = local.key_vault_name
  location                      = azurerm_resource_group.rudder.location
  resource_group_name           = azurerm_resource_group.rudder.name
  tenant_id                     = data.azurerm_client_config.current.tenant_id
  sku_name                      = "standard"
  rbac_authorization_enabled    = true
  soft_delete_retention_days    = 7
  purge_protection_enabled      = false
  public_network_access_enabled = true
  tags                          = local.tags
}

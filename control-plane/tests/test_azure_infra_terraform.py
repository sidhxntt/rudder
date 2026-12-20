"""String-level contracts for the Azure (AKS) Terraform root.

These run offline. ``terraform validate`` (CI and the WP4b gates) proves the
root is well formed against the pinned ``hashicorp/azurerm`` schema; these
tests pin the security, cost and isolation choices that validation cannot
see. Nothing here talks to Azure, and no test proves the root applies.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TERRAFORM = REPOSITORY_ROOT / "infra/azure/terraform"


def _tf(name: str) -> str:
    return (TERRAFORM / name).read_text(encoding="utf-8")


def _all_tf() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(TERRAFORM.glob("*.tf")))


def _block(text: str, kind: str, name: str, keyword: str = "resource") -> str:
    marker = f'{keyword} "{kind}" "{name}"' if kind else f'{keyword} "{name}"'
    start = text.index(marker)
    following = [
        index
        for index in (
            text.find("\nresource ", start + 1),
            text.find("\ndata ", start + 1),
            text.find("\nvariable ", start + 1),
            text.find("\noutput ", start + 1),
            text.find("\nlocals ", start + 1),
        )
        if index != -1
    ]
    return text[start : min(following) if following else None]


def _variable(name: str) -> str:
    return _block(_tf("variables.tf"), "", name, keyword="variable")


# ---- versions, provider and backend ------------------------------------------


def test_provider_is_pinned_and_backend_is_partial() -> None:
    versions = _tf("versions.tf")
    assert 'backend "azurerm" {}' in versions
    assert 'source  = "hashicorp/azurerm"' in versions
    assert re.search(r'version\s*=\s*"~> \d+\.0"', versions)
    assert 'required_version = ">= 1.8.0"' in versions

    lock = (TERRAFORM / ".terraform.lock.hcl").read_text(encoding="utf-8")
    assert 'provider "registry.terraform.io/hashicorp/azurerm"' in lock


def test_provider_guards_resource_groups_and_uses_entra_for_storage() -> None:
    providers = _tf("providers.tf")
    assert "subscription_id = var.subscription_id" in providers
    assert "storage_use_azuread = true" in providers
    assert "prevent_deletion_if_contains_resources = true" in providers


# ---- variables ---------------------------------------------------------------


def test_variables_mirror_the_gcp_validations() -> None:
    dns_name = _variable("dns_name")
    assert not re.search(r"^\s*default\s*=", dns_name, re.M)
    assert "\\\\.$" in dns_name

    retention = _variable("backup_retention_days")
    assert "var.backup_retention_days >= 7" in retention

    assert "default     = true" in _variable("deletion_protection")
    assert 'default     = "Free"' in _variable("sku_tier")
    assert 'default     = "loadBalancer"' in _variable("outbound_type")
    assert 'default     = "Standard_D2s_v5"' in _variable("node_vm_size")


def test_api_server_cidrs_have_no_default_and_refuse_the_world() -> None:
    cidrs = _variable("api_authorized_cidrs")
    assert not re.search(r"^\s*default\s*=", cidrs, re.M)
    assert '"0.0.0.0/0"' in cidrs
    assert "length(var.api_authorized_cidrs) > 0" in cidrs


def test_arm_vm_sizes_are_refused() -> None:
    validation = _variable("node_vm_size")
    pattern = re.search(r'regex\("(.+?)", var\.node_vm_size\)', validation)
    assert pattern is not None
    arm = re.compile(pattern.group(1).replace("\\\\", "\\"))
    assert arm.match("Standard_D2ps_v5")
    assert arm.match("Standard_D4pls_v6")
    assert not arm.match("Standard_D2s_v5")
    assert not arm.match("Standard_D2as_v5")


# ---- cluster -----------------------------------------------------------------


def test_cluster_uses_workload_identity_entra_rbac_and_no_local_accounts() -> None:
    cluster = _block(_tf("cluster.tf"), "azurerm_kubernetes_cluster", "rudder")
    assert "oidc_issuer_enabled       = true" in cluster
    assert "workload_identity_enabled = true" in cluster
    assert "local_account_disabled            = true" in cluster
    assert "azure_rbac_enabled = true" in cluster
    assert "authorized_ip_ranges = var.api_authorized_cidrs" in cluster
    assert "sku_tier = var.sku_tier" in cluster
    assert 'automatic_upgrade_channel = "patch"' in cluster
    assert 'node_os_upgrade_channel   = "NodeImage"' in cluster


def test_cluster_enforces_network_policy_with_cilium_overlay() -> None:
    cluster = _block(_tf("cluster.tf"), "azurerm_kubernetes_cluster", "rudder")
    assert 'network_plugin      = "azure"' in cluster
    assert 'network_plugin_mode = "overlay"' in cluster
    assert 'network_data_plane  = "cilium"' in cluster
    assert 'network_policy      = "cilium"' in cluster
    assert "pod_cidr            = var.pods_cidr" in cluster
    assert "service_cidr        = var.services_cidr" in cluster


def test_system_pool_is_the_untainted_default_pool() -> None:
    cluster = _block(_tf("cluster.tf"), "azurerm_kubernetes_cluster", "rudder")
    default_pool = cluster[
        cluster.index("default_node_pool {") : cluster.index("network_profile {")
    ]
    assert 'name                        = "system"' in default_pool
    assert '{ "rudder.pool" = "system" }' in default_pool
    assert "temporary_name_for_rotation" in default_pool
    assert "node_taints" not in default_pool
    assert "only_critical_addons_enabled" not in default_pool
    assert "min_count                   = 1" in default_pool
    assert "max_count                   = 3" in default_pool


def test_platform_pool_is_tainted_and_workloads_pool_is_optional() -> None:
    cluster = _tf("cluster.tf")
    platform = _block(cluster, "azurerm_kubernetes_cluster_node_pool", "platform")
    assert 'mode                        = "User"' in platform
    assert '{ "rudder.pool" = "platform" }' in platform
    assert 'node_taints                 = ["rudder.pool=platform:NoSchedule"]' in platform
    assert "max_count                   = 3" in platform

    workloads = _block(cluster, "azurerm_kubernetes_cluster_node_pool", "workloads")
    assert "count = var.enable_workloads_pool ? 1 : 0" in workloads
    assert '{ "rudder.pool" = "workloads" }' in workloads
    assert "node_taints" not in workloads
    assert "max_count                   = 5" in workloads
    disk = re.search(r"os_disk_size_gb\s+=\s+(\d+)", workloads)
    assert disk is not None and int(disk.group(1)) >= 50, "BuildKit cache needs >= 50 GiB"


def test_cluster_identity_can_join_the_node_subnet_before_create() -> None:
    cluster = _block(_tf("cluster.tf"), "azurerm_kubernetes_cluster", "rudder")
    assert 'type         = "UserAssigned"' in cluster
    assert "azurerm_role_assignment.cluster_subnet_network_contributor" in cluster


# ---- deletion guards -----------------------------------------------------------


def test_locks_guard_the_cluster_and_storage_only_and_follow_the_flag() -> None:
    text = _all_tf()
    locks = re.findall(r'resource "azurerm_management_lock" "(\w+)"', text)
    assert sorted(locks) == ["cluster", "storage"]

    cluster_lock = _block(_tf("cluster.tf"), "azurerm_management_lock", "cluster")
    storage_lock = _block(_tf("storage.tf"), "azurerm_management_lock", "storage")
    for lock, scope in (
        (cluster_lock, "azurerm_kubernetes_cluster.rudder.id"),
        (storage_lock, "azurerm_storage_account.backups.id"),
    ):
        assert "count = var.deletion_protection ? 1 : 0" in lock
        assert 'lock_level = "CanNotDelete"' in lock
        assert f"scope      = {scope}" in lock

    # A lock on the zone would be inherited by record sets and stop ExternalDNS
    # and cert-manager from deleting records.
    assert "azurerm_dns_zone.rudder.id\n  lock_level" not in text
    assert "ReadOnly" not in text


# ---- registry and storage --------------------------------------------------------


def test_registry_is_basic_without_admin_user() -> None:
    registry = _block(_tf("registry.tf"), "azurerm_container_registry", "rudder")
    assert 'sku                 = "Basic"' in registry
    assert "admin_enabled       = false" in registry
    pull = _block(_tf("registry.tf"), "azurerm_role_assignment", "kubelet_acr_pull")
    assert '"AcrPull"' in pull
    assert "kubelet_identity[0].object_id" in pull


def test_backup_storage_has_no_shared_keys_and_versioning() -> None:
    account = _block(_tf("storage.tf"), "azurerm_storage_account", "backups")
    assert "shared_access_key_enabled       = false" in account
    assert 'min_tls_version                 = "TLS1_2"' in account
    assert "allow_nested_items_to_be_public = false" in account
    assert 'account_replication_type = "LRS"' in account
    assert 'account_kind             = "StorageV2"' in account
    assert "versioning_enabled = true" in account
    assert "delete_retention_policy" in account

    container = _block(_tf("storage.tf"), "azurerm_storage_container", "backups")
    assert 'name                  = "backups"' in container
    assert 'container_access_type = "private"' in container


def test_backup_lifecycle_prefix_matches_the_cnpg_layout() -> None:
    """CNPG writes below <container>/rudder/<namespace>/<cluster>."""

    policy = _block(_tf("storage.tf"), "azurerm_storage_management_policy", "backups")
    assert 'prefix_match = ["backups/rudder/"]' in policy
    assert "delete_after_days_since_creation = var.backup_retention_days" in policy
    assert "cnpg/" not in policy


# ---- identity ------------------------------------------------------------------


def test_platform_service_accounts_federate_with_the_exchange_audience() -> None:
    identity = _tf("identity.tf")
    assert 'workload_identity_audience = "api://AzureADTokenExchange"' in identity
    for subject in (
        "system:serviceaccount:rudder-system:rudder-control-plane",
        "system:serviceaccount:rudder-system:rudder-backup-identity-broker",
        "system:serviceaccount:cert-manager:cert-manager",
        "system:serviceaccount:external-dns:external-dns",
        "system:serviceaccount:rudder-system:rudder-secret-sync",
    ):
        assert f'"{subject}"' in identity
    fic = _block(identity, "azurerm_federated_identity_credential", "platform")
    assert "issuer                    = azurerm_kubernetes_cluster.rudder.oidc_issuer_url" in fic
    assert "audience                  = [local.workload_identity_audience]" in fic


def test_backup_identity_has_no_static_federation() -> None:
    """The broker adds per-environment FICs; Terraform adds none."""

    identity = _tf("identity.tf")
    federations = identity[identity.index("platform_federations = {") :]
    federations = federations[: federations.index("\n  }\n}")]
    assert "azurerm_user_assigned_identity.backup.id" not in federations
    assert "azurerm_user_assigned_identity.backup_identity_broker.id" in federations


def test_broker_role_only_reads_writes_and_deletes_fics_on_the_backup_identity() -> None:
    identity = _tf("identity.tf")
    role = _block(identity, "azurerm_role_definition", "backup_identity_broker")
    actions = re.findall(r'"(Microsoft\.[^"]+)"', role)
    # delete: environment deletion unbinds, and the cap reclaim removes stale FICs.
    assert actions == [
        "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials/read",
        "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials/write",
        "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials/delete",
    ]
    assignment = _block(identity, "azurerm_role_assignment", "backup_identity_broker_fic_writer")
    assert (
        "scope                            = azurerm_user_assigned_identity.backup.id" in assignment
    )
    assert "azurerm_user_assigned_identity.backup_identity_broker.principal_id" in assignment


@pytest.mark.parametrize(
    ("assignment", "role", "scope"),
    [
        ("runtime_acr_push", '"AcrPush"', "azurerm_container_registry.rudder.id"),
        (
            "backup_blob_contributor",
            '"Storage Blob Data Contributor"',
            "azurerm_storage_container.backups.id",
        ),
        (
            "cert_manager_dns_zone_contributor",
            '"DNS Zone Contributor"',
            "azurerm_dns_zone.rudder.id",
        ),
        (
            "external_dns_dns_zone_contributor",
            '"DNS Zone Contributor"',
            "azurerm_dns_zone.rudder.id",
        ),
        (
            "secret_sync_key_vault_secrets_user",
            '"Key Vault Secrets User"',
            "azurerm_key_vault.rudder.id",
        ),
    ],
)
def test_role_assignments_are_narrowly_scoped(assignment: str, role: str, scope: str) -> None:
    block = _block(_tf("identity.tf"), "azurerm_role_assignment", assignment)
    assert role in block
    assert f"= {scope}\n" in block


def test_key_vault_uses_rbac_and_can_be_torn_down_the_same_day() -> None:
    vault = _block(_tf("identity.tf"), "azurerm_key_vault", "rudder")
    assert "rbac_authorization_enabled    = true" in vault
    assert "soft_delete_retention_days    = 7" in vault
    assert "purge_protection_enabled      = false" in vault
    assert "azurerm_key_vault_secret" not in _all_tf()


# ---- cost guard ------------------------------------------------------------------


def test_budget_is_subscription_scoped_and_covers_the_node_resource_group() -> None:
    monitoring = _tf("monitoring.tf")
    assert "azurerm_consumption_budget_resource_group" not in _all_tf()
    budget = _block(monitoring, "azurerm_consumption_budget_subscription", "rudder")
    assert 'subscription_id = "/subscriptions/${var.subscription_id}"' in budget
    assert 'name     = "ResourceGroupName"' in budget
    assert "azurerm_resource_group.rudder.name" in budget
    assert "azurerm_kubernetes_cluster.rudder.node_resource_group" in budget
    assert "toset([50, 90, 100])" in budget
    assert "amount          = var.monthly_budget_amount" in budget


def test_no_log_analytics_workspace_by_default() -> None:
    text = _all_tf()
    assert "azurerm_log_analytics_workspace" not in text
    assert "oms_agent" not in text


# ---- no static credentials anywhere -------------------------------------------------


def test_no_credential_is_created_or_output() -> None:
    text = _all_tf()
    for forbidden in (
        "client_secret",
        "primary_access_key",
        "secondary_access_key",
        "connection_string",
        "kube_config",
        "kube_admin_config",
        "azuread_application_password",
        "admin_password",
    ):
        assert forbidden not in text, forbidden
    outputs = _tf("outputs.tf")
    assert "sensitive" not in outputs


def test_tfvars_example_carries_no_real_values() -> None:
    example = (TERRAFORM / "envs/production.tfvars.example").read_text(encoding="utf-8")
    assert 'subscription_id     = "00000000-0000-0000-0000-000000000000"' in example
    assert "example.com" in example
    gitignore = (REPOSITORY_ROOT / "infra/azure/.gitignore").read_text(encoding="utf-8")
    assert "terraform/*.tfstate" in gitignore
    assert "terraform/.terraform/" in gitignore

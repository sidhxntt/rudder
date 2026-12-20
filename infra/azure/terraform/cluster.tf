# Implemented (terraform validate, contract tests), not Verified: no paid
# `terraform apply` of this root has been run. See docs/aks-operations.md.

resource "azurerm_kubernetes_cluster" "rudder" {
  name                = var.cluster_name
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  dns_prefix          = var.cluster_name
  kubernetes_version  = var.kubernetes_version

  # Free: no control-plane charge and no uptime SLA. Nodes, disks, the
  # Standard Load Balancer and public IPs bill regardless of this tier.
  sku_tier = var.sku_tier

  # Entra Workload ID, the equivalent of GKE Workload Identity. Platform
  # ServiceAccounts federate to user-assigned identities (identity.tf), and
  # the backup broker adds one federated credential per environment.
  oidc_issuer_enabled       = true
  workload_identity_enabled = true

  # Operator access uses Microsoft Entra ID and Azure RBAC (kubelogin). No
  # static admin kubeconfig or client certificate exists: local accounts are
  # disabled, the equivalent of the GKE DNS endpoint with Google IAM only.
  local_account_disabled            = true
  role_based_access_control_enabled = true

  azure_active_directory_role_based_access_control {
    tenant_id          = data.azurerm_client_config.current.tenant_id
    azure_rbac_enabled = true
  }

  # The API server stays public but only answers the operator CIDRs. Pods
  # reach it through the in-cluster kubernetes Service.
  api_server_access_profile {
    authorized_ip_ranges = var.api_authorized_cidrs
  }

  # Mirrors the GKE REGULAR release channel and node auto-upgrade: patch
  # releases of the chosen minor version and weekly node images.
  automatic_upgrade_channel = "patch"
  node_os_upgrade_channel   = "NodeImage"

  # azurerm 5.x requires this block. Manual keeps the three explicit pools
  # below instead of AKS node auto-provisioning (Karpenter).
  node_provisioning_profile {
    mode = "Manual"
  }

  # A pre-created user-assigned control-plane identity, so its Network
  # Contributor grant on the node subnet exists before the cluster does.
  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.cluster.id]
  }

  # System pool. It stays untainted: CoreDNS, the workload identity webhook,
  # Cilium and other AKS add-ons carry no Rudder tolerations. Platform
  # services are isolated on the tainted platform pool below.
  default_node_pool {
    name                        = "system"
    temporary_name_for_rotation = "systemtmp"
    vm_size                     = var.node_vm_size
    vnet_subnet_id              = azurerm_subnet.nodes.id
    os_disk_size_gb             = 32
    auto_scaling_enabled        = true
    node_count                  = 1
    min_count                   = 1
    max_count                   = 3
    node_labels                 = { "rudder.pool" = "system" }
    tags                        = local.tags

    upgrade_settings {
      max_surge = "1"
    }
  }

  # Azure CNI Overlay powered by Cilium. Rudder's per-environment
  # NetworkPolicy is a security boundary, so the Cilium dataplane enforces it
  # (the equivalent of GKE Calico).
  network_profile {
    network_plugin      = "azure"
    network_plugin_mode = "overlay"
    network_data_plane  = "cilium"
    network_policy      = "cilium"
    pod_cidr            = var.pods_cidr
    service_cidr        = var.services_cidr
    dns_service_ip      = cidrhost(var.services_cidr, 10)
    load_balancer_sku   = "standard"
    outbound_type       = var.outbound_type
  }

  tags = local.tags

  lifecycle {
    # The cluster autoscaler owns the live node count.
    ignore_changes = [default_node_pool[0].node_count]
  }

  depends_on = [
    azurerm_role_assignment.cluster_subnet_network_contributor,
    azurerm_subnet_nat_gateway_association.nodes,
  ]
}

resource "azurerm_kubernetes_cluster_node_pool" "platform" {
  name                        = "platform"
  kubernetes_cluster_id       = azurerm_kubernetes_cluster.rudder.id
  mode                        = "User"
  temporary_name_for_rotation = "platformtmp"
  vm_size                     = var.node_vm_size
  vnet_subnet_id              = azurerm_subnet.nodes.id
  os_disk_size_gb             = 32
  auto_scaling_enabled        = true
  node_count                  = 1
  min_count                   = 1
  max_count                   = 3
  node_labels                 = { "rudder.pool" = "platform" }
  node_taints                 = ["rudder.pool=platform:NoSchedule"]
  tags                        = local.tags

  upgrade_settings {
    max_surge = "1"
  }

  lifecycle {
    ignore_changes = [node_count]
  }
}

resource "azurerm_kubernetes_cluster_node_pool" "workloads" {
  # Customer releases and the in-cluster BuildKit builder run here, never on
  # the platform pool. Untainted, as on GKE. The 64 GiB OS disk holds the
  # BuildKit emptyDir cache (20Gi limit, infra/kubernetes/buildkit) plus images.
  count = var.enable_workloads_pool ? 1 : 0

  name                        = "workloads"
  kubernetes_cluster_id       = azurerm_kubernetes_cluster.rudder.id
  mode                        = "User"
  temporary_name_for_rotation = "workloadstmp"
  vm_size                     = var.node_vm_size
  vnet_subnet_id              = azurerm_subnet.nodes.id
  os_disk_size_gb             = 64
  auto_scaling_enabled        = true
  node_count                  = 1
  min_count                   = 1
  max_count                   = 5
  node_labels                 = { "rudder.pool" = "workloads" }
  tags                        = local.tags

  upgrade_settings {
    max_surge = "1"
  }

  lifecycle {
    ignore_changes = [node_count]
  }
}

# Deletion guard. Azure has no deletion_protection flag on AKS, so a
# CanNotDelete management lock plays that role. It blocks deleting the
# cluster and its child agent pools; scaling and upgrades are updates and
# still work. Teardown first applies deletion_protection=false (see
# docs/aks-operations.md).
resource "azurerm_management_lock" "cluster" {
  count = var.deletion_protection ? 1 : 0

  name       = "${var.cluster_name}-cannot-delete"
  scope      = azurerm_kubernetes_cluster.rudder.id
  lock_level = "CanNotDelete"
  notes      = "Rudder deletion guard. Remove with -var deletion_protection=false before a planned teardown."
}

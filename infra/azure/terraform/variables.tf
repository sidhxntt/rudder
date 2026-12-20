variable "subscription_id" {
  description = "Azure subscription that owns the shared Rudder platform."
  type        = string

  validation {
    condition     = can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", var.subscription_id))
    error_message = "subscription_id must be a lowercase subscription GUID."
  }
}

variable "location" {
  description = "Azure region for every Rudder resource."
  type        = string
  default     = "centralindia"
}

variable "resource_group_name" {
  description = "Resource group that holds the Rudder foundation. AKS creates its own node resource group (MC_*) next to it."
  type        = string
  default     = "rudder-aks-rg"
}

variable "cluster_name" {
  description = "Name of the shared, attach-mode Rudder AKS cluster."
  type        = string
  default     = "rudder-aks"
}

variable "network_name" {
  description = "Dedicated virtual network for AKS."
  type        = string
  default     = "rudder-aks-vnet"
}

variable "deletion_protection" {
  description = "Put CanNotDelete management locks on the AKS cluster and the backups storage account."
  type        = bool
  default     = true
}

variable "subnet_cidr" {
  description = "Address space of the VNet and its node subnet. With Azure CNI Overlay only nodes take addresses from it."
  type        = string
  default     = "10.80.0.0/20"
}

variable "pods_cidr" {
  description = "Azure CNI Overlay Pod range. It is private to the cluster and must not overlap the VNet."
  type        = string
  default     = "10.96.0.0/14"
}

variable "services_cidr" {
  description = "Kubernetes Service range. The cluster DNS Service takes the tenth address."
  type        = string
  default     = "10.112.0.0/20"
}

variable "node_vm_size" {
  description = "VM size for every node pool. Must be an x86 (amd64) size; the default mirrors e2-standard-2 (2 vCPU, 8 GiB)."
  type        = string
  default     = "Standard_D2s_v5"

  # Rudder's control-plane image is linux/amd64 (docs/gke-operations.md, Image
  # architecture). Azure Arm (Ampere/Cobalt) sizes carry a "p" in the feature
  # letters after the vCPU count, for example Standard_D2ps_v5 or
  # Standard_D2pls_v6. Refuse them here.
  validation {
    condition     = !can(regex("^Standard_[A-Za-z]+[0-9]+[a-z]*p[a-z]*_v[0-9]+$", var.node_vm_size))
    error_message = "node_vm_size must be an x86 (amd64) VM size; Arm sizes (a \"p\" after the vCPU count, for example Standard_D2ps_v5) cannot run Rudder's linux/amd64 images."
  }
}

variable "kubernetes_version" {
  description = "AKS Kubernetes version. null lets AKS pick its current default."
  type        = string
  default     = null
}

variable "sku_tier" {
  description = "AKS control-plane tier. Free has no control-plane charge and no SLA; Standard bills per cluster hour."
  type        = string
  default     = "Free"

  validation {
    condition     = contains(["Free", "Standard"], var.sku_tier)
    error_message = "sku_tier must be Free or Standard."
  }
}

variable "outbound_type" {
  description = "AKS egress. loadBalancer reuses the Standard Load Balancer (cheapest); userAssignedNATGateway adds a NAT gateway and its public IP."
  type        = string
  default     = "loadBalancer"

  validation {
    condition     = contains(["loadBalancer", "userAssignedNATGateway"], var.outbound_type)
    error_message = "outbound_type must be loadBalancer or userAssignedNATGateway."
  }
}

variable "enable_workloads_pool" {
  description = "Create the workloads user pool for customer releases and BuildKit. There is no GKE-style aggregate quota blocking it, but preflight-aks.sh still checks regional vCPU quota."
  type        = bool
  default     = true
}

variable "api_authorized_cidrs" {
  description = "CIDRs allowed to reach the public AKS API server. Use the operator's egress address(es); there is no default."
  type        = list(string)

  validation {
    condition     = length(var.api_authorized_cidrs) > 0 && alltrue([for cidr in var.api_authorized_cidrs : can(cidrnetmask(cidr)) && cidr != "0.0.0.0/0"])
    error_message = "api_authorized_cidrs needs at least one IPv4 CIDR, and 0.0.0.0/0 is not allowed."
  }
}

variable "operator_principal_ids" {
  description = "Microsoft Entra object IDs (users or groups) that get Azure Kubernetes Service RBAC Cluster Admin on the cluster and Key Vault Secrets Officer on the runtime vault. Local accounts are disabled, so without one no operator can use kubectl."
  type        = list(string)
  default     = []
}

variable "dns_name" {
  description = "Rudder delegated domain, with a trailing dot. There is no default."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9.-]+\\.$", var.dns_name))
    error_message = "dns_name must be a lowercase fully-qualified DNS name ending in a dot."
  }
}

variable "backup_retention_days" {
  description = "Days to retain noncurrent backup blob versions before the lifecycle policy deletes them."
  type        = number
  default     = 35

  validation {
    condition     = var.backup_retention_days >= 7
    error_message = "Backup retention must be at least seven days."
  }
}

variable "monthly_budget_amount" {
  description = "Monthly consumption budget, in the billing currency of the subscription. Budgets alert; they never cap spending."
  type        = number
  default     = 50

  validation {
    condition     = var.monthly_budget_amount > 0
    error_message = "monthly_budget_amount must be positive."
  }
}

variable "alert_notification_emails" {
  description = "Addresses that receive budget alerts. Subscription Owners are always notified as well."
  type        = list(string)
  default     = []
}

variable "name_suffix" {
  description = "Suffix for the globally unique registry, storage account and Key Vault names. Empty derives a stable one from the subscription ID."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[a-z0-9]{0,8}$", var.name_suffix))
    error_message = "name_suffix must be at most eight lowercase letters or digits."
  }
}

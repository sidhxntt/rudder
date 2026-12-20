variable "region" {
  description = "AWS region for the EKS cluster and every regional resource."
  type        = string
  default     = "ap-south-1"
}

variable "cluster_name" {
  description = "Name of the shared, attach-mode Rudder EKS cluster."
  type        = string
  default     = "rudder-eks"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,38}[a-z0-9]$", var.cluster_name))
    error_message = "cluster_name must be 2-40 lowercase letters, digits or hyphens, start with a letter and not end with a hyphen."
  }
}

variable "network_name" {
  description = "Name tag of the dedicated Rudder VPC. It must not reuse another workload's VPC."
  type        = string
  default     = "rudder-eks-vpc"
}

variable "deletion_protection" {
  description = "Protect the EKS cluster from accidental deletion. Teardown first applies false with a targeted apply."
  type        = bool
  default     = true
}

variable "availability_zone_count" {
  description = "Number of availability zones for node, control-plane and public subnets. EKS needs at least two."
  type        = number
  default     = 3

  validation {
    condition     = var.availability_zone_count >= 2 && var.availability_zone_count <= 3
    error_message = "availability_zone_count must be 2 or 3."
  }
}

variable "vpc_cidr" {
  description = "VPC range. The VPC CNI gives Pods VPC addresses, so the node subnets carved from it are large (/19 each for a /16)."
  type        = string
  default     = "10.80.0.0/16"

  validation {
    condition     = can(cidrhost(var.vpc_cidr, 0)) && tonumber(split("/", var.vpc_cidr)[1]) <= 16
    error_message = "vpc_cidr must be a valid IPv4 CIDR with a prefix of /16 or larger."
  }
}

variable "services_cidr" {
  description = "Kubernetes Service range. It must not overlap vpc_cidr and must sit inside 10.0.0.0/8, 172.16.0.0/12 or 192.168.0.0/16."
  type        = string
  default     = "172.20.0.0/16"

  validation {
    condition     = can(cidrhost(var.services_cidr, 0))
    error_message = "services_cidr must be a valid IPv4 CIDR."
  }
}

variable "kubernetes_version" {
  description = "EKS Kubernetes minor version, for example \"1.34\". null lets EKS choose its current default at create time."
  type        = string
  default     = null
}

variable "node_instance_type" {
  description = "EC2 instance type for every node group. Must be an x86 (amd64) type; t3.large mirrors GKE's e2-standard-2 (2 vCPU, 8 GiB)."
  type        = string
  default     = "t3.large"

  # Rudder's control-plane image is checked for linux/amd64, and in-cluster
  # BuildKit builds for the architecture of the node it runs on. Graviton
  # (arm64) families would build arm64 customer images and fail to run the
  # amd64 control plane with "exec format error", so refuse them here. The
  # Graviton families carry a "g" after the generation digit (t4g, m7g, c7gn,
  # r8g, ...), plus the original a1.
  validation {
    condition     = !can(regex("^(a1|[a-z]+[0-9]+g[a-z]*)\\.", var.node_instance_type))
    error_message = "node_instance_type must be an x86 (amd64) instance type; Graviton (arm64) types such as t4g, m7g or a1 cannot run Rudder's linux/amd64 images."
  }
}

variable "node_disk_size_gb" {
  description = "Root EBS volume size in GiB (gp3, encrypted) for the system and platform nodes."
  type        = number
  default     = 25

  validation {
    condition     = var.node_disk_size_gb >= 20
    error_message = "node_disk_size_gb must be at least 20 GiB."
  }
}

variable "workloads_node_disk_size_gb" {
  description = "Root EBS volume size in GiB (gp3, encrypted) for the workloads nodes, which also hold the BuildKit cache (20Gi) and customer images."
  type        = number
  default     = 50

  validation {
    condition     = var.workloads_node_disk_size_gb >= 50
    error_message = "workloads_node_disk_size_gb must be at least 50 GiB: the BuildKit cache alone is 20Gi."
  }
}

variable "enable_workloads_pool" {
  description = "Create the dedicated workloads node group. EKS has no GKE-style aggregate CPU quota blocking it, so it defaults to true; preflight-eks.sh still reads the EC2 vCPU quota."
  type        = bool
  default     = true
}

variable "dns_name" {
  description = "Rudder delegated domain, with a trailing dot, for example \"rudder.example.com.\"."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9.-]+\\.$", var.dns_name))
    error_message = "dns_name must be a lowercase fully-qualified DNS name ending in a dot."
  }
}

variable "backup_retention_days" {
  description = "Days to retain noncurrent backup object versions before lifecycle deletion."
  type        = number
  default     = 35

  validation {
    condition     = var.backup_retention_days >= 7
    error_message = "Backup retention must be at least seven days."
  }
}

variable "api_authorized_cidrs" {
  description = "Public CIDRs allowed to reach the EKS public API endpoint (operator networks). 0.0.0.0/0 is refused."
  type        = list(string)

  validation {
    condition = length(var.api_authorized_cidrs) > 0 && alltrue([
      for cidr in var.api_authorized_cidrs : can(cidrhost(cidr, 0)) && cidr != "0.0.0.0/0"
    ])
    error_message = "api_authorized_cidrs must list at least one valid CIDR and must not contain 0.0.0.0/0."
  }
}

variable "cluster_admin_principal_arns" {
  description = "IAM role or user ARNs that receive EKS cluster-admin access entries. The cluster creator gets no implicit admin access."
  type        = list(string)

  validation {
    condition = length(var.cluster_admin_principal_arns) > 0 && alltrue([
      for arn in var.cluster_admin_principal_arns : can(regex("^arn:aws[a-z-]*:iam::[0-9]{12}:(role|user)/.+$", arn))
    ])
    error_message = "cluster_admin_principal_arns must list at least one IAM role or user ARN; otherwise nobody can administer the cluster."
  }
}

variable "alert_notification_emails" {
  description = "Email addresses that receive the monthly cost budget alerts. Keep real addresses in the untracked tfvars file."
  type        = list(string)

  validation {
    condition = length(var.alert_notification_emails) > 0 && alltrue([
      for email in var.alert_notification_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", email))
    ])
    error_message = "alert_notification_emails must list at least one email address; a budget without a recipient alerts nobody."
  }
}

variable "monthly_budget_amount" {
  description = "Monthly AWS cost budget in USD for the account. Alerts fire at 50, 90 and 100 % of actual spend. Budgets alert; they do not cap spending."
  type        = number
  default     = 150

  validation {
    condition     = var.monthly_budget_amount > 0
    error_message = "monthly_budget_amount must be greater than zero."
  }
}

variable "project_id" {
  description = "Google Cloud project that owns the shared Rudder platform."
  type        = string
}

variable "region" {
  description = "Regional GKE location."
  type        = string
  default     = "asia-south1"
}

variable "cluster_name" {
  description = "Name of the shared, attach-mode Rudder GKE cluster."
  type        = string
  default     = "rudder-gke"
}

variable "network_name" {
  description = "Dedicated VPC for GKE. It must not reuse the Phase 2 VM lab VPC."
  type        = string
  default     = "rudder-gke-vpc"
}

variable "deletion_protection" {
  description = "Protect the GKE cluster from accidental Terraform deletion."
  type        = bool
  default     = true
}

variable "subnet_cidr" {
  description = "Primary subnet range for GKE nodes."
  type        = string
  default     = "10.80.0.0/20"
}

variable "pods_cidr" {
  description = "Secondary range allocated to Pods."
  type        = string
  default     = "10.96.0.0/14"
}

variable "services_cidr" {
  description = "Secondary range allocated to Kubernetes Services."
  type        = string
  default     = "10.112.0.0/20"
}

variable "node_machine_type" {
  description = "Machine type used by the initial bounded node pools. Must be an x86 (amd64) family."
  type        = string
  default     = "e2-standard-2"

  # Rudder's GKE images are linux/amd64: Cloud Build's docker builder runs on
  # x86 workers, and the control-plane image is built and checked for amd64
  # (infra/gcp/scripts/check-image-arch.sh). Arm families would make every
  # image fail with "exec format error", so refuse them here.
  validation {
    condition     = !can(regex("^(t2a|c4a|n4a|a4x)-", var.node_machine_type))
    error_message = "node_machine_type must be an x86 (amd64) machine family; Arm families (t2a, c4a, n4a, a4x) cannot run Rudder's linux/amd64 images."
  }
}

variable "enable_workloads_pool" {
  description = "Create the regional workloads pool after project-wide CPUS_ALL_REGIONS quota is at least 18 vCPUs."
  type        = bool
  default     = false
}

variable "dns_zone_name" {
  description = "Cloud DNS managed-zone resource name."
  type        = string
  default     = "rudder-subdomain"
}

variable "dns_name" {
  description = "Rudder delegated domain, with a trailing dot."
  type        = string
  default     = "rudder.invytt.com."

  validation {
    condition     = can(regex("^[a-z0-9.-]+\\.$", var.dns_name))
    error_message = "dns_name must be a lowercase fully-qualified DNS name ending in a dot."
  }
}

variable "backup_retention_days" {
  description = "Days to retain noncurrent backup objects before lifecycle deletion."
  type        = number
  default     = 35

  validation {
    condition     = var.backup_retention_days >= 7
    error_message = "Backup retention must be at least seven days."
  }
}

variable "alert_notification_channels" {
  description = "Cloud Monitoring notification-channel resource names for Phase 4 incidents. Empty preserves incident creation without routing a notification."
  type        = list(string)
  default     = []
}

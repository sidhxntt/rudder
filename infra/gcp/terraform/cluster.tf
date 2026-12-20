resource "google_container_cluster" "rudder" {
  name     = var.cluster_name
  location = var.region

  network    = google_compute_network.rudder.id
  subnetwork = google_compute_subnetwork.gke.id

  networking_mode     = "VPC_NATIVE"
  deletion_protection = var.deletion_protection

  # Fresh-create shape (Implemented, not Verified on a paid apply).
  #
  # The original cluster was created with gcloud and imported, and this block
  # was then trimmed to match the imported object: it had no node_pool, no
  # initial_node_count, and no remove_default_node_pool. A Standard cluster
  # create request with zero nodes and no node pool is rejected by GKE, so a
  # fresh `terraform apply` after a full teardown could not succeed.
  #
  # Terraform now creates a one-node-per-zone temporary default pool on the
  # dedicated node identity, then deletes it as the last step of the cluster
  # create. The system, platform, and workloads pools below depend on the
  # cluster, so they are created only after that, which keeps the regional
  # CPU footprint inside the 12-vCPU CPUS_ALL_REGIONS quota (6 vCPUs for the
  # temporary pool, then 6 + 6 for system and platform).
  #
  # initial_node_count and node_config only describe that temporary pool. Both
  # are ignored after creation: GKE reports different values once the default
  # pool is gone, and initial_node_count is ForceNew, so a diff there would
  # otherwise propose replacing the whole cluster (also after a gcloud
  # create-and-import fallback).
  initial_node_count       = 1
  remove_default_node_pool = true

  node_config {
    machine_type    = var.node_machine_type
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
    disk_size_gb    = 25
  }

  # These are cluster updates rather than prerequisites. Enabling them after
  # the API accepts the base private cluster keeps the bootstrap request
  # portable across supported GKE control-plane versions.
  # enable_l4_ilb_subsetting    = true
  # enable_intranode_visibility = true

  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }

  # Rudder's per-environment NetworkPolicy is a security boundary, not merely
  # Kubernetes metadata. Keep both the GKE add-on and node enforcement enabled
  # so the policy rendered for each tenant namespace is actually enforced.
  addons_config {
    network_policy_config {
      disabled = false
    }
  }

  network_policy {
    enabled  = true
    provider = "CALICO"
  }

  private_cluster_config {
    # Modern GKE provides an internal control-plane endpoint in the chosen
    # subnet automatically. Do not combine the legacy master CIDR/subnetwork
    # fields with the current endpoint API; that request is rejected by GKE.
    #
    # enable_private_endpoint is deliberately not set. It is the legacy
    # IP-endpoint switch; leaving it out keeps the create request from mixing
    # the legacy private-endpoint field with control_plane_endpoints_config
    # below. It defaults to false, which is what the imported cluster had, so
    # omitting it does not change an existing state.
    enable_private_nodes = true
  }

  # Operator access uses the GKE DNS endpoint and Google IAM credentials.
  # This leaves the workload nodes private and does not enable client
  # certificates, Kubernetes service-account tokens, or anonymous access.
  control_plane_endpoints_config {
    dns_endpoint_config {
      allow_external_traffic    = true
      enable_k8s_certs_via_dns  = false
      enable_k8s_tokens_via_dns = false
    }
  }

  # The original bootstrap applied this DNS endpoint block as an update after
  # a gcloud create, because GKE rejected a private-node create request that
  # also carried the legacy master CIDR and private-endpoint fields. Those
  # legacy fields are no longer sent. If a fresh create is still rejected,
  # follow the gcloud create-and-import fallback in docs/gke-operations.md
  # ("Pausing and resuming GKE", Resuming step 3).

  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  release_channel {
    channel = "REGULAR"
  }

  logging_config {
    enable_components = ["SYSTEM_COMPONENTS", "WORKLOADS"]
  }

  lifecycle {
    ignore_changes = [
      initial_node_count,
      node_config,
    ]
  }

  depends_on = [
    google_project_service.required,
    google_project_iam_member.node_registry_reader,
  ]
}

resource "google_container_node_pool" "system" {
  name       = "system"
  location   = var.region
  cluster    = google_container_cluster.rudder.name
  node_count = 1

  autoscaling {
    min_node_count = 1
    max_node_count = 3
  }

  node_config {
    machine_type    = var.node_machine_type
    service_account = google_service_account.nodes.email
    # GKE adds userinfo.email to the default cloud-platform scope on the
    # bootstrapped pool. Keep Terraform aligned with that live baseline so
    # importing the pool never proposes a replacement.
    oauth_scopes = [
      "https://www.googleapis.com/auth/cloud-platform",
      "https://www.googleapis.com/auth/userinfo.email",
    ]
    disk_size_gb = 25
    # This pool intentionally stays untainted: CoreDNS and other GKE-managed
    # components do not carry Rudder-specific tolerations. Platform services
    # are instead isolated on the tainted platform pool below.
    labels = { "rudder.pool" = "system" }
    workload_metadata_config { mode = "GKE_METADATA" }
    shielded_instance_config {
      # Secure Boot needs a deliberate rolling node-pool migration after the
      # production baseline is live; enabling it in-place would replace every
      # regional node in this imported pool.
      enable_secure_boot          = false
      enable_integrity_monitoring = true
    }
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }
}

resource "google_container_node_pool" "platform" {
  name       = "platform"
  location   = var.region
  cluster    = google_container_cluster.rudder.name
  node_count = 1

  autoscaling {
    min_node_count = 1
    max_node_count = 3
  }

  node_config {
    machine_type    = var.node_machine_type
    service_account = google_service_account.nodes.email
    oauth_scopes = [
      "https://www.googleapis.com/auth/cloud-platform",
      "https://www.googleapis.com/auth/userinfo.email",
    ]
    disk_size_gb = 25
    labels       = { "rudder.pool" = "platform" }
    taint {
      key    = "rudder.pool"
      value  = "platform"
      effect = "NO_SCHEDULE"
    }
    workload_metadata_config { mode = "GKE_METADATA" }
    shielded_instance_config {
      enable_secure_boot          = false
      enable_integrity_monitoring = true
    }
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }
}

resource "google_container_node_pool" "workloads" {
  # A regional e2-standard-2 pool requires six vCPUs. GKE validates the
  # project-wide CPUS_ALL_REGIONS quota, which currently admits only the
  # system and platform pools (12 vCPUs total).
  # Keep this desired pool explicit, but do not ask Terraform to create it
  # until the target region's CPUS quota admits at least 18 vCPUs.
  count = var.enable_workloads_pool ? 1 : 0

  name       = "workloads"
  location   = var.region
  cluster    = google_container_cluster.rudder.name
  node_count = 1

  autoscaling {
    min_node_count = 1
    max_node_count = 5
  }

  node_config {
    machine_type    = var.node_machine_type
    service_account = google_service_account.nodes.email
    oauth_scopes = [
      "https://www.googleapis.com/auth/cloud-platform",
      "https://www.googleapis.com/auth/userinfo.email",
    ]
    disk_size_gb = 25
    labels       = { "rudder.pool" = "workloads" }
    workload_metadata_config { mode = "GKE_METADATA" }
    shielded_instance_config {
      enable_secure_boot          = false
      enable_integrity_monitoring = true
    }
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }
}

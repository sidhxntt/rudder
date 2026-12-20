# Implemented (validated, contract-tested), not Verified: no paid apply of this
# root has run. docs/eks-operations.md lists what the first owner-run session
# must prove.

resource "aws_eks_cluster" "rudder" {
  name     = var.cluster_name
  role_arn = aws_iam_role.cluster.arn
  version  = var.kubernetes_version

  # Deletion guard, the equivalent of google_container_cluster's
  # deletion_protection. hashicorp/aws exposes this argument from 6.9.0 (see
  # versions.tf); the pinned 6.75.0 schema was checked with
  # `terraform providers schema`. EKS refuses DeleteCluster while it is true,
  # so teardown first applies deletion_protection = false with a targeted
  # apply, as in docs/eks-operations.md. The S3, ECR and Route 53 guards below
  # (force_destroy / force_delete = false) are always on.
  deletion_protection = var.deletion_protection

  # The managed add-ons below install vpc-cni, kube-proxy and CoreDNS, so EKS
  # must not also install unmanaged copies. This argument forces replacement,
  # so it is set once here and never changed.
  bootstrap_self_managed_addons = false

  # Operator access uses EKS access entries only (no aws-auth ConfigMap), and
  # the identity that runs `terraform apply` gets no implicit cluster-admin.
  # Admins are listed explicitly in var.cluster_admin_principal_arns.
  access_config {
    authentication_mode                         = "API"
    bootstrap_cluster_creator_admin_permissions = false
  }

  # The private endpoint serves nodes and Pods inside the VPC. The public
  # endpoint is limited to the operator CIDRs in var.api_authorized_cidrs.
  # Control-plane ENIs go into their own subnets (see network.tf) so that the
  # CNPG API-server egress rule can name one CIDR that holds nothing else.
  vpc_config {
    subnet_ids              = aws_subnet.control_plane[*].id
    endpoint_private_access = true
    endpoint_public_access  = true
    public_access_cidrs     = var.api_authorized_cidrs
  }

  kubernetes_network_config {
    ip_family         = "ipv4"
    service_ipv4_cidr = var.services_cidr
  }

  # Extended support bills about six times the standard control-plane rate.
  # STANDARD makes EKS upgrade the control plane automatically when the minor
  # version leaves standard support, instead of moving it to extended support.
  upgrade_policy {
    support_type = "STANDARD"
  }

  # API and audit logs go to the 7-day log group in monitoring.tf. Without that
  # Terraform-owned group, EKS would create one that never expires.
  enabled_cluster_log_types = ["api", "audit"]

  # Kubernetes Secrets are envelope-encrypted by EKS by default with an
  # AWS-owned key. A customer-managed KMS key (about $1 per month) is a later,
  # explicit decision.

  depends_on = [
    aws_cloudwatch_log_group.cluster,
    aws_iam_role_policy_attachment.cluster,
  ]
}

resource "aws_eks_access_entry" "admins" {
  for_each = toset(var.cluster_admin_principal_arns)

  cluster_name  = aws_eks_cluster.rudder.name
  principal_arn = each.value
  type          = "STANDARD"
}

resource "aws_eks_access_policy_association" "admins" {
  for_each = toset(var.cluster_admin_principal_arns)

  cluster_name  = aws_eks_cluster.rudder.name
  principal_arn = each.value
  policy_arn    = "arn:${data.aws_partition.current.partition}:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"

  access_scope {
    type = "cluster"
  }

  depends_on = [aws_eks_access_entry.admins]
}

# The equivalent of GKE's workload_metadata_config { mode = "GKE_METADATA" }:
# IMDSv2 is required and the response hop limit is 1. A Pod on the VPC CNI
# network is one extra hop away from the instance, so it cannot read the node
# role's credentials from IMDS. Host-network agents (aws-node, the Pod Identity
# agent, kube-proxy) still can. Pods get AWS access only through EKS Pod
# Identity associations in identity.tf. The EBS CSI node plugin falls back to
# the Kubernetes API for its instance metadata when IMDS is unreachable.
#
# Two templates differ only in root volume size: the workloads group also
# holds the in-cluster BuildKit cache (a 20Gi emptyDir in
# infra/kubernetes/buildkit) and customer images, so it needs a larger disk
# than the EKS default of 20 GiB.
resource "aws_launch_template" "nodes" {
  for_each = {
    default   = var.node_disk_size_gb
    workloads = var.workloads_node_disk_size_gb
  }

  name_prefix            = "${var.cluster_name}-${each.key}-"
  description            = "Rudder EKS managed node groups: IMDSv2 only, hop limit 1, encrypted gp3 root volume."
  update_default_version = true

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "disabled"
  }

  block_device_mappings {
    # The root device of the EKS-optimised Amazon Linux 2023 AMIs.
    device_name = "/dev/xvda"

    ebs {
      volume_size           = each.value
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }

  tag_specifications {
    resource_type = "instance"
    tags = {
      platform   = "rudder"
      managed-by = "terraform"
      cluster    = var.cluster_name
    }
  }

  tag_specifications {
    resource_type = "volume"
    tags = {
      platform   = "rudder"
      managed-by = "terraform"
      cluster    = var.cluster_name
    }
  }
}

# Node groups mirror infra/gcp/terraform/cluster.tf. Each starts at one node.
# min/max are bounds for a future autoscaler: none (Cluster Autoscaler or
# Karpenter) is installed, so desired_size stays where the owner sets it, and
# Terraform ignores later changes to it.
resource "aws_eks_node_group" "system" {
  cluster_name    = aws_eks_cluster.rudder.name
  node_group_name = "system"
  node_role_arn   = aws_iam_role.nodes.arn
  subnet_ids      = aws_subnet.nodes[*].id
  ami_type        = "AL2023_x86_64_STANDARD"
  capacity_type   = "ON_DEMAND"
  instance_types  = [var.node_instance_type]

  scaling_config {
    desired_size = 1
    min_size     = 1
    max_size     = 3
  }

  update_config {
    max_unavailable = 1
  }

  launch_template {
    id      = aws_launch_template.nodes["default"].id
    version = aws_launch_template.nodes["default"].latest_version
  }

  # This group intentionally stays untainted: CoreDNS, the EBS CSI controller
  # and other EKS add-ons carry no Rudder-specific tolerations. Platform
  # services are isolated on the tainted platform group below.
  labels = { "rudder.pool" = "system" }

  lifecycle {
    ignore_changes = [scaling_config[0].desired_size]
  }

  depends_on = [
    aws_iam_role_policy_attachment.nodes,
    aws_eks_addon.vpc_cni,
    aws_eks_addon.kube_proxy,
    aws_eks_addon.pod_identity_agent,
  ]
}

resource "aws_eks_node_group" "platform" {
  cluster_name    = aws_eks_cluster.rudder.name
  node_group_name = "platform"
  node_role_arn   = aws_iam_role.nodes.arn
  subnet_ids      = aws_subnet.nodes[*].id
  ami_type        = "AL2023_x86_64_STANDARD"
  capacity_type   = "ON_DEMAND"
  instance_types  = [var.node_instance_type]

  scaling_config {
    desired_size = 1
    min_size     = 1
    max_size     = 3
  }

  update_config {
    max_unavailable = 1
  }

  launch_template {
    id      = aws_launch_template.nodes["default"].id
    version = aws_launch_template.nodes["default"].latest_version
  }

  labels = { "rudder.pool" = "platform" }

  taint {
    key    = "rudder.pool"
    value  = "platform"
    effect = "NO_SCHEDULE"
  }

  lifecycle {
    ignore_changes = [scaling_config[0].desired_size]
  }

  depends_on = [
    aws_iam_role_policy_attachment.nodes,
    aws_eks_addon.vpc_cni,
    aws_eks_addon.kube_proxy,
    aws_eks_addon.pod_identity_agent,
  ]
}

resource "aws_eks_node_group" "workloads" {
  # Customer workloads and the in-cluster BuildKit run here, never on the
  # platform group. Unlike GKE there is no aggregate CPU quota blocking this
  # group, so it is enabled by default; preflight-eks.sh still checks the EC2
  # "Running On-Demand Standard instances" vCPU quota.
  count = var.enable_workloads_pool ? 1 : 0

  cluster_name    = aws_eks_cluster.rudder.name
  node_group_name = "workloads"
  node_role_arn   = aws_iam_role.nodes.arn
  subnet_ids      = aws_subnet.nodes[*].id
  ami_type        = "AL2023_x86_64_STANDARD"
  capacity_type   = "ON_DEMAND"
  instance_types  = [var.node_instance_type]

  scaling_config {
    desired_size = 1
    min_size     = 1
    max_size     = 5
  }

  update_config {
    max_unavailable = 1
  }

  launch_template {
    id      = aws_launch_template.nodes["workloads"].id
    version = aws_launch_template.nodes["workloads"].latest_version
  }

  labels = { "rudder.pool" = "workloads" }

  lifecycle {
    ignore_changes = [scaling_config[0].desired_size]
  }

  depends_on = [
    aws_iam_role_policy_attachment.nodes,
    aws_eks_addon.vpc_cni,
    aws_eks_addon.kube_proxy,
    aws_eks_addon.pod_identity_agent,
  ]
}

# ---- Managed add-ons --------------------------------------------------------
# addon_version is left unset, so EKS installs the default version for the
# cluster's Kubernetes version. The networking add-ons and the Pod Identity
# agent are DaemonSets and are created before the node groups, so the first
# nodes come up with networking; CoreDNS and the EBS CSI driver need nodes.

# Rudder's per-environment NetworkPolicy is a security boundary, not merely
# Kubernetes metadata. The VPC CNI network policy agent enforces it; without
# enableNetworkPolicy the policies would be accepted and silently ignored.
resource "aws_eks_addon" "vpc_cni" {
  cluster_name                = aws_eks_cluster.rudder.name
  addon_name                  = "vpc-cni"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  configuration_values = jsonencode({
    enableNetworkPolicy = "true"
  })
}

resource "aws_eks_addon" "kube_proxy" {
  cluster_name                = aws_eks_cluster.rudder.name
  addon_name                  = "kube-proxy"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
}

resource "aws_eks_addon" "pod_identity_agent" {
  cluster_name                = aws_eks_cluster.rudder.name
  addon_name                  = "eks-pod-identity-agent"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"
}

resource "aws_eks_addon" "coredns" {
  cluster_name                = aws_eks_cluster.rudder.name
  addon_name                  = "coredns"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  depends_on = [aws_eks_node_group.system]
}

# CNPG and other PVCs are EBS volumes provisioned by this driver. Its
# controller gets AWS access through a Pod Identity association, never through
# the node role.
resource "aws_eks_addon" "ebs_csi" {
  cluster_name                = aws_eks_cluster.rudder.name
  addon_name                  = "aws-ebs-csi-driver"
  resolve_conflicts_on_create = "OVERWRITE"
  resolve_conflicts_on_update = "OVERWRITE"

  pod_identity_association {
    role_arn        = aws_iam_role.ebs_csi.arn
    service_account = "ebs-csi-controller-sa"
  }

  depends_on = [
    aws_eks_addon.pod_identity_agent,
    aws_eks_node_group.system,
  ]
}

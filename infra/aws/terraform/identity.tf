# Identities mirror infra/gcp/terraform/identity.tf: runtime, backup, backup
# broker, cert-manager, ExternalDNS and secret sync stay separate. No IAM user
# or access key exists anywhere in this root. Every Pod that calls AWS gets a
# short-lived role session through an EKS Pod Identity association; node
# credentials are unreachable from Pods (IMDS hop limit 1, cluster.tf).

# ---- Cluster and node roles ---------------------------------------------------

data "aws_iam_policy_document" "cluster_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession"]

    principals {
      type        = "Service"
      identifiers = ["eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "cluster" {
  name               = "${var.cluster_name}-cluster"
  description        = "Rudder EKS control-plane service role"
  assume_role_policy = data.aws_iam_policy_document.cluster_trust.json
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/AmazonEKSClusterPolicy"
}

data "aws_iam_policy_document" "nodes_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

# The node identity: join the cluster, run the VPC CNI and pull images. It is
# the equivalent of the rudder-gke-nodes service account and is never
# reachable from a Pod on the Pod network.
resource "aws_iam_role" "nodes" {
  name               = "${var.cluster_name}-nodes"
  description        = "Rudder EKS managed node group identity"
  assume_role_policy = data.aws_iam_policy_document.nodes_trust.json
}

resource "aws_iam_role_policy_attachment" "nodes" {
  for_each = toset([
    "AmazonEKSWorkerNodePolicy",
    "AmazonEKS_CNI_Policy",
    "AmazonEC2ContainerRegistryPullOnly",
  ])

  role       = aws_iam_role.nodes.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/${each.value}"
}

# ---- Pod Identity roles ---------------------------------------------------------
#
# Every Pod Identity role trusts pods.eks.amazonaws.com with sts:AssumeRole and
# sts:TagSession. The trust is static (no per-cluster OIDC provider), so it
# survives a cluster re-creation. The conditions pin each role to this
# cluster and to the exact namespace and ServiceAccount named below, using the
# session tags EKS Pod Identity adds (eks-cluster-name, kubernetes-namespace,
# kubernetes-service-account). An association that points the role at any
# other ServiceAccount therefore cannot assume it.
#
# ServiceAccount names come from infra/kubernetes/platform/*.yaml, the AWS
# overlays in ../kubernetes and the Helm release names in
# ../scripts/bootstrap-platform.sh.
locals {
  platform_identities = {
    runtime = {
      description     = "Rudder control-plane runtime: ECR push, pull and repository creation"
      namespace       = "rudder-system"
      service_account = "rudder-control-plane"
    }
    backup_identity_broker = {
      description     = "Rudder per-environment backup identity broker"
      namespace       = "rudder-system"
      service_account = "rudder-backup-identity-broker"
    }
    cert_manager = {
      description     = "Rudder cert-manager DNS-01 challenge identity"
      namespace       = "cert-manager"
      service_account = "cert-manager"
    }
    external_dns = {
      description     = "Rudder ExternalDNS Route 53 writer"
      namespace       = "external-dns"
      service_account = "external-dns"
    }
    # The External Secrets AWS provider does not support Pod Identity through a
    # SecretStore serviceAccountRef; it uses the controller Pod's own
    # credentials ("serviceAccountRef cannot be used together with EKS Pod
    # Identity", external-secrets.io/latest/provider/aws-access). The
    # association is therefore on the controller's ServiceAccount, and this
    # role can read exactly one secret.
    secret_sync = {
      description     = "Rudder External Secrets reader for the control-plane runtime secret"
      namespace       = "external-secrets"
      service_account = "external-secrets"
    }
    ebs_csi = {
      description     = "Rudder EBS CSI driver controller"
      namespace       = "kube-system"
      service_account = "ebs-csi-controller-sa"
    }
  }
}

data "aws_iam_policy_document" "pod_identity_trust" {
  for_each = local.platform_identities

  statement {
    sid     = "AllowEksAuthToAssumeRoleForPodIdentity"
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession"]

    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/eks-cluster-name"
      values   = [var.cluster_name]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-namespace"
      values   = [each.value.namespace]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/kubernetes-service-account"
      values   = [each.value.service_account]
    }
  }
}

resource "aws_iam_role" "runtime" {
  name               = "${var.cluster_name}-runtime"
  description        = local.platform_identities.runtime.description
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust["runtime"].json
}

resource "aws_iam_role" "backup_identity_broker" {
  name               = "${var.cluster_name}-backup-identity-broker"
  description        = local.platform_identities.backup_identity_broker.description
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust["backup_identity_broker"].json
}

resource "aws_iam_role" "cert_manager" {
  name               = "${var.cluster_name}-cert-manager"
  description        = local.platform_identities.cert_manager.description
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust["cert_manager"].json
}

resource "aws_iam_role" "external_dns" {
  name               = "${var.cluster_name}-external-dns"
  description        = local.platform_identities.external_dns.description
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust["external_dns"].json
}

resource "aws_iam_role" "secret_sync" {
  name               = "${var.cluster_name}-secret-sync"
  description        = local.platform_identities.secret_sync.description
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust["secret_sync"].json
}

resource "aws_iam_role" "ebs_csi" {
  name               = "${var.cluster_name}-ebs-csi"
  description        = local.platform_identities.ebs_csi.description
  assume_role_policy = data.aws_iam_policy_document.pod_identity_trust["ebs_csi"].json
}

# The backup role is shared by every environment's CNPG ServiceAccount. The
# broker creates one Pod Identity association per (namespace, ServiceAccount)
# when an environment gets a managed database, so the trust cannot name a
# single ServiceAccount. It is pinned to this cluster and to Rudder
# environment namespaces (the broker enforces the same rudder- prefix).
data "aws_iam_policy_document" "backup_trust" {
  statement {
    sid     = "AllowEksAuthToAssumeRoleForPodIdentity"
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession"]

    principals {
      type        = "Service"
      identifiers = ["pods.eks.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/eks-cluster-name"
      values   = [var.cluster_name]
    }

    condition {
      test     = "StringLike"
      variable = "aws:RequestTag/kubernetes-namespace"
      values   = ["rudder-*"]
    }
  }
}

resource "aws_iam_role" "backup" {
  name               = "${var.cluster_name}-backup"
  description        = "Rudder CloudNativePG backup identity, scoped per environment namespace by session tag"
  assume_role_policy = data.aws_iam_policy_document.backup_trust.json
}

# ---- Permissions ----------------------------------------------------------------

# On EKS the control plane pushes images itself: in-cluster BuildKit takes the
# push credential from the buildctl client session, so there is no separate
# publisher identity as on GKE. Push is limited to repository/rudder/*, and
# the token from GetAuthorizationToken lives only in a temporary
# DOCKER_CONFIG for one build. CreateRepository does not send tags; adding
# tags there would also need ecr:TagResource.
data "aws_iam_policy_document" "runtime" {
  statement {
    sid       = "EcrAuthorizationToken"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid    = "EcrRudderRepositories"
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:BatchGetImage",
      "ecr:CompleteLayerUpload",
      "ecr:CreateRepository",
      "ecr:DescribeRepositories",
      "ecr:GetDownloadUrlForLayer",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
    ]
    resources = ["arn:${local.partition}:ecr:${var.region}:${local.account_id}:repository/rudder/*"]
  }
}

resource "aws_iam_role_policy" "runtime" {
  name   = "rudder-runtime"
  role   = aws_iam_role.runtime.id
  policy = data.aws_iam_policy_document.runtime.json
}

# Per-environment storage isolation. EKS Pod Identity tags each session with
# kubernetes-namespace, so one environment's CNPG can only list, read, write
# and delete objects below rudder/<its own namespace>/. This is stronger than
# the shared-GSA model on GKE.
data "aws_iam_policy_document" "backup" {
  statement {
    sid       = "ListOwnNamespacePrefix"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.backups.arn]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values = [
        "rudder/$${aws:PrincipalTag/kubernetes-namespace}",
        "rudder/$${aws:PrincipalTag/kubernetes-namespace}/*",
      ]
    }
  }

  # Region discovery only; it reveals no object data.
  statement {
    sid       = "BucketLocation"
    effect    = "Allow"
    actions   = ["s3:GetBucketLocation"]
    resources = [aws_s3_bucket.backups.arn]
  }

  statement {
    sid    = "ObjectsInOwnNamespacePrefix"
    effect = "Allow"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:DeleteObject",
      "s3:GetObject",
      "s3:PutObject",
    ]
    resources = ["${aws_s3_bucket.backups.arn}/rudder/$${aws:PrincipalTag/kubernetes-namespace}/*"]
  }
}

resource "aws_iam_role_policy" "backup" {
  name   = "rudder-backup"
  role   = aws_iam_role.backup.id
  policy = data.aws_iam_policy_document.backup.json
}

# The broker is deliberately separate from the control-plane runtime. It can
# create, read and delete Pod Identity associations on this one cluster and
# pass only the backup role, and only to EKS Pod Identity. It never writes IAM
# policy. The broker code fixes the role, deletes only associations that use
# it (when the control plane deletes an environment), and refuses namespaces
# without the rudder- prefix; its NetworkPolicy admits only the control plane.
data "aws_iam_policy_document" "backup_identity_broker" {
  statement {
    sid    = "PodIdentityAssociationsOnThisCluster"
    effect = "Allow"
    actions = [
      "eks:CreatePodIdentityAssociation",
      "eks:ListPodIdentityAssociations",
    ]
    resources = [aws_eks_cluster.rudder.arn]
  }

  statement {
    sid       = "DescribeAssociationsOnThisCluster"
    effect    = "Allow"
    actions   = ["eks:DescribePodIdentityAssociation"]
    resources = ["arn:${local.partition}:eks:${var.region}:${local.account_id}:podidentityassociation/${var.cluster_name}/*"]
  }

  # Environment deletion: the broker removes the backup-role associations of
  # a deleted namespace so they do not accumulate toward the cluster quota.
  statement {
    sid       = "DeleteAssociationsOnThisCluster"
    effect    = "Allow"
    actions   = ["eks:DeletePodIdentityAssociation"]
    resources = ["arn:${local.partition}:eks:${var.region}:${local.account_id}:podidentityassociation/${var.cluster_name}/*"]
  }

  statement {
    sid       = "PassOnlyTheBackupRoleToPodIdentity"
    effect    = "Allow"
    actions   = ["iam:PassRole"]
    resources = [aws_iam_role.backup.arn]

    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["pods.eks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "backup_identity_broker" {
  name   = "rudder-backup-identity-broker"
  role   = aws_iam_role.backup_identity_broker.id
  policy = data.aws_iam_policy_document.backup_identity_broker.json
}

# cert-manager DNS-01: TXT records in the Rudder zone only. The ClusterIssuer
# pins hostedZoneID, so route53:ListHostedZonesByName is not needed.
data "aws_iam_policy_document" "cert_manager" {
  statement {
    sid       = "ReadChangeStatus"
    effect    = "Allow"
    actions   = ["route53:GetChange"]
    resources = ["arn:${local.partition}:route53:::change/*"]
  }

  statement {
    sid       = "ChangeTxtRecordsInRudderZone"
    effect    = "Allow"
    actions   = ["route53:ChangeResourceRecordSets"]
    resources = [aws_route53_zone.rudder.arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "route53:ChangeResourceRecordSetsRecordTypes"
      values   = ["TXT"]
    }
  }

  statement {
    sid       = "ListRecordsInRudderZone"
    effect    = "Allow"
    actions   = ["route53:ListResourceRecordSets"]
    resources = [aws_route53_zone.rudder.arn]
  }
}

resource "aws_iam_role_policy" "cert_manager" {
  name   = "rudder-cert-manager"
  role   = aws_iam_role.cert_manager.id
  policy = data.aws_iam_policy_document.cert_manager.json
}

# Scope the DNS writer to Rudder's delegated zone. ExternalDNS discovers zones
# by listing them, so ListHostedZones is account-wide and read-only; mutation
# authority stays on aws_route53_zone.rudder.
data "aws_iam_policy_document" "external_dns" {
  statement {
    sid    = "WriteRudderZone"
    effect = "Allow"
    actions = [
      "route53:ChangeResourceRecordSets",
      "route53:ListResourceRecordSets",
      "route53:ListTagsForResource",
      "route53:ListTagsForResources",
    ]
    resources = [aws_route53_zone.rudder.arn]
  }

  statement {
    sid       = "DiscoverZones"
    effect    = "Allow"
    actions   = ["route53:ListHostedZones"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "external_dns" {
  name   = "rudder-external-dns"
  role   = aws_iam_role.external_dns.id
  policy = data.aws_iam_policy_document.external_dns.json
}

data "aws_iam_policy_document" "secret_sync" {
  statement {
    sid    = "ReadControlPlaneRuntimeSecret"
    effect = "Allow"
    actions = [
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetSecretValue",
    ]
    resources = [aws_secretsmanager_secret.control_plane_runtime.arn]
  }
}

resource "aws_iam_role_policy" "secret_sync" {
  name   = "rudder-secret-sync"
  role   = aws_iam_role.secret_sync.id
  policy = data.aws_iam_policy_document.secret_sync.json
}

resource "aws_iam_role_policy_attachment" "ebs_csi" {
  role       = aws_iam_role.ebs_csi.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AmazonEBSCSIDriverPolicy"
}

# ---- Pod Identity associations --------------------------------------------------
# The EBS CSI association is declared on the add-on in cluster.tf. The backup
# role has no static association: the broker creates one per environment.

resource "aws_eks_pod_identity_association" "runtime" {
  cluster_name    = aws_eks_cluster.rudder.name
  namespace       = local.platform_identities.runtime.namespace
  service_account = local.platform_identities.runtime.service_account
  role_arn        = aws_iam_role.runtime.arn
}

resource "aws_eks_pod_identity_association" "backup_identity_broker" {
  cluster_name    = aws_eks_cluster.rudder.name
  namespace       = local.platform_identities.backup_identity_broker.namespace
  service_account = local.platform_identities.backup_identity_broker.service_account
  role_arn        = aws_iam_role.backup_identity_broker.arn
}

resource "aws_eks_pod_identity_association" "cert_manager" {
  cluster_name    = aws_eks_cluster.rudder.name
  namespace       = local.platform_identities.cert_manager.namespace
  service_account = local.platform_identities.cert_manager.service_account
  role_arn        = aws_iam_role.cert_manager.arn
}

resource "aws_eks_pod_identity_association" "external_dns" {
  cluster_name    = aws_eks_cluster.rudder.name
  namespace       = local.platform_identities.external_dns.namespace
  service_account = local.platform_identities.external_dns.service_account
  role_arn        = aws_iam_role.external_dns.arn
}

resource "aws_eks_pod_identity_association" "secret_sync" {
  cluster_name    = aws_eks_cluster.rudder.name
  namespace       = local.platform_identities.secret_sync.namespace
  service_account = local.platform_identities.secret_sync.service_account
  role_arn        = aws_iam_role.secret_sync.arn
}

# ---- Runtime secret -------------------------------------------------------------

# Terraform creates the Secrets Manager container and the exact reader policy,
# but never a secret value. Operators add and rotate the JSON runtime values
# out of band; secret material therefore never enters Terraform state or Git.
# A deleted secret stays recoverable (and its name reserved) for 7 days.
resource "aws_secretsmanager_secret" "control_plane_runtime" {
  name                    = "rudder-control-plane-runtime"
  description             = "Rudder control-plane runtime credentials (JSON, keys named after RUDDER_* variables)"
  recovery_window_in_days = 7
}

"""String-level contracts for the AWS (EKS) Terraform root.

These tests read ``infra/aws/terraform/*.tf`` as text, in the style of
``test_gke_node_pool_scheduling_contract.py``. They never run Terraform and
never talk to AWS. ``terraform validate`` (CI) checks the syntax; these tests
pin the decisions that make the foundation safe and cheap: pool labels and
taints, node metadata isolation, the add-ons, Pod Identity trust, the
per-namespace backup prefix, deletion guards, the budget and no static keys.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TERRAFORM_DIR = REPOSITORY_ROOT / "infra/aws/terraform"
AWS_DIR = REPOSITORY_ROOT / "infra/aws"


def _read(name: str) -> str:
    return (TERRAFORM_DIR / name).read_text(encoding="utf-8")


def _all_terraform() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(TERRAFORM_DIR.glob("*.tf"))
    )


def _block(terraform: str, header: str) -> str:
    """Return one top-level block, from its header to the next top-level one."""

    start = terraform.index(header)
    following = re.search(r"\n(resource|data|variable|output|locals) ", terraform[start + 1 :])
    end = start + 1 + following.start() if following else len(terraform)
    return terraform[start:end]


def _resource(terraform: str, kind: str, name: str) -> str:
    return _block(terraform, f'resource "{kind}" "{name}"')


def _variable(name: str) -> str:
    return _block(_read("variables.tf"), f'variable "{name}"')


def test_root_mirrors_the_gcp_file_layout() -> None:
    expected = {
        "versions.tf",
        "providers.tf",
        "variables.tf",
        "network.tf",
        "cluster.tf",
        "registry.tf",
        "storage.tf",
        "dns.tf",
        "identity.tf",
        "monitoring.tf",
        "outputs.tf",
    }
    assert expected <= {path.name for path in TERRAFORM_DIR.glob("*.tf")}
    assert (TERRAFORM_DIR / "envs/production.tfvars.example").is_file()
    assert (TERRAFORM_DIR / ".terraform.lock.hcl").is_file()
    assert (AWS_DIR / ".gitignore").is_file()


def test_versions_pin_the_aws_major_and_leave_the_backend_partial() -> None:
    versions = _read("versions.tf")

    assert 'required_version = ">= 1.8.0"' in versions
    assert 'backend "s3" {}' in versions
    assert 'source  = "hashicorp/aws"' in versions or 'source = "hashicorp/aws"' in versions
    assert re.search(r'version\s*=\s*"~> 6\.\d+"', versions)
    # The owner passes use_lockfile at init; CI runs Terraform 1.9.8.
    assert "use_lockfile =" not in versions

    lock = _read(".terraform.lock.hcl")
    assert 'provider "registry.terraform.io/hashicorp/aws"' in lock
    assert re.search(r'version\s+=\s+"6\.\d+\.\d+"', lock)


def test_default_tags_mark_every_resource_as_rudder() -> None:
    providers = _read("providers.tf")

    assert "default_tags" in providers
    assert 'platform   = "rudder"' in providers
    assert 'managed-by = "terraform"' in providers


def test_shared_variables_keep_the_gcp_names_and_guards() -> None:
    assert "default     = true" in _variable("deletion_protection")
    assert "default     = true" in _variable("enable_workloads_pool")
    assert 'default     = "ap-south-1"' in _variable("region")
    assert 'default     = "rudder-eks"' in _variable("cluster_name")
    assert 'default     = "t3.large"' in _variable("node_instance_type")

    dns_name = _variable("dns_name")
    assert "default" not in dns_name
    assert r'regex("^[a-z0-9.-]+\\.$", var.dns_name)' in dns_name

    retention = _variable("backup_retention_days")
    assert "var.backup_retention_days >= 7" in retention

    cidrs = _variable("api_authorized_cidrs")
    assert "default" not in cidrs
    assert '"0.0.0.0/0"' in cidrs

    for name in (
        "alert_notification_emails",
        "monthly_budget_amount",
        "cluster_admin_principal_arns",
    ):
        _variable(name)


def test_arm64_instance_types_are_refused() -> None:
    validation = _variable("node_instance_type")
    pattern = re.search(r'regex\("(.+?)", var\.node_instance_type\)', validation)
    assert pattern
    regex = re.compile(pattern.group(1).replace("\\\\", "\\"))

    for arm in ("t4g.large", "m7g.large", "c7gn.xlarge", "r8g.large", "a1.large", "m6gd.large"):
        assert regex.search(arm), arm
    for x86 in ("t3.large", "m6i.large", "c6a.large", "m7i-flex.large", "r5.large", "g4dn.xlarge"):
        assert not regex.search(x86), x86


def test_network_has_one_nat_gateway_and_load_balancer_subnet_tags() -> None:
    network = _read("network.tf")

    assert network.count('resource "aws_nat_gateway"') == 1
    nat = _resource(network, "aws_nat_gateway", "rudder")
    assert "count" not in nat and "for_each" not in nat
    assert "Cost trade-off" in network

    assert '"kubernetes.io/role/elb"                    = "1"' in network
    assert '"kubernetes.io/role/internal-elb"           = "1"' in network
    assert 'resource "aws_internet_gateway" "rudder"' in network
    assert "var.availability_zone_count >= 2 && var.availability_zone_count <= 3" in _variable(
        "availability_zone_count"
    )

    # Nodes are never public.
    public = _resource(network, "aws_subnet", "public")
    assert "map_public_ip_on_launch = false" in public


def test_cluster_uses_access_entries_restricted_endpoint_and_standard_support() -> None:
    cluster = _resource(_read("cluster.tf"), "aws_eks_cluster", "rudder")

    assert 'authentication_mode                         = "API"' in cluster
    assert "bootstrap_cluster_creator_admin_permissions = false" in cluster
    assert "endpoint_private_access = true" in cluster
    assert "endpoint_public_access  = true" in cluster
    assert "public_access_cidrs     = var.api_authorized_cidrs" in cluster
    assert 'support_type = "STANDARD"' in cluster
    assert 'enabled_cluster_log_types = ["api", "audit"]' in cluster
    assert "aws_cloudwatch_log_group.cluster" in cluster
    assert "deletion_protection = var.deletion_protection" in cluster

    log_group = _resource(_read("monitoring.tf"), "aws_cloudwatch_log_group", "cluster")
    assert 'name              = "/aws/eks/${var.cluster_name}/cluster"' in log_group
    assert "retention_in_days = 7" in log_group


def test_cluster_admins_are_explicit_access_entries() -> None:
    cluster_tf = _read("cluster.tf")
    entry = _resource(cluster_tf, "aws_eks_access_entry", "admins")
    association = _resource(cluster_tf, "aws_eks_access_policy_association", "admins")

    assert "toset(var.cluster_admin_principal_arns)" in entry
    assert "AmazonEKSClusterAdminPolicy" in association
    assert 'type = "cluster"' in association


def test_node_metadata_is_unreachable_from_pods() -> None:
    template = _resource(_read("cluster.tf"), "aws_launch_template", "nodes")

    assert 'http_tokens                 = "required"' in template
    assert "http_put_response_hop_limit = 1" in template
    assert "encrypted             = true" in template
    for group in ("system", "platform", "workloads"):
        node_group = _resource(_read("cluster.tf"), "aws_eks_node_group", group)
        assert "launch_template {" in node_group
        assert "aws_launch_template.nodes[" in node_group


def test_system_pool_is_untainted_for_eks_add_ons() -> None:
    system = _resource(_read("cluster.tf"), "aws_eks_node_group", "system")

    assert 'labels = { "rudder.pool" = "system" }' in system
    assert "taint {" not in system
    assert "min_size     = 1" in system
    assert "max_size     = 3" in system


def test_platform_pool_is_labelled_and_tainted() -> None:
    platform = _resource(_read("cluster.tf"), "aws_eks_node_group", "platform")

    assert 'labels = { "rudder.pool" = "platform" }' in platform
    assert 'key    = "rudder.pool"' in platform
    assert 'value  = "platform"' in platform
    assert 'effect = "NO_SCHEDULE"' in platform
    assert "min_size     = 1" in platform
    assert "max_size     = 3" in platform


def test_workloads_pool_is_optional_untainted_and_has_room_for_buildkit() -> None:
    cluster_tf = _read("cluster.tf")
    workloads = _resource(cluster_tf, "aws_eks_node_group", "workloads")

    assert "count = var.enable_workloads_pool ? 1 : 0" in workloads
    assert 'labels = { "rudder.pool" = "workloads" }' in workloads
    assert "taint {" not in workloads
    assert "min_size     = 1" in workloads
    assert "max_size     = 5" in workloads
    assert 'aws_launch_template.nodes["workloads"]' in workloads

    disk = _variable("workloads_node_disk_size_gb")
    assert "default     = 50" in disk
    assert "var.workloads_node_disk_size_gb >= 50" in disk


def test_node_groups_run_amd64_on_demand() -> None:
    cluster_tf = _read("cluster.tf")
    for group in ("system", "platform", "workloads"):
        node_group = _resource(cluster_tf, "aws_eks_node_group", group)
        assert 'ami_type        = "AL2023_x86_64_STANDARD"' in node_group
        assert 'capacity_type   = "ON_DEMAND"' in node_group
        assert "instance_types  = [var.node_instance_type]" in node_group


def test_add_ons_enforce_network_policy_and_use_pod_identity() -> None:
    cluster_tf = _read("cluster.tf")
    addon_names = re.findall(r'addon_name\s+=\s+"([a-z-]+)"', cluster_tf)
    assert sorted(addon_names) == sorted(
        ["vpc-cni", "coredns", "kube-proxy", "eks-pod-identity-agent", "aws-ebs-csi-driver"]
    )

    vpc_cni = _resource(cluster_tf, "aws_eks_addon", "vpc_cni")
    assert 'enableNetworkPolicy = "true"' in vpc_cni

    ebs = _resource(cluster_tf, "aws_eks_addon", "ebs_csi")
    assert "pod_identity_association {" in ebs
    assert 'service_account = "ebs-csi-controller-sa"' in ebs
    assert "service_account_role_arn" not in cluster_tf


def test_every_pod_identity_role_trusts_only_eks_pod_identity() -> None:
    identity = _read("identity.tf")

    for document in ("pod_identity_trust", "backup_trust"):
        trust = _block(identity, f'data "aws_iam_policy_document" "{document}"')
        assert '"pods.eks.amazonaws.com"' in trust
        assert 'actions = ["sts:AssumeRole", "sts:TagSession"]' in trust
        assert "aws:RequestTag/eks-cluster-name" in trust
        assert "aws:RequestTag/kubernetes-namespace" in trust

    pod_trust = _block(identity, 'data "aws_iam_policy_document" "pod_identity_trust"')
    assert "aws:RequestTag/kubernetes-service-account" in pod_trust
    backup_trust = _block(identity, 'data "aws_iam_policy_document" "backup_trust"')
    assert '"rudder-*"' in backup_trust

    roles = re.findall(r'resource "aws_iam_role" "([a-z_]+)"', identity)
    assert set(roles) == {
        "cluster",
        "nodes",
        "runtime",
        "backup_identity_broker",
        "cert_manager",
        "external_dns",
        "secret_sync",
        "ebs_csi",
        "backup",
    }
    for role in set(roles) - {"cluster", "nodes"}:
        block = _resource(identity, "aws_iam_role", role)
        assert (
            "data.aws_iam_policy_document.pod_identity_trust" in block
            or "data.aws_iam_policy_document.backup_trust" in block
        ), role
    # No IRSA: no OIDC provider and no web-identity trust.
    everything = _all_terraform()
    assert "aws_iam_openid_connect_provider" not in everything
    assert "AssumeRoleWithWebIdentity" not in everything


def test_platform_service_accounts_match_the_manifests() -> None:
    identity = _read("identity.tf")
    expected = {
        "runtime": ("rudder-system", "rudder-control-plane"),
        "backup_identity_broker": ("rudder-system", "rudder-backup-identity-broker"),
        "cert_manager": ("cert-manager", "cert-manager"),
        "external_dns": ("external-dns", "external-dns"),
        "secret_sync": ("external-secrets", "external-secrets"),
        "ebs_csi": ("kube-system", "ebs-csi-controller-sa"),
    }
    for key, (namespace, service_account) in expected.items():
        entry = re.search(rf"\n    {key} = \{{(.*?)\n    \}}", identity, re.S)
        assert entry, key
        assert f'namespace       = "{namespace}"' in entry.group(1), key
        assert f'service_account = "{service_account}"' in entry.group(1), key

    for key in ("runtime", "backup_identity_broker", "cert_manager", "external_dns", "secret_sync"):
        _resource(identity, "aws_eks_pod_identity_association", key)

    overlays = REPOSITORY_ROOT / "infra/aws/kubernetes"
    assert "name: rudder-control-plane" in (overlays / "control-plane.yaml").read_text()
    assert (
        "name: rudder-backup-identity-broker"
        in (overlays / "backup-identity-broker.yaml").read_text()
    )
    assert "name: external-dns" in (overlays / "external-dns-values.yaml").read_text()


def test_runtime_role_pushes_only_rudder_repositories() -> None:
    runtime = _block(_read("identity.tf"), 'data "aws_iam_policy_document" "runtime"')

    assert '"ecr:GetAuthorizationToken"' in runtime
    for action in ("PutImage", "CreateRepository", "DescribeRepositories", "BatchGetImage"):
        assert f'"ecr:{action}"' in runtime
    assert ":repository/rudder/*" in runtime
    assert '"ecr:*"' not in runtime


def test_backup_role_is_scoped_to_its_namespace_prefix() -> None:
    backup = _block(_read("identity.tf"), 'data "aws_iam_policy_document" "backup"')

    assert '"s3:ListBucket"' in backup
    assert 'variable = "s3:prefix"' in backup
    assert '"rudder/$${aws:PrincipalTag/kubernetes-namespace}/*"' in backup
    assert '"${aws_s3_bucket.backups.arn}/rudder/$${aws:PrincipalTag/kubernetes-namespace}/*"' in (
        backup
    )
    for action in ("GetObject", "PutObject", "DeleteObject"):
        assert f'"s3:{action}"' in backup
    assert '"s3:*"' not in backup


def test_broker_can_only_bind_and_unbind_the_backup_role_on_this_cluster() -> None:
    broker = _block(_read("identity.tf"), 'data "aws_iam_policy_document" "backup_identity_broker"')

    for action in (
        "eks:CreatePodIdentityAssociation",
        "eks:ListPodIdentityAssociations",
        "eks:DescribePodIdentityAssociation",
        "eks:DeletePodIdentityAssociation",
    ):
        assert f'"{action}"' in broker
    assert "aws_eks_cluster.rudder.arn" in broker
    assert ":podidentityassociation/${var.cluster_name}/*" in broker
    # Environment deletion: delete only associations on this cluster, never
    # cluster-wide or account-wide.
    delete = broker[broker.index('sid       = "DeleteAssociationsOnThisCluster"') :]
    delete = delete[: delete.index("\n  }")]
    assert '"eks:DeletePodIdentityAssociation"' in delete
    assert (
        'resources = ["arn:${local.partition}:eks:${var.region}:${local.account_id}:'
        'podidentityassociation/${var.cluster_name}/*"]'
    ) in delete
    assert '"iam:PassRole"' in broker
    assert "resources = [aws_iam_role.backup.arn]" in broker
    assert 'variable = "iam:PassedToService"' in broker
    assert '"pods.eks.amazonaws.com"' in broker
    for forbidden in ("iam:PutRolePolicy", "iam:UpdateAssumeRolePolicy", "iam:AttachRolePolicy"):
        assert forbidden not in broker


def test_dns_writers_are_scoped_to_the_rudder_zone() -> None:
    identity = _read("identity.tf")
    cert_manager = _block(identity, 'data "aws_iam_policy_document" "cert_manager"')
    external_dns = _block(identity, 'data "aws_iam_policy_document" "external_dns"')

    assert "resources = [aws_route53_zone.rudder.arn]" in cert_manager
    assert '"route53:ChangeResourceRecordSetsRecordTypes"' in cert_manager
    assert 'values   = ["TXT"]' in cert_manager
    assert "resources = [aws_route53_zone.rudder.arn]" in external_dns
    assert '"route53:ChangeResourceRecordSets"' in external_dns


def test_secret_sync_reads_exactly_one_secret_without_a_value() -> None:
    identity = _read("identity.tf")
    secret_sync = _block(identity, 'data "aws_iam_policy_document" "secret_sync"')
    secret = _resource(identity, "aws_secretsmanager_secret", "control_plane_runtime")

    assert "resources = [aws_secretsmanager_secret.control_plane_runtime.arn]" in secret_sync
    assert '"secretsmanager:GetSecretValue"' in secret_sync
    assert '"secretsmanager:DescribeSecret"' in secret_sync
    assert 'name                    = "rudder-control-plane-runtime"' in secret
    assert "recovery_window_in_days = 7" in secret
    assert "aws_secretsmanager_secret_version" not in _all_terraform()


def test_deletion_guards_are_always_on() -> None:
    storage = _read("storage.tf")
    registry = _read("registry.tf")
    dns = _read("dns.tf")

    assert "force_destroy = false" in _resource(storage, "aws_s3_bucket", "backups")
    assert "force_delete         = false" in _resource(
        registry, "aws_ecr_repository", "control_plane"
    )
    assert "force_destroy = false" in _resource(dns, "aws_route53_zone", "rudder")
    everything = _all_terraform()
    assert "force_destroy = true" not in everything
    assert not re.search(r"force_delete\s*=\s*true", everything)


def test_control_plane_repository_is_immutable_and_scanned() -> None:
    registry = _read("registry.tf")
    repository = _resource(registry, "aws_ecr_repository", "control_plane")

    assert 'name                 = "rudder/control-plane"' in repository
    assert 'image_tag_mutability = "IMMUTABLE"' in repository
    assert "scan_on_push = true" in repository
    scanning = _resource(registry, "aws_ecr_registry_scanning_configuration", "rudder")
    assert 'filter      = "rudder/*"' in scanning


def test_backup_bucket_is_private_versioned_encrypted_and_tls_only() -> None:
    storage = _read("storage.tf")

    for setting in (
        "block_public_acls       = true",
        "block_public_policy     = true",
        "ignore_public_acls      = true",
        "restrict_public_buckets = true",
    ):
        assert setting in storage
    assert 'status = "Enabled"' in _resource(storage, "aws_s3_bucket_versioning", "backups")
    assert 'sse_algorithm = "AES256"' in storage
    tls = _block(storage, 'data "aws_iam_policy_document" "backups_tls_only"')
    assert 'effect  = "Deny"' in tls
    assert 'variable = "aws:SecureTransport"' in tls
    assert 'values   = ["false"]' in tls


def test_backup_lifecycle_matches_the_prefix_cnpg_writes() -> None:
    lifecycle = _resource(_read("storage.tf"), "aws_s3_bucket_lifecycle_configuration", "backups")

    assert 'prefix = "rudder/"' in lifecycle
    assert '"cnpg/"' not in lifecycle
    assert "noncurrent_days = var.backup_retention_days" in lifecycle

    runtime_source = (REPOSITORY_ROOT / "control-plane/rudder_cp/runtime/kubernetes.py").read_text(
        encoding="utf-8"
    )
    assert "/rudder/" in runtime_source


def test_monthly_budget_alerts_at_fifty_ninety_and_one_hundred_percent() -> None:
    budget = _resource(_read("monitoring.tf"), "aws_budgets_budget", "monthly")

    assert 'budget_type  = "COST"' in budget
    assert 'time_unit    = "MONTHLY"' in budget
    assert "var.monthly_budget_amount" in budget
    thresholds = re.findall(r"threshold\s+=\s+(\d+)", budget)
    assert sorted(int(value) for value in thresholds) == [50, 90, 100]
    assert budget.count("subscriber_email_addresses = var.alert_notification_emails") == 3


@pytest.mark.parametrize("pattern", ["aws_iam_access_key", "aws_iam_user", "secret_access_key"])
def test_no_static_aws_keys_anywhere(pattern: str) -> None:
    for path in AWS_DIR.rglob("*"):
        if path.is_file() and ".terraform" not in path.parts:
            assert pattern not in path.read_text(encoding="utf-8", errors="ignore"), path


def test_outputs_give_the_bootstrap_everything_it_needs() -> None:
    outputs = _read("outputs.tf")
    for name in (
        "cluster_name",
        "cluster_arn",
        "control_plane_endpoint_cidr",
        "ecr_repository_prefix",
        "backup_bucket",
        "dns_zone_id",
        "dns_name_servers",
        "runtime_role_arn",
        "backup_role_arn",
        "backup_identity_broker_role_arn",
        "control_plane_runtime_secret_name",
    ):
        assert f'output "{name}"' in outputs, name


def test_api_endpoint_cidr_is_a_dedicated_subnet_range_not_a_host() -> None:
    network = _read("network.tf")
    cluster = _resource(_read("cluster.tf"), "aws_eks_cluster", "rudder")

    assert "control_plane_cidr = cidrsubnet(var.vpc_cidr, 8, 255)" in network
    assert "subnet_ids              = aws_subnet.control_plane[*].id" in cluster
    assert "value = local.control_plane_cidr" in _read("outputs.tf")


def test_tfvars_example_has_no_real_values_and_gitignore_hides_tfvars() -> None:
    example = _read("envs/production.tfvars.example")
    assert 'dns_name = "rudder.example.com."' in example
    assert "example.com" in example
    assert "111122223333" in example  # the AWS documentation account ID

    gitignore = (AWS_DIR / ".gitignore").read_text(encoding="utf-8")
    assert "terraform/envs/*.tfvars" in gitignore
    assert "!terraform/envs/*.tfvars.example" in gitignore
    assert "terraform/.terraform/" in gitignore
    assert "terraform/*.tfstate" in gitignore

"""Contracts for the EKS platform overlays in ``infra/aws/kubernetes``.

The overlays replace the GKE-specific parts of ``infra/kubernetes/platform``
(identity annotations, ExternalDNS provider, DNS-01 solver, secret store) and
add a gp3 StorageClass. The tests render every ``${VAR}`` placeholder with a
dummy value, parse the YAML, and check the target, the pools, the absence of
GKE and IRSA annotations, and that the bootstrap exports every placeholder.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
OVERLAY_DIR = REPOSITORY_ROOT / "infra/aws/kubernetes"
BOOTSTRAP = REPOSITORY_ROOT / "infra/aws/scripts/bootstrap-platform.sh"
OVERLAYS = (
    "control-plane.yaml",
    "backup-identity-broker.yaml",
    "external-dns-values.yaml",
    "cluster-issuer.yaml",
    "secret-store.yaml",
    "storageclass.yaml",
)
PLACEHOLDER = re.compile(r"\$\{([A-Z0-9_]+)\}")
BUILDKIT_ADDR = "tcp://buildkitd.rudder-build.svc.cluster.local:1234"
BUILDKIT_SERVER_NAME = "buildkitd.rudder-build.svc.cluster.local"


def _text(name: str) -> str:
    return (OVERLAY_DIR / name).read_text(encoding="utf-8")


def _render(text: str) -> str:
    # 10.0.0.10 keeps CIDR placeholders such as "${IP}/32" valid.
    return PLACEHOLDER.sub(
        lambda match: (
            "10.0.0.10" if match.group(1).endswith("_IP") else f"x-{match.group(1).lower()}"
        ),
        text,
    )


def _documents(name: str) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(_render(_text(name))) if doc is not None]


def _one(name: str, kind: str) -> dict[str, Any]:
    matches = [doc for doc in _documents(name) if doc.get("kind") == kind]
    assert len(matches) == 1, f"expected one {kind} in {name}"
    return matches[0]


def _env(name: str) -> dict[str, Any]:
    deployment = _one(name, "Deployment")
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return {item["name"]: item.get("value", item.get("valueFrom")) for item in container["env"]}


def test_overlay_set_is_complete_and_parses() -> None:
    assert sorted(path.name for path in OVERLAY_DIR.iterdir()) == sorted(OVERLAYS)
    for name in OVERLAYS:
        assert _documents(name), name


@pytest.mark.parametrize("name", OVERLAYS)
def test_no_gke_or_irsa_identity_annotations(name: str) -> None:
    text = _text(name)
    assert "iam.gke.io" not in text
    assert "eks.amazonaws.com/role-arn" not in text
    assert "google" not in text.lower()
    assert "RUDDER_GCP_" not in text


def test_control_plane_targets_eks_and_the_workloads_pool() -> None:
    env = _env("control-plane.yaml")

    assert env["RUDDER_KUBERNETES_TARGET"] == "eks"
    assert env["RUDDER_KUBERNETES_WORKLOAD_POOL"] == "workloads"
    assert env["RUDDER_RUNTIME"] == "kubernetes"
    assert env["RUDDER_KUBERNETES_POSTGRES_OPERATOR"] == "cloudnativepg"
    assert env["RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL"] == (
        "http://rudder-backup-identity-broker.rudder-system.svc.cluster.local"
    )
    for name in (
        "RUDDER_AWS_REGION",
        "RUDDER_REGISTRY",
        "RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET",
        "RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY",
        "RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR",
        "RUDDER_KUBERNETES_CERTIFICATE_ISSUER",
    ):
        assert name in env, name
    for gcp_only in ("RUDDER_KUBERNETES_BACKUP_GCS_BUCKET", "RUDDER_GCP_PROJECT_ID"):
        assert gcp_only not in env


def test_control_plane_itself_stays_on_the_tainted_platform_pool() -> None:
    spec = _one("control-plane.yaml", "Deployment")["spec"]["template"]["spec"]

    assert spec["nodeSelector"] == {"rudder.pool": "platform"}
    assert spec["tolerations"] == [
        {"key": "rudder.pool", "operator": "Equal", "value": "platform", "effect": "NoSchedule"}
    ]
    assert spec["serviceAccountName"] == "rudder-control-plane"
    service_account = _one("control-plane.yaml", "ServiceAccount")
    assert "annotations" not in service_account["metadata"]


def test_control_plane_dials_buildkit_over_mutual_tls() -> None:
    env = _env("control-plane.yaml")
    spec = _one("control-plane.yaml", "Deployment")["spec"]["template"]["spec"]
    (container,) = spec["containers"]

    assert env["RUDDER_BUILDKIT_ADDR"] == BUILDKIT_ADDR
    assert env["RUDDER_BUILDKIT_TLS_SERVER_NAME"] == BUILDKIT_SERVER_NAME
    mount = {item["name"]: item for item in container["volumeMounts"]}["buildkit-tls"]
    assert mount["readOnly"] is True
    for setting, file_name in (
        ("RUDDER_BUILDKIT_TLS_CA_FILE", "ca.crt"),
        ("RUDDER_BUILDKIT_TLS_CERT_FILE", "tls.crt"),
        ("RUDDER_BUILDKIT_TLS_KEY_FILE", "tls.key"),
    ):
        assert env[setting] == f"{mount['mountPath']}/{file_name}"
    volume = {item["name"]: item for item in spec["volumes"]}["buildkit-tls"]
    assert volume["secret"]["secretName"] == "rudder-buildkit-client-tls"


def test_backups_are_off_until_a_paid_session_proves_them() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    assert (
        'RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY="${RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY:-false}"'
        in bootstrap
    )


def test_broker_runs_the_eks_implementation_with_its_variables() -> None:
    env = _env("backup-identity-broker.yaml")

    assert env["RUDDER_KUBERNETES_TARGET"] == "eks"
    assert set(env) == {
        "RUDDER_KUBERNETES_TARGET",
        "RUDDER_AWS_REGION",
        "RUDDER_AWS_EKS_CLUSTER_NAME",
        "RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN",
    }
    service_account = _one("backup-identity-broker.yaml", "ServiceAccount")
    assert "annotations" not in service_account["metadata"]


def test_broker_network_policy_allows_the_pod_identity_agent_not_gke_metadata() -> None:
    policy = _one("backup-identity-broker.yaml", "NetworkPolicy")
    egress = policy["spec"]["egress"]
    cidrs = [
        peer["ipBlock"]["cidr"]
        for rule in egress
        for peer in rule.get("to", [])
        if "ipBlock" in peer
    ]

    assert "169.254.170.23/32" in cidrs
    assert "169.254.169.252/32" not in cidrs
    assert "169.254.169.254/32" not in cidrs
    agent_rule = next(
        rule
        for rule in egress
        if any(
            peer.get("ipBlock", {}).get("cidr") == "169.254.170.23/32"
            for peer in rule.get("to", [])
        )
    )
    assert agent_rule["ports"] == [{"protocol": "TCP", "port": 80}]
    ingress = policy["spec"]["ingress"]
    assert ingress[0]["from"] == [
        {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "rudder-control-plane"}}}
    ]


def test_external_dns_uses_the_aws_provider_with_the_gcp_filters() -> None:
    values = yaml.safe_load(_text("external-dns-values.yaml"))
    gcp = yaml.safe_load(
        (REPOSITORY_ROOT / "infra/kubernetes/platform/external-dns-values.yaml").read_text(
            encoding="utf-8"
        )
    )

    assert values["provider"] == {"name": "aws"}
    assert values["txtOwnerId"] == "rudder-${RUDDER_EKS_CLUSTER}"
    for key in ("sources", "policy", "registry", "domainFilters", "labelFilter", "serviceAccount"):
        assert values[key] == gcp[key], key
    assert values["extraArgs"]["zone-id-filter"] == "${RUDDER_ROUTE53_ZONE_ID}"
    assert values["extraArgs"]["ingress-class"] == "nginx"


def test_cluster_issuer_uses_route53_pinned_to_the_zone() -> None:
    issuer = _one("cluster-issuer.yaml", "ClusterIssuer")
    (solver,) = issuer["spec"]["acme"]["solvers"]
    route53 = solver["dns01"]["route53"]

    assert route53["hostedZoneID"] == "x-rudder_route53_zone_id"
    # Ambient Pod Identity credentials: no keys, no role to assume.
    for forbidden in ("accessKeyID", "secretAccessKeySecretRef", "role", "auth"):
        assert forbidden not in route53


def test_secret_store_uses_the_controller_pod_identity() -> None:
    store = _one("secret-store.yaml", "SecretStore")
    aws = store["spec"]["provider"]["aws"]

    assert aws["service"] == "SecretsManager"
    assert aws["region"] == "x-rudder_aws_region"
    assert "auth" not in aws
    external = _one("secret-store.yaml", "ExternalSecret")
    assert external["spec"]["secretStoreRef"]["name"] == store["metadata"]["name"]
    assert external["spec"]["target"]["name"] == "rudder-control-plane-runtime"


def test_storage_class_is_the_default_encrypted_gp3_ebs_class() -> None:
    storage_class = _one("storageclass.yaml", "StorageClass")

    assert storage_class["provisioner"] == "ebs.csi.aws.com"
    assert storage_class["parameters"]["type"] == "gp3"
    assert storage_class["parameters"]["encrypted"] == "true"
    assert storage_class["metadata"]["annotations"] == {
        "storageclass.kubernetes.io/is-default-class": "true"
    }
    assert storage_class["volumeBindingMode"] == "WaitForFirstConsumer"
    assert storage_class["reclaimPolicy"] == "Delete"


def test_bootstrap_exports_every_overlay_placeholder() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    exported = {
        name
        for line in bootstrap.splitlines()
        if line.startswith("export ")
        for name in line.split()[1:]
    }
    used = {name for overlay in OVERLAYS for name in PLACEHOLDER.findall(_text(overlay))}
    # The portable manifests that bootstrap renders use these too.
    for manifest in ("control-plane-ingress.yaml", "control-plane-migration.yaml"):
        used |= set(
            PLACEHOLDER.findall(
                (REPOSITORY_ROOT / "infra/kubernetes/platform" / manifest).read_text(
                    encoding="utf-8"
                )
            )
        )
    assert used - exported == set()


def test_bootstrap_applies_every_overlay_and_the_buildkit_component() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")

    for name in OVERLAYS:
        assert f"$overlay_dir/{name}" in bootstrap, name
    for name in (
        "namespace.yaml",
        "certificates.yaml",
        "buildkitd.yaml",
        "service.yaml",
        "networkpolicy.yaml",
    ):
        assert f"$buildkit_dir/{name}" in bootstrap, name
    assert "envsubst '${RUDDER_BUILDKIT_POOL}' < \"$buildkit_dir/buildkitd.yaml\"" in bootstrap
    # cert-manager must be installed before the BuildKit certificates.
    assert bootstrap.index("jetstack/cert-manager") < bootstrap.index(
        "$buildkit_dir/certificates.yaml"
    )
    # Portable platform manifests that GKE also uses.
    for name in (
        "namespace.yaml",
        "rbac.yaml",
        "control-plane-database.yaml",
        "control-plane-migration.yaml",
        "control-plane-ingress.yaml",
        "cloudnativepg.yaml",
    ):
        assert f"$platform_dir/{name}" in bootstrap, name
    for gke_only in ("$platform_dir/control-plane.yaml", "$platform_dir/external-secrets.yaml"):
        assert gke_only not in bootstrap

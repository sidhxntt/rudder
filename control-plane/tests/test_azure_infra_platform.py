"""Contracts for the AKS platform overlays in ``infra/azure/kubernetes``.

The overlays replace the GKE-specific pieces of ``infra/kubernetes/platform``
(Workload Identity annotations, Cloud DNS, Secret Manager) with their Azure
equivalents. Offline only: nothing here talks to Azure or a cluster.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
OVERLAYS = REPOSITORY_ROOT / "infra/azure/kubernetes"
BOOTSTRAP = REPOSITORY_ROOT / "infra/azure/scripts/bootstrap-platform.sh"
IDENTITY_TF = REPOSITORY_ROOT / "infra/azure/terraform/identity.tf"
WI_USE = "azure.workload.identity/use"
WI_CLIENT_ID = "azure.workload.identity/client-id"


def _text(name: str) -> str:
    return (OVERLAYS / name).read_text(encoding="utf-8")


def _docs(name: str) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(_text(name)) if doc]


def _one(name: str, kind: str, object_name: str | None = None) -> dict[str, Any]:
    matches = [
        doc
        for doc in _docs(name)
        if doc["kind"] == kind and (object_name is None or doc["metadata"]["name"] == object_name)
    ]
    assert len(matches) == 1, (name, kind, object_name)
    return matches[0]


def _env(deployment: dict[str, Any]) -> dict[str, str]:
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {item["name"]: item.get("value", "") for item in container["env"] if "value" in item}


def _without_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def test_overlays_parse_and_carry_no_gke_identity() -> None:
    for path in sorted(OVERLAYS.glob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        content = _without_comments(text)
        assert "iam.gke.io" not in content, path.name
        assert "eks.amazonaws.com" not in content, path.name
        list(yaml.safe_load_all(text))


def test_control_plane_targets_aks_on_the_platform_pool() -> None:
    deployment = _one("control-plane.yaml", "Deployment", "rudder-control-plane")
    env = _env(deployment)
    assert env["RUDDER_KUBERNETES_TARGET"] == "aks"
    assert env["RUDDER_KUBERNETES_WORKLOAD_POOL"] == "workloads"
    assert env["RUDDER_RUNTIME"] == "kubernetes"
    assert env["RUDDER_KUBERNETES_POSTGRES_OPERATOR"] == "cloudnativepg"

    pod = deployment["spec"]["template"]
    assert pod["metadata"]["labels"][WI_USE] == "true"
    assert pod["spec"]["serviceAccountName"] == "rudder-control-plane"
    assert pod["spec"]["nodeSelector"] == {"rudder.pool": "platform"}
    assert pod["spec"]["tolerations"] == [
        {"key": "rudder.pool", "operator": "Equal", "value": "platform", "effect": "NoSchedule"}
    ]


def test_control_plane_uses_azure_backup_settings_and_no_gcp_settings() -> None:
    env = _env(_one("control-plane.yaml", "Deployment", "rudder-control-plane"))
    for name in (
        "RUDDER_KUBERNETES_BACKUP_AZURE_STORAGE_ACCOUNT",
        "RUDDER_KUBERNETES_BACKUP_AZURE_CONTAINER",
        "RUDDER_KUBERNETES_BACKUP_AZURE_CLIENT_ID",
        "RUDDER_KUBERNETES_BACKUP_AZURE_IDENTITY_READY",
        "RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL",
    ):
        assert name in env
    assert not [
        name for name in env if name.startswith(("RUDDER_GCP_", "RUDDER_KUBERNETES_BACKUP_GCS"))
    ]
    assert "RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT" not in env

    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    # Backups stay off until a paid session proves them.
    assert ': "${RUDDER_AZURE_BACKUP_IDENTITY_READY:=false}"' in bootstrap


def test_control_plane_dials_buildkit_over_mtls() -> None:
    deployment = _one("control-plane.yaml", "Deployment", "rudder-control-plane")
    env = _env(deployment)
    assert env["RUDDER_BUILDKIT_ADDR"] == "tcp://buildkitd.rudder-build.svc.cluster.local:1234"
    assert env["RUDDER_BUILDKIT_TLS_SERVER_NAME"] == "buildkitd.rudder-build.svc.cluster.local"

    pod = deployment["spec"]["template"]["spec"]
    volume = next(item for item in pod["volumes"] if item["name"] == "buildkit-client-tls")
    assert volume["secret"]["secretName"] == "rudder-buildkit-client-tls"
    mount = next(
        item
        for item in pod["containers"][0]["volumeMounts"]
        if item["name"] == "buildkit-client-tls"
    )
    assert mount["readOnly"] is True
    for setting, key in (
        ("RUDDER_BUILDKIT_TLS_CA_FILE", "ca.crt"),
        ("RUDDER_BUILDKIT_TLS_CERT_FILE", "tls.crt"),
        ("RUDDER_BUILDKIT_TLS_KEY_FILE", "tls.key"),
    ):
        assert env[setting] == f"{mount['mountPath']}/{key}"


@pytest.mark.parametrize(
    ("file", "name", "client_id"),
    [
        (
            "control-plane-serviceaccount.yaml",
            "rudder-control-plane",
            "${RUDDER_RUNTIME_CLIENT_ID}",
        ),
        (
            "backup-identity-broker.yaml",
            "rudder-backup-identity-broker",
            "${RUDDER_BACKUP_IDENTITY_BROKER_CLIENT_ID}",
        ),
        ("secret-store.yaml", "rudder-secret-sync", "${RUDDER_SECRET_SYNC_CLIENT_ID}"),
    ],
)
def test_service_accounts_name_their_own_identity(file: str, name: str, client_id: str) -> None:
    account = _one(file, "ServiceAccount", name)
    assert account["metadata"]["namespace"] == "rudder-system"
    assert account["metadata"]["annotations"][WI_CLIENT_ID] == client_id


def test_service_accounts_match_the_terraform_federations() -> None:
    identity = IDENTITY_TF.read_text(encoding="utf-8")
    subjects = set(re.findall(r'"system:serviceaccount:([a-z0-9-]+):([a-z0-9-]+)"', identity))
    assert subjects == {
        ("rudder-system", "rudder-control-plane"),
        ("rudder-system", "rudder-backup-identity-broker"),
        ("rudder-system", "rudder-secret-sync"),
        ("cert-manager", "cert-manager"),
        ("external-dns", "external-dns"),
    }
    values = yaml.safe_load(_text("external-dns-values.yaml"))
    assert ("external-dns", values["serviceAccount"]["name"]) in subjects


def test_backup_broker_targets_aks_with_the_spec_variables() -> None:
    deployment = _one("backup-identity-broker.yaml", "Deployment", "rudder-backup-identity-broker")
    env = _env(deployment)
    assert env["RUDDER_KUBERNETES_TARGET"] == "aks"
    for name in (
        "RUDDER_AZURE_SUBSCRIPTION_ID",
        "RUDDER_AZURE_RESOURCE_GROUP",
        "RUDDER_AZURE_BACKUP_IDENTITY_NAME",
        "RUDDER_AZURE_AKS_OIDC_ISSUER_URL",
    ):
        assert name in env
    assert "RUDDER_GCP_PROJECT_ID" not in env
    assert deployment["spec"]["template"]["metadata"]["labels"][WI_USE] == "true"


def test_backup_broker_network_policy_has_no_gke_metadata_proxy() -> None:
    policy = _one("backup-identity-broker.yaml", "NetworkPolicy")
    assert policy["spec"]["policyTypes"] == ["Ingress", "Egress"]
    assert policy["spec"]["ingress"][0]["from"] == [
        {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "rudder-control-plane"}}}
    ]
    assert "169.254.169.252" not in _without_comments(_text("backup-identity-broker.yaml"))
    ports = [port for rule in policy["spec"]["egress"] for port in rule.get("ports", [])]
    assert {"protocol": "TCP", "port": 443} in ports


def test_backup_broker_may_only_get_namespaces() -> None:
    """The cap reclaim tells a deleted environment from a live one by reading
    its namespace; that is the broker's entire Kubernetes API access."""

    role = _one("backup-identity-broker.yaml", "ClusterRole", "rudder-backup-identity-broker")
    assert role["rules"] == [{"apiGroups": [""], "resources": ["namespaces"], "verbs": ["get"]}]
    binding = _one(
        "backup-identity-broker.yaml", "ClusterRoleBinding", "rudder-backup-identity-broker"
    )
    assert binding["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "rudder-backup-identity-broker",
            "namespace": "rudder-system",
        }
    ]
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "rudder-backup-identity-broker",
    }


def test_external_dns_uses_azure_workload_identity_scoped_like_gcp() -> None:
    values = yaml.safe_load(_text("external-dns-values.yaml"))
    assert values["provider"]["name"] == "azure"
    assert values["policy"] == "sync"
    assert values["registry"] == "txt"
    assert values["txtOwnerId"] == "rudder-${RUDDER_AKS_CLUSTER}"
    assert values["domainFilters"] == ["${RUDDER_DNS_NAME}"]
    assert values["labelFilter"] == "app.kubernetes.io/managed-by=rudder"
    assert values["podLabels"][WI_USE] == "true"
    assert (
        values["serviceAccount"]["annotations"][WI_CLIENT_ID] == "${RUDDER_EXTERNAL_DNS_CLIENT_ID}"
    )
    assert values["extraVolumeMounts"][0]["mountPath"] == "/etc/kubernetes"

    config = _one("external-dns-azure-config.yaml", "Secret", "external-dns-azure")
    azure_json = config["stringData"]["azure.json"]
    assert '"useWorkloadIdentityExtension": true' in azure_json
    assert "aadClientSecret" not in azure_json
    assert "useManagedIdentityExtension" not in azure_json


def test_cluster_issuer_uses_azure_dns_with_the_cert_manager_identity() -> None:
    issuer = _one("cluster-issuer.yaml", "ClusterIssuer")
    solver = issuer["spec"]["acme"]["solvers"][0]["dns01"]["azureDNS"]
    assert solver["managedIdentity"] == {"clientID": "${RUDDER_CERT_MANAGER_CLIENT_ID}"}
    assert solver["hostedZoneName"] == "${RUDDER_AZURE_DNS_ZONE}"
    assert solver["environment"] == "AzurePublicCloud"
    assert "clientSecretSecretRef" not in solver

    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    assert 'podLabels."azure\\\\.workload\\\\.identity/use"=true' in bootstrap


def test_secret_store_uses_key_vault_with_workload_identity() -> None:
    store = _one("secret-store.yaml", "SecretStore", "rudder-azure-key-vault")
    provider = store["spec"]["provider"]["azurekv"]
    assert provider["authType"] == "WorkloadIdentity"
    assert provider["serviceAccountRef"] == {"name": "rudder-secret-sync"}
    assert provider["vaultUrl"] == "https://${RUDDER_AZURE_KEY_VAULT}.vault.azure.net"

    external = _one("secret-store.yaml", "ExternalSecret", "rudder-control-plane-runtime")
    assert external["spec"]["secretStoreRef"]["name"] == "rudder-azure-key-vault"
    assert external["spec"]["target"]["name"] == "rudder-control-plane-runtime"


def test_default_storage_class_is_managed_csi() -> None:
    storage_class = _one("storageclass.yaml", "StorageClass", "managed-csi")
    assert storage_class["provisioner"] == "disk.csi.azure.com"
    assert (
        storage_class["metadata"]["annotations"]["storageclass.kubernetes.io/is-default-class"]
        == "true"
    )
    assert storage_class["reclaimPolicy"] == "Delete"
    assert storage_class["volumeBindingMode"] == "WaitForFirstConsumer"


def test_every_overlay_placeholder_is_exported_by_the_bootstrap() -> None:
    """envsubst leaves an unexported ${VAR} empty, which would apply broken objects."""

    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    exported = set()
    for line in bootstrap.splitlines():
        if line.startswith("export "):
            exported.update(line.split()[1:])
    placeholders = set()
    for path in OVERLAYS.glob("*.yaml"):
        placeholders.update(re.findall(r"\$\{([A-Z0-9_]+)\}", path.read_text(encoding="utf-8")))
    portable = REPOSITORY_ROOT / "infra/kubernetes/platform"
    for name in (
        "control-plane-database.yaml",
        "control-plane-migration.yaml",
        "control-plane-ingress.yaml",
    ):
        placeholders.update(
            re.findall(r"\$\{([A-Z0-9_]+)\}", (portable / name).read_text(encoding="utf-8"))
        )
    assert placeholders - exported == set()


def test_bootstrap_applies_the_overlays_and_the_buildkit_component() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    for name in (
        "control-plane-serviceaccount.yaml",
        "control-plane.yaml",
        "backup-identity-broker.yaml",
        "external-dns-values.yaml",
        "external-dns-azure-config.yaml",
        "cluster-issuer.yaml",
        "secret-store.yaml",
        "storageclass.yaml",
    ):
        assert f'"$overlay_dir/{name}"' in bootstrap, name
    for name in (
        "namespace",
        "rbac",
        "control-plane-database",
        "control-plane-migration",
        "control-plane-ingress",
    ):
        assert f'"$platform_dir/{name}.yaml"' in bootstrap, name
    # The GKE overlays must never be applied to AKS.
    for name in (
        "control-plane.yaml",
        "backup-identity-broker.yaml",
        "external-secrets.yaml",
        "cluster-issuer.yaml",
    ):
        assert f'"$platform_dir/{name}"' not in bootstrap, name

    order = [
        bootstrap.index("helm upgrade --install cert-manager"),
        bootstrap.index('"$buildkit_dir/namespace.yaml"'),
        bootstrap.index('"$buildkit_dir/certificates.yaml"'),
        bootstrap.index("envsubst '${RUDDER_BUILDKIT_POOL}' < \"$buildkit_dir/buildkitd.yaml\""),
        bootstrap.index('"$buildkit_dir/service.yaml"'),
        bootstrap.index('"$buildkit_dir/networkpolicy.yaml"'),
        bootstrap.index('"$overlay_dir/control-plane.yaml"'),
    ]
    assert order == sorted(order)
    assert ': "${RUDDER_BUILDKIT_POOL:=workloads}"' in bootstrap
    # The migration Job runs as rudder-control-plane, so its ServiceAccount
    # exists first; the API Deployment comes only after the migration.
    assert (
        bootstrap.index('"$overlay_dir/control-plane-serviceaccount.yaml"')
        < bootstrap.index('"$platform_dir/control-plane-migration.yaml"')
        < bootstrap.index('"$overlay_dir/control-plane.yaml"')
    )

"""AKS settings rules, and the Azure overlays' env names against the code."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from rudder_cp.config import Settings
from rudder_cp.runtime.providers import validate_target_settings
from rudder_cp.runtime.providers.aks import AksProvider

REPO_ROOT = Path(__file__).resolve().parents[2]
AZURE_OVERLAYS = REPO_ROOT / "infra" / "azure" / "kubernetes"

VALID: dict[str, Any] = {
    "runtime": "kubernetes",
    "kubernetes_target": "aks",
    "base_domain": "rudder.example.com",
    "kubernetes_public_domain": "rudder.example.com",
    "kubernetes_certificate_issuer": "rudder-acme",
    "registry": "rudderexample.azurecr.io/rudder",
    "kubernetes_workload_pool": "workloads",
    "buildkit_addr": "tcp://buildkitd.rudder-build.svc.cluster.local:1234",
    "buildkit_tls_ca_file": "/etc/rudder/buildkit-tls/ca.crt",
    "buildkit_tls_cert_file": "/etc/rudder/buildkit-tls/tls.crt",
    "buildkit_tls_key_file": "/etc/rudder/buildkit-tls/tls.key",
    "buildkit_tls_server_name": "buildkitd.rudder-build.svc.cluster.local",
}
BACKUP: dict[str, Any] = {
    "kubernetes_backup_azure_storage_account": "rudderbackups",
    "kubernetes_backup_azure_container": "backups",
    "kubernetes_backup_azure_client_id": "00000000-0000-0000-0000-0000000000b1",
    "kubernetes_backup_azure_identity_ready": True,
    "kubernetes_backup_identity_broker_url": "http://rudder-backup-identity-broker.rudder-system",
}


def _settings(**overrides: Any) -> Settings:
    values = {**VALID, **overrides}
    return Settings(_env_file=None, secret_keys="", **values)  # type: ignore[call-arg]


def _message(**overrides: Any) -> str:
    with pytest.raises(ValidationError) as excinfo:
        _settings(**overrides)
    errors = excinfo.value.errors()
    assert len(errors) == 1
    return str(errors[0]["ctx"]["error"])


def test_a_complete_aks_configuration_constructs() -> None:
    settings = _settings()
    assert settings.kubernetes_target == "aks"
    assert settings.is_public_deployment is True
    assert "RUDDER_KUBERNETES_TARGET=aks" in settings.public_deployment_reasons
    assert settings.kubernetes_backup_configured is False


def test_the_platform_pool_is_also_accepted() -> None:
    assert _settings(kubernetes_workload_pool="platform").kubernetes_workload_pool == "platform"


def test_a_complete_backup_configuration_constructs() -> None:
    settings = _settings(**BACKUP)
    assert settings.kubernetes_azure_backup_ready is True
    assert settings.kubernetes_backup_configured is True


def test_backup_inputs_without_the_ready_flag_are_allowed_but_inactive() -> None:
    # The AKS overlay always sets the account, container and client ID and
    # flips the flag only after a paid session proves backups.
    settings = _settings(**{**BACKUP, "kubernetes_backup_azure_identity_ready": False})
    assert settings.kubernetes_azure_backup_ready is False
    assert settings.kubernetes_backup_configured is False


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"runtime": "docker"}, "RUDDER_KUBERNETES_TARGET=aks requires RUDDER_RUNTIME=kubernetes."),
        (
            {"kubernetes_workload_pool": "system"},
            "RUDDER_KUBERNETES_TARGET=aks requires "
            "RUDDER_KUBERNETES_WORKLOAD_POOL=platform or workloads.",
        ),
        (
            {"kubernetes_public_domain": "", "base_domain": "rudder.example.com"},
            "RUDDER_KUBERNETES_TARGET=aks requires a non-localhost "
            "RUDDER_KUBERNETES_PUBLIC_DOMAIN.",
        ),
        (
            {"kubernetes_public_domain": "apps.localhost", "base_domain": "apps.localhost"},
            "RUDDER_KUBERNETES_TARGET=aks requires a non-localhost "
            "RUDDER_KUBERNETES_PUBLIC_DOMAIN.",
        ),
        (
            {"base_domain": "other.example.com"},
            "RUDDER_KUBERNETES_TARGET=aks requires RUDDER_BASE_DOMAIN to match "
            "RUDDER_KUBERNETES_PUBLIC_DOMAIN.",
        ),
        (
            {"kubernetes_certificate_issuer": ""},
            "RUDDER_KUBERNETES_TARGET=aks requires RUDDER_KUBERNETES_CERTIFICATE_ISSUER.",
        ),
        (
            {"registry": "localhost:5000"},
            "RUDDER_KUBERNETES_TARGET=aks requires an Azure Container Registry hostname, "
            "not a local registry.",
        ),
        (
            {"kubernetes_backup_s3_access_key": "static"},
            "RUDDER_KUBERNETES_TARGET=aks forbids static S3 backup credentials. "
            "Use the Azure Blob Workload ID backup integration instead.",
        ),
        (
            {"buildkit_addr": "tcp://registry:1234"},
            "RUDDER_KUBERNETES_TARGET=aks requires RUDDER_BUILDKIT_ADDR to name the "
            "in-cluster BuildKit service, not the local Compose builder.",
        ),
        (
            {"buildkit_tls_key_file": ""},
            "RUDDER_KUBERNETES_TARGET=aks requires BuildKit mTLS: set "
            "RUDDER_BUILDKIT_TLS_CA_FILE, RUDDER_BUILDKIT_TLS_CERT_FILE and "
            "RUDDER_BUILDKIT_TLS_KEY_FILE.",
        ),
    ],
)
def test_shared_managed_rules(overrides: dict[str, Any], message: str) -> None:
    assert _message(**overrides) == message


ACR_MESSAGE = (
    "RUDDER_KUBERNETES_TARGET=aks requires RUDDER_REGISTRY to be an Azure "
    "Container Registry repository such as <name>.azurecr.io/rudder."
)


@pytest.mark.parametrize(
    "registry",
    [
        "rudderexample.azurecr.io",  # no repository path
        "RudderExample.azurecr.io/rudder",  # login servers are lower case
        "abcd.azurecr.io/rudder",  # registry names have at least 5 characters
        "asia-south1-docker.pkg.dev/project/rudder",
        "123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder",
        "rudderexample.azurecr.io.attacker.example/rudder",
        "registry.example.com/rudder",
    ],
)
def test_registry_must_be_an_acr_repository(registry: str) -> None:
    assert _message(registry=registry) == ACR_MESSAGE


@pytest.mark.parametrize(
    ("field", "value", "fragment"),
    [
        ("kubernetes_backup_azure_storage_account", "Rudder-Backups", "storage account name"),
        ("kubernetes_backup_azure_storage_account", "ab", "storage account name"),
        ("kubernetes_backup_azure_container", "Backups", "Blob container name"),
        ("kubernetes_backup_azure_container", "a--b", "Blob container name"),
        ("kubernetes_backup_azure_container", "-backups", "Blob container name"),
        ("kubernetes_backup_azure_client_id", "backup-identity", "client ID (a GUID)"),
    ],
)
def test_backup_names_must_be_valid_azure_names(field: str, value: str, fragment: str) -> None:
    assert fragment in _message(**{**BACKUP, field: value})


@pytest.mark.parametrize(
    "missing",
    [
        "kubernetes_backup_azure_storage_account",
        "kubernetes_backup_azure_container",
        "kubernetes_backup_azure_client_id",
    ],
)
def test_the_ready_flag_needs_account_container_and_client_id(missing: str) -> None:
    assert _message(**{**BACKUP, missing: ""}) == (
        "AKS Azure Blob backups require RUDDER_KUBERNETES_BACKUP_AZURE_STORAGE_ACCOUNT, "
        "RUDDER_KUBERNETES_BACKUP_AZURE_CONTAINER and "
        "RUDDER_KUBERNETES_BACKUP_AZURE_CLIENT_ID before the identity-ready flag "
        "can be enabled."
    )


def test_the_ready_flag_needs_the_broker() -> None:
    assert _message(**{**BACKUP, "kubernetes_backup_identity_broker_url": ""}) == (
        "AKS Azure Blob backups require RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL "
        "before the identity-ready flag can be enabled."
    )


def test_gcs_and_aws_settings_stay_foreign_on_aks() -> None:
    with pytest.raises(ValidationError, match="require RUDDER_KUBERNETES_TARGET=gke"):
        _settings(kubernetes_backup_gcs_bucket="rudder-backups")
    with pytest.raises(ValidationError, match="require RUDDER_KUBERNETES_TARGET=eks"):
        _settings(aws_region="ap-south-1")


def test_validation_is_reached_through_the_target_dispatch() -> None:
    validate_target_settings(Settings.model_construct(**VALID))
    with pytest.raises(ValueError, match="requires RUDDER_RUNTIME=kubernetes"):
        validate_target_settings(Settings.model_construct(kubernetes_target="aks"))


def test_no_aks_message_claims_the_target_is_unavailable() -> None:
    assert type(AksProvider(_settings())).__name__ == "AksProvider"
    source = (
        Path(__file__).resolve().parents[1] / "rudder_cp/runtime/providers/aks.py"
    ).read_text()
    assert "not available in this build" not in source


# ---- the Azure overlays name only variables the code reads -----------------


def _overlay_env_names() -> dict[str, set[str]]:
    """RUDDER_* names set by ``env:`` entries, by container image command."""

    names: dict[str, set[str]] = {"control-plane": set(), "broker": set()}
    for path in sorted(AZURE_OVERLAYS.glob("*.yaml")):
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not isinstance(document, dict) or document.get("kind") != "Deployment":
                continue
            pod = document["spec"]["template"]["spec"]
            for container in pod["containers"]:
                args = " ".join(container.get("args", []))
                role = "broker" if "rudder_cp.backup_broker" in args else "control-plane"
                for entry in container.get("env", []):
                    if entry["name"].startswith("RUDDER_"):
                        names[role].add(entry["name"])
    return names


def _broker_variables() -> set[str]:
    """Every os.environ name the broker path reads, found in the source."""

    names: set[str] = set()
    root = Path(__file__).resolve().parents[1] / "rudder_cp"
    for relative in ("backup_broker.py", "runtime/providers/aks.py"):
        tree = ast.parse((root / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.startswith("RUDDER_") and node.value.isupper():
                    names.add(node.value)
    return names


def test_overlays_exist_and_set_the_expected_variables() -> None:
    names = _overlay_env_names()
    assert {
        "RUDDER_KUBERNETES_TARGET",
        "RUDDER_KUBERNETES_BACKUP_AZURE_STORAGE_ACCOUNT",
        "RUDDER_KUBERNETES_BACKUP_AZURE_CONTAINER",
        "RUDDER_KUBERNETES_BACKUP_AZURE_CLIENT_ID",
        "RUDDER_KUBERNETES_BACKUP_AZURE_IDENTITY_READY",
        "RUDDER_BUILDKIT_ADDR",
        "RUDDER_BUILDKIT_TLS_CA_FILE",
        "RUDDER_BUILDKIT_TLS_CERT_FILE",
        "RUDDER_BUILDKIT_TLS_KEY_FILE",
        "RUDDER_BUILDKIT_TLS_SERVER_NAME",
    } <= names["control-plane"]
    assert names["broker"] == {
        "RUDDER_KUBERNETES_TARGET",
        "RUDDER_AZURE_SUBSCRIPTION_ID",
        "RUDDER_AZURE_RESOURCE_GROUP",
        "RUDDER_AZURE_BACKUP_IDENTITY_NAME",
        "RUDDER_AZURE_AKS_OIDC_ISSUER_URL",
    }


def test_every_control_plane_overlay_variable_is_a_settings_field() -> None:
    fields = {f"RUDDER_{name.upper()}" for name in Settings.model_fields}
    unknown = _overlay_env_names()["control-plane"] - fields
    assert unknown == set(), f"not a Settings field: {sorted(unknown)}"


def test_every_broker_overlay_variable_is_read_by_the_broker() -> None:
    unknown = _overlay_env_names()["broker"] - _broker_variables()
    assert unknown == set(), f"not read by the broker: {sorted(unknown)}"

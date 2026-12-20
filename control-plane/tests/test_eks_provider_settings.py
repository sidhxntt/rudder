"""EKS settings rules, and the contract with the AWS platform overlays."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from rudder_cp.config import Settings
from rudder_cp.runtime.providers import validate_target_settings
from rudder_cp.runtime.providers.eks import (
    BROKER_ENVIRONMENT,
    EksBackupIdentityBroker,
    broker_from_environment,
)
from rudder_cp.security import UnsafeDefaultSecrets, verify_deployment_secrets

REPO = Path(__file__).resolve().parents[2]
OVERLAYS = REPO / "infra" / "aws" / "kubernetes"
REGISTRY = "123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder"


def _values(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "runtime": "kubernetes",
        "kubernetes_target": "eks",
        "base_domain": "rudder.example.com",
        "kubernetes_public_domain": "rudder.example.com",
        "kubernetes_certificate_issuer": "rudder-acme",
        "registry": REGISTRY,
        "kubernetes_workload_pool": "workloads",
        "aws_region": "ap-south-1",
        "buildkit_addr": "tcp://buildkitd.rudder-build.svc.cluster.local:1234",
        "buildkit_tls_ca_file": "/var/run/rudder/buildkit-tls/ca.crt",
        "buildkit_tls_cert_file": "/var/run/rudder/buildkit-tls/tls.crt",
        "buildkit_tls_key_file": "/var/run/rudder/buildkit-tls/tls.key",
    }
    values.update(overrides)
    return values


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, secret_keys="", **_values(**overrides))  # type: ignore[call-arg]


def test_a_complete_eks_configuration_constructs() -> None:
    settings = _settings()

    assert settings.kubernetes_target == "eks"
    assert settings.is_public_deployment is True
    assert "RUDDER_KUBERNETES_TARGET=eks" in settings.public_deployment_reasons
    assert settings.kubernetes_backup_configured is False
    validate_target_settings(settings)


def test_both_node_groups_are_accepted() -> None:
    assert _settings(kubernetes_workload_pool="platform").kubernetes_workload_pool == "platform"
    assert _settings(kubernetes_workload_pool="workloads").kubernetes_workload_pool == "workloads"


def test_a_complete_backup_configuration_constructs() -> None:
    settings = _settings(
        kubernetes_backup_aws_s3_bucket="rudder-eks-backups-123456789012",
        kubernetes_backup_aws_identity_ready=True,
        kubernetes_backup_identity_broker_url=(
            "http://rudder-backup-identity-broker.rudder-system.svc.cluster.local"
        ),
    )
    assert settings.kubernetes_aws_backup_ready is True
    assert settings.kubernetes_backup_configured is True


def test_a_bucket_alone_is_allowed_but_not_ready() -> None:
    settings = _settings(kubernetes_backup_aws_s3_bucket="rudder-backups")
    assert settings.kubernetes_aws_backup_ready is False
    assert settings.kubernetes_backup_configured is False


def test_unsafe_default_secrets_refuse_an_eks_start() -> None:
    settings = Settings.model_construct(**_values())
    with pytest.raises(UnsafeDefaultSecrets, match="RUDDER_KUBERNETES_TARGET=eks"):
        verify_deployment_secrets(settings)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"runtime": "docker"}, "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_RUNTIME=kubernetes."),
        (
            {"kubernetes_workload_pool": "system"},
            "RUDDER_KUBERNETES_TARGET=eks requires "
            "RUDDER_KUBERNETES_WORKLOAD_POOL=platform or workloads.",
        ),
        (
            {"kubernetes_public_domain": "apps.localhost", "base_domain": "apps.localhost"},
            "RUDDER_KUBERNETES_TARGET=eks requires a non-localhost "
            "RUDDER_KUBERNETES_PUBLIC_DOMAIN.",
        ),
        (
            {"base_domain": "other.example.com"},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_BASE_DOMAIN to match "
            "RUDDER_KUBERNETES_PUBLIC_DOMAIN.",
        ),
        (
            {"kubernetes_certificate_issuer": ""},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_KUBERNETES_CERTIFICATE_ISSUER.",
        ),
        (
            {"registry": "localhost:5000"},
            "RUDDER_KUBERNETES_TARGET=eks requires an ECR registry hostname, not a local registry.",
        ),
        (
            {
                "kubernetes_backup_s3_endpoint": "https://s3.example.com",
                "kubernetes_backup_s3_bucket": "b",
                "kubernetes_backup_s3_access_key": "static-access",  # gitleaks:allow
                "kubernetes_backup_s3_secret_key": "static-secret",  # gitleaks:allow
            },
            "RUDDER_KUBERNETES_TARGET=eks forbids static S3 backup credentials. "
            "Use the S3 Pod Identity backup integration instead.",
        ),
        (
            {"buildkit_addr": "tcp://registry:1234"},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_BUILDKIT_ADDR to name the "
            "in-cluster BuildKit service, not the local Compose builder.",
        ),
        (
            {"buildkit_tls_key_file": ""},
            "RUDDER_KUBERNETES_TARGET=eks requires BuildKit mTLS: set "
            "RUDDER_BUILDKIT_TLS_CA_FILE, RUDDER_BUILDKIT_TLS_CERT_FILE and "
            "RUDDER_BUILDKIT_TLS_KEY_FILE.",
        ),
        ({"aws_region": ""}, "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_AWS_REGION."),
        ({"aws_region": "mumbai"}, "RUDDER_AWS_REGION=mumbai is not an AWS region name."),
        (
            {"registry": "registry.example.com/rudder"},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_REGISTRY to be an ECR repository "
            "prefix in RUDDER_AWS_REGION, such as "
            "123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder.",
        ),
        (
            {"registry": "123456789012.dkr.ecr.us-east-1.amazonaws.com/rudder"},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_REGISTRY to be an ECR repository "
            "prefix in RUDDER_AWS_REGION",
        ),
        (
            {"registry": "123456789012.dkr.ecr.ap-south-1.amazonaws.com"},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_REGISTRY to be an ECR repository "
            "prefix in RUDDER_AWS_REGION",
        ),
        (
            {"registry": "asia-south1-docker.pkg.dev/project/rudder"},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_REGISTRY to be an ECR repository",
        ),
        (
            {"registry": "rudderacr.azurecr.io/rudder"},
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_REGISTRY to be an ECR repository",
        ),
        (
            {"kubernetes_backup_aws_s3_bucket": "Not_A_Bucket"},
            "RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET is not a valid S3 bucket name.",
        ),
        (
            {
                "kubernetes_backup_aws_identity_ready": True,
                "kubernetes_backup_identity_broker_url": "http://broker",
            },
            "EKS S3 backups require RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET before the "
            "identity-ready flag can be enabled.",
        ),
        (
            {
                "kubernetes_backup_aws_s3_bucket": "rudder-backups",
                "kubernetes_backup_aws_identity_ready": True,
            },
            "EKS S3 backups require RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL "
            "before the identity-ready flag can be enabled.",
        ),
    ],
)
def test_each_eks_rule_rejects_with_one_clear_message(
    overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=re.escape(message)):
        _settings(**overrides)


@pytest.mark.parametrize(
    "field",
    [
        {"kubernetes_backup_gcs_bucket": "rudder-backups"},
        {"kubernetes_backup_azure_storage_account": "rudderbackups"},
    ],
)
def test_other_clouds_backup_fields_are_rejected_on_eks(field: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="require RUDDER_KUBERNETES_TARGET="):
        _settings(**field)


# ------------------------------------------- the AWS platform overlays


def _deployment_env(name: str) -> list[dict[str, Any]]:
    for path in sorted(OVERLAYS.glob("*.yaml")):
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if (
                isinstance(document, dict)
                and document.get("kind") == "Deployment"
                and document["metadata"]["name"] == name
            ):
                (container,) = document["spec"]["template"]["spec"]["containers"]
                return list(container.get("env", []))
    raise AssertionError(f"no Deployment {name} in {OVERLAYS}")


def _rudder_env_names_in_overlays() -> dict[str, set[str]]:
    """Every RUDDER_* container env name, per Deployment, across all overlays."""

    names: dict[str, set[str]] = {}
    for path in sorted(OVERLAYS.glob("*.yaml")):
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not isinstance(document, dict) or document.get("kind") != "Deployment":
                continue
            deployment = document["metadata"]["name"]
            for container in document["spec"]["template"]["spec"]["containers"]:
                for entry in container.get("env", []):
                    if entry["name"].startswith("RUDDER_"):
                        names.setdefault(deployment, set()).add(entry["name"])
    return names


def test_every_rudder_env_name_in_the_aws_overlays_is_real() -> None:
    names = _rudder_env_names_in_overlays()
    assert set(names) == {"rudder-control-plane", "rudder-backup-identity-broker"}

    fields = set(Settings.model_fields)
    unknown = sorted(
        name
        for name in names["rudder-control-plane"]
        if name.removeprefix("RUDDER_").lower() not in fields
    )
    assert unknown == [], f"not Settings fields: {unknown}"
    assert names["rudder-backup-identity-broker"] == set(BROKER_ENVIRONMENT)


def test_the_control_plane_overlay_sets_every_eks_input() -> None:
    names = _rudder_env_names_in_overlays()["rudder-control-plane"]
    assert {
        "RUDDER_RUNTIME",
        "RUDDER_KUBERNETES_TARGET",
        "RUDDER_KUBERNETES_WORKLOAD_POOL",
        "RUDDER_AWS_REGION",
        "RUDDER_REGISTRY",
        "RUDDER_KUBERNETES_CERTIFICATE_ISSUER",
        "RUDDER_KUBERNETES_PUBLIC_DOMAIN",
        "RUDDER_BASE_DOMAIN",
        "RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL",
        "RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET",
        "RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY",
        "RUDDER_BUILDKIT_ADDR",
        "RUDDER_BUILDKIT_TLS_CA_FILE",
        "RUDDER_BUILDKIT_TLS_CERT_FILE",
        "RUDDER_BUILDKIT_TLS_KEY_FILE",
        "RUDDER_BUILDKIT_TLS_SERVER_NAME",
    } <= names


# Plausible values for the overlay's envsubst placeholders.
_PLACEHOLDERS = {
    "RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR": "10.0.32.0/20",
    "RUDDER_KUBERNETES_PUBLIC_DOMAIN": "rudder.example.com",
    "RUDDER_KUBERNETES_CERTIFICATE_ISSUER": "rudder-acme",
    "RUDDER_AWS_REGION": "ap-south-1",
    "RUDDER_REGISTRY": REGISTRY,
    "RUDDER_BACKUP_BUCKET": "rudder-eks-backups-123456789012",
    "RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY": "true",
    "RUDDER_EKS_CLUSTER": "rudder-eks",
    "RUDDER_BACKUP_ROLE_ARN": "arn:aws:iam::123456789012:role/rudder-eks-backup",
}


def _expand(value: str) -> str:
    return re.sub(r"\$\{(\w+)\}", lambda match: _PLACEHOLDERS[match.group(1)], value)


def test_the_control_plane_overlay_environment_validates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for entry in _deployment_env("rudder-control-plane"):
        if "value" in entry:
            monkeypatch.setenv(entry["name"], _expand(str(entry["value"])))

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.kubernetes_target == "eks"
    assert settings.kubernetes_aws_backup_ready is True
    assert settings.buildkit_tls_configured is True


def test_the_broker_overlay_environment_builds_the_eks_broker() -> None:
    environ = {
        entry["name"]: _expand(str(entry["value"]))
        for entry in _deployment_env("rudder-backup-identity-broker")
    }
    assert environ["RUDDER_KUBERNETES_TARGET"] == "eks"

    broker = broker_from_environment(environ)

    assert isinstance(broker, EksBackupIdentityBroker)
    assert (broker.region, broker.cluster_name, broker.backup_role_arn) == (
        "ap-south-1",
        "rudder-eks",
        "arn:aws:iam::123456789012:role/rudder-eks-backup",
    )

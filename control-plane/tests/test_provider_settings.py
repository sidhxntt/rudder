"""Target-wide settings rules: public targets, foreign fields, fail-closed stubs."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from rudder_cp.backup_broker import create_backup_identity_broker_app
from rudder_cp.config import MANAGED_KUBERNETES_TARGETS, Settings
from rudder_cp.runtime import targets
from rudder_cp.runtime.providers import broker_for_target, validate_target_settings
from rudder_cp.runtime.providers.aks import AksProvider
from rudder_cp.runtime.providers.base import validate_buildkit_mtls, validate_managed_cluster
from rudder_cp.runtime.providers.eks import EksProvider
from rudder_cp.security import UnsafeDefaultSecrets, verify_deployment_secrets


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, secret_keys="", **values)  # type: ignore[call-arg]


def _managed(target: str, **overrides: Any) -> Settings:
    """A managed-target settings object that skips validation."""
    values: dict[str, Any] = {
        "runtime": "kubernetes",
        "kubernetes_target": target,
        "base_domain": "rudder.example.com",
        "kubernetes_public_domain": "rudder.example.com",
        "kubernetes_certificate_issuer": "rudder-acme",
        "registry": "registry.example.com/rudder",
        "kubernetes_workload_pool": "workloads",
    }
    values.update(overrides)
    return Settings.model_construct(**values)


def test_managed_targets_are_exactly_the_cloud_targets() -> None:
    assert MANAGED_KUBERNETES_TARGETS == {"gke", "eks", "aks"}


@pytest.mark.parametrize("target", ["gke", "eks", "aks"])
def test_every_managed_target_is_a_public_deployment(target: str) -> None:
    settings = Settings.model_construct(kubernetes_target=target)

    assert settings.is_public_deployment is True
    assert f"RUDDER_KUBERNETES_TARGET={target}" in settings.public_deployment_reasons


def test_gke_public_reason_is_unchanged() -> None:
    settings = Settings.model_construct(kubernetes_target="gke")
    assert settings.public_deployment_reasons == ["RUDDER_KUBERNETES_TARGET=gke"]


def test_kind_stays_local() -> None:
    settings = Settings.model_construct(kubernetes_target="kind")
    assert settings.is_public_deployment is False
    assert settings.public_deployment_reasons == []


@pytest.mark.parametrize("target", ["eks", "aks"])
def test_unsafe_default_secrets_refuse_an_eks_or_aks_start(target: str) -> None:
    settings = Settings.model_construct(kubernetes_target=target)
    assert settings.unsafe_default_secrets  # the shipped placeholders

    with pytest.raises(UnsafeDefaultSecrets, match=f"RUDDER_KUBERNETES_TARGET={target}"):
        verify_deployment_secrets(settings)


@pytest.mark.parametrize("target", ["eks", "aks"])
def test_eks_and_aks_fail_closed_in_this_build(target: str) -> None:
    with pytest.raises(
        ValidationError,
        match=f"RUDDER_KUBERNETES_TARGET={target} is not available in this build yet",
    ):
        _settings(kubernetes_target=target)


@pytest.mark.parametrize("target", ["eks", "aks"])
def test_even_a_complete_eks_or_aks_configuration_fails_closed(target: str) -> None:
    with pytest.raises(ValidationError, match="is not available in this build yet"):
        _settings(
            runtime="kubernetes",
            kubernetes_target=target,
            base_domain="rudder.example.com",
            kubernetes_public_domain="rudder.example.com",
            kubernetes_certificate_issuer="rudder-acme",
            registry="registry.example.com/rudder",
            kubernetes_workload_pool="workloads",
            buildkit_addr="tcp://buildkitd.rudder-build.svc.cluster.local:1234",
            buildkit_tls_ca_file="/tls/ca.crt",
            buildkit_tls_cert_file="/tls/tls.crt",
            buildkit_tls_key_file="/tls/tls.key",
        )


_GCS_FIELDS: list[dict[str, Any]] = [
    {"kubernetes_backup_gcs_bucket": "rudder-backups"},
    {"kubernetes_backup_gcp_service_account": "backup@example.iam.gserviceaccount.com"},
    {"kubernetes_backup_gcs_identity_ready": True},
]
_AWS_FIELDS: list[dict[str, Any]] = [
    {"aws_region": "ap-south-1"},
    {"kubernetes_backup_aws_s3_bucket": "rudder-backups"},
    {"kubernetes_backup_aws_identity_ready": True},
]
_AZURE_FIELDS: list[dict[str, Any]] = [
    {"kubernetes_backup_azure_storage_account": "rudderbackups"},
    {"kubernetes_backup_azure_container": "backups"},
    {"kubernetes_backup_azure_client_id": "00000000-0000-0000-0000-000000000001"},
    {"kubernetes_backup_azure_identity_ready": True},
]


@pytest.mark.parametrize("target", ["kind", "eks", "aks"])
@pytest.mark.parametrize("field", _GCS_FIELDS)
def test_gcs_fields_are_rejected_off_gke(target: str, field: dict[str, Any]) -> None:
    with pytest.raises(
        ValidationError,
        match=r"Native GCS Workload Identity backups require RUDDER_KUBERNETES_TARGET=gke\.",
    ):
        _settings(kubernetes_target=target, **field)


@pytest.mark.parametrize("target", ["kind", "gke", "aks"])
@pytest.mark.parametrize("field", _AWS_FIELDS)
def test_aws_fields_are_rejected_off_eks(target: str, field: dict[str, Any]) -> None:
    with pytest.raises(
        ValidationError, match=r"AWS settings require RUDDER_KUBERNETES_TARGET=eks\."
    ):
        _settings(kubernetes_target=target, **field)


@pytest.mark.parametrize("target", ["kind", "gke", "eks"])
@pytest.mark.parametrize("field", _AZURE_FIELDS)
def test_azure_fields_are_rejected_off_aks(target: str, field: dict[str, Any]) -> None:
    with pytest.raises(
        ValidationError, match=r"Azure settings require RUDDER_KUBERNETES_TARGET=aks\."
    ):
        _settings(kubernetes_target=target, **field)


def test_the_broker_url_is_rejected_only_on_kind() -> None:
    with pytest.raises(
        ValidationError,
        match=r"Native GCS Workload Identity backups require RUDDER_KUBERNETES_TARGET=gke\.",
    ):
        _settings(kubernetes_backup_identity_broker_url="http://broker.rudder-system")

    # On EKS and AKS the broker URL is shared; the stub is what refuses.
    for target in ("eks", "aks"):
        with pytest.raises(ValidationError, match="is not available in this build yet"):
            _settings(
                kubernetes_target=target,
                kubernetes_backup_identity_broker_url="http://broker.rudder-system",
            )


def test_aws_and_azure_backup_readiness_need_every_input() -> None:
    aws = Settings.model_construct(
        kubernetes_target="eks",
        kubernetes_backup_aws_s3_bucket="rudder-backups",
        kubernetes_backup_aws_identity_ready=True,
        kubernetes_backup_identity_broker_url="http://broker",
    )
    assert aws.kubernetes_aws_backup_ready is True
    assert aws.kubernetes_backup_configured is True
    assert (
        Settings.model_construct(
            kubernetes_target="eks",
            kubernetes_backup_aws_s3_bucket="rudder-backups",
            kubernetes_backup_identity_broker_url="http://broker",
        ).kubernetes_aws_backup_ready
        is False
    )

    azure = Settings.model_construct(
        kubernetes_target="aks",
        kubernetes_backup_azure_storage_account="rudderbackups",
        kubernetes_backup_azure_container="backups",
        kubernetes_backup_azure_client_id="client",
        kubernetes_backup_azure_identity_ready=True,
        kubernetes_backup_identity_broker_url="http://broker",
    )
    assert azure.kubernetes_azure_backup_ready is True
    assert azure.kubernetes_backup_configured is True
    assert (
        Settings.model_construct(
            kubernetes_target="aks",
            kubernetes_backup_azure_storage_account="rudderbackups",
            kubernetes_backup_azure_container="backups",
            kubernetes_backup_azure_identity_ready=True,
            kubernetes_backup_identity_broker_url="http://broker",
        ).kubernetes_azure_backup_ready
        is False
    )


def test_new_settings_default_to_off() -> None:
    settings = _settings()

    assert settings.buildkit_tls_configured is False
    assert (
        settings.buildkit_tls_ca_file,
        settings.buildkit_tls_cert_file,
        settings.buildkit_tls_key_file,
        settings.buildkit_tls_server_name,
        settings.aws_region,
        settings.kubernetes_backup_aws_s3_bucket,
        settings.kubernetes_backup_azure_storage_account,
        settings.kubernetes_backup_azure_container,
        settings.kubernetes_backup_azure_client_id,
    ) == ("",) * 9
    assert settings.kubernetes_backup_aws_identity_ready is False
    assert settings.kubernetes_backup_azure_identity_ready is False


def test_buildkit_mtls_needs_all_three_files() -> None:
    assert (
        _settings(buildkit_tls_ca_file="ca", buildkit_tls_cert_file="crt").buildkit_tls_configured
        is False
    )
    assert (
        _settings(
            buildkit_tls_ca_file="ca", buildkit_tls_cert_file="crt", buildkit_tls_key_file="key"
        ).buildkit_tls_configured
        is True
    )


# ------------------------------------------------- shared managed rules


def _shared(settings: Settings, target: str = "eks") -> None:
    validate_managed_cluster(
        settings,
        target,
        registry_description="an ECR registry hostname",
        identity_backup_description="the S3 Pod Identity backup integration",
    )


def test_shared_managed_rules_accept_a_valid_cluster() -> None:
    _shared(_managed("eks"))
    _shared(_managed("eks", kubernetes_workload_pool="platform"))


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
            {"kubernetes_public_domain": "apps.localhost"},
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
            {"registry": "kind-registry:5000"},
            "RUDDER_KUBERNETES_TARGET=eks requires an ECR registry hostname, "
            "not a local registry.",
        ),
        (
            {"kubernetes_backup_s3_access_key": "static"},
            "RUDDER_KUBERNETES_TARGET=eks forbids static S3 backup credentials. "
            "Use the S3 Pod Identity backup integration instead.",
        ),
    ],
)
def test_shared_managed_rules_reject_each_problem(
    overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError) as excinfo:
        _shared(_managed("eks", **overrides))
    assert str(excinfo.value) == message


def test_buildkit_mtls_rule() -> None:
    compose = _managed("aks", buildkit_addr="tcp://registry:1234")
    with pytest.raises(ValueError, match="not the local Compose builder"):
        validate_buildkit_mtls(compose, "aks")

    no_tls = _managed(
        "aks",
        buildkit_addr="tcp://buildkitd.rudder-build.svc.cluster.local:1234",
        buildkit_tls_ca_file="",
        buildkit_tls_cert_file="",
        buildkit_tls_key_file="",
    )
    with pytest.raises(ValueError, match="requires BuildKit mTLS"):
        validate_buildkit_mtls(no_tls, "aks")

    validate_buildkit_mtls(
        _managed(
            "aks",
            buildkit_addr="tcp://buildkitd.rudder-build.svc.cluster.local:1234",
            buildkit_tls_ca_file="ca",
            buildkit_tls_cert_file="crt",
            buildkit_tls_key_file="key",
        ),
        "aks",
    )


# ------------------------------------------------------------ the stubs


def test_stub_providers_carry_their_final_flags_and_refuse_work() -> None:
    for provider_type, name, display in (
        (EksProvider, "eks", "EKS"),
        (AksProvider, "aks", "AKS"),
    ):
        provider = targets.cloud_provider(Settings.model_construct(kubernetes_target=name))
        assert type(provider) is provider_type
        assert (provider.name, provider.display_name) == (name, display)
        assert provider.image_builder == "buildkit"
        assert provider.requires_immutable_digest is True
        assert provider.registry_insecure is False
        for method in (
            provider.workload_placement,
            provider.certificate_issuer,
            provider.backup_store,
            provider.accounting_node_hostname,
        ):
            with pytest.raises(NotImplementedError, match="not available in this build yet"):
                method()
        with pytest.raises(NotImplementedError):
            provider.validate_image_reference("x")


@pytest.mark.parametrize("target", ["eks", "aks"])
def test_stub_validation_and_broker_refuse(target: str) -> None:
    message = f"RUDDER_KUBERNETES_TARGET={target} is not available in this build yet."
    with pytest.raises(ValueError) as excinfo:
        validate_target_settings(Settings.model_construct(kubernetes_target=target))
    assert str(excinfo.value) == message

    with pytest.raises(ValueError) as excinfo:
        broker_for_target(
            target, project_id="p", backup_service_account="sa", iam_factory=object
        )
    assert str(excinfo.value) == message


@pytest.mark.parametrize("target", ["eks", "aks"])
def test_broker_app_fails_closed_for_an_unavailable_target(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUDDER_KUBERNETES_TARGET", target)
    app = create_backup_identity_broker_app(
        project_id="example",
        backup_service_account="backup@example.iam.gserviceaccount.com",
        iam_factory=lambda: pytest.fail("no GKE IAM client for EKS/AKS"),
    )

    with TestClient(app) as client:
        response = client.post(
            "/internal/backup-identities/cloudnativepg",
            json={"namespace": "rudder-shop-production", "service_account_name": "postgres"},
        )

    assert response.status_code == 503
    assert "not available in this build yet" in response.text

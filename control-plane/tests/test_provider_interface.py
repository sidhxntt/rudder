"""Conformance of the Kind and GKE providers to the ``CloudProvider`` interface."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime import targets
from rudder_cp.runtime.backup_identity import GkeBackupIdentityBroker, HttpBackupIdentityBroker
from rudder_cp.runtime.kubernetes import RuntimeSettings
from rudder_cp.runtime.providers import broker_for_target
from rudder_cp.runtime.providers.base import (
    BackupObjectStore,
    CloudProvider,
    EgressRule,
    RegistryCredentials,
    StaticS3Credentials,
    WorkloadPlacement,
)
from rudder_cp.runtime.providers.gke import GkeProvider, validate_gke_image
from rudder_cp.runtime.providers.kind import KindProvider
from rudder_cp.services import builder

GKE_IMAGE = "asia-south1-docker.pkg.dev/invytt-2483d/rudder/app@sha256:" + "c" * 64


def _kind(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "runtime": "kubernetes",
        "kubernetes_target": "kind",
        "kubernetes_kubeconfig": "/tmp/kind-kubeconfig",
        "secret_keys": "",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def _kind_with_minio() -> Settings:
    return _kind(
        kubernetes_backup_s3_endpoint="http://minio:9000",
        kubernetes_backup_s3_bucket="rudder-backups",
        kubernetes_backup_s3_access_key="rudder-local",
        kubernetes_backup_s3_secret_key="not-in-logs",
    )


def _gke(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "runtime": "kubernetes",
        "kubernetes_target": "gke",
        "base_domain": "rudder.invytt.com",
        "kubernetes_public_domain": "rudder.invytt.com",
        "kubernetes_certificate_issuer": "rudder-letsencrypt-prod",
        "registry": "asia-south1-docker.pkg.dev/invytt-2483d/rudder",
        "secret_keys": "",
        "gcp_project_id": "invytt-2483d",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def _gke_with_backups() -> Settings:
    return _gke(
        kubernetes_backup_gcs_bucket="rudder-backups",
        kubernetes_backup_gcp_service_account="rudder-backup@invytt-2483d.iam.gserviceaccount.com",
        kubernetes_backup_gcs_identity_ready=True,
        kubernetes_backup_identity_broker_url="http://rudder-backup-identity-broker.rudder-system",
    )


def test_cloud_provider_is_selected_by_target() -> None:
    assert type(targets.cloud_provider(_kind())) is KindProvider
    assert type(targets.cloud_provider(_gke())) is GkeProvider


def test_cloud_provider_refuses_an_unknown_target() -> None:
    with pytest.raises(ValueError, match="RUDDER_KUBERNETES_TARGET=mystery"):
        targets.cloud_provider(SimpleNamespace(kubernetes_target="mystery"))  # type: ignore[arg-type]


@pytest.mark.parametrize("settings", [_kind(), _kind_with_minio(), _gke(), _gke_with_backups()])
@pytest.mark.asyncio
async def test_every_member_answers_with_the_specified_type(settings: Settings) -> None:
    provider = targets.cloud_provider(settings)

    assert isinstance(provider.name, str) and provider.name == settings.kubernetes_target
    assert isinstance(provider.display_name, str) and provider.display_name
    assert provider.image_builder in {"buildkit", "cloud-build"}
    assert isinstance(provider.requires_immutable_digest, bool)
    assert isinstance(provider.registry_insecure, bool)
    assert isinstance(provider.workload_placement(), WorkloadPlacement)
    assert isinstance(provider.certificate_issuer(), str)
    store = provider.backup_store()
    assert store is None or isinstance(store, BackupObjectStore)
    hostname = provider.accounting_node_hostname()
    assert hostname is None or isinstance(hostname, str)
    assert await provider.registry_credentials() is None
    assert await provider.ensure_image_repository("registry/service") is None
    assert isinstance(provider.runtime_settings(), RuntimeSettings)


def test_kind_answers() -> None:
    provider = KindProvider(_kind_with_minio())

    assert (provider.name, provider.display_name) == ("kind", "Kind")
    assert provider.image_builder == "buildkit"
    assert provider.requires_immutable_digest is False
    assert provider.registry_insecure is True
    assert provider.workload_placement() == WorkloadPlacement()
    assert provider.certificate_issuer() == ""
    assert provider.validate_image_reference("kind-registry:5000/app:abc") == (
        "kind-registry:5000/app:abc"
    )
    assert provider.backup_identity_binder() is None
    assert provider.accounting_node_hostname() is None
    assert provider.backup_store() == BackupObjectStore(
        display_name="S3-compatible",
        destination_root="s3://rudder-backups",
        barman_credentials={},
        endpoint_url="http://minio:9000",
        static_credentials=StaticS3Credentials(
            access_key="rudder-local", secret_key="not-in-logs", region="us-east-1"
        ),
        egress=(EgressRule(cidr=None, ports=(("TCP", 9000),)),),
    )
    assert KindProvider(_kind()).backup_store() is None


def test_gke_answers() -> None:
    provider = GkeProvider(_gke_with_backups())

    assert (provider.name, provider.display_name) == ("gke", "GKE")
    assert provider.image_builder == "cloud-build"
    assert provider.requires_immutable_digest is True
    assert provider.registry_insecure is False
    assert provider.workload_placement() == WorkloadPlacement(
        node_selector={"rudder.pool": "platform"},
        tolerations=(
            {
                "key": "rudder.pool",
                "operator": "Equal",
                "value": "platform",
                "effect": "NoSchedule",
            },
        ),
    )
    assert provider.certificate_issuer() == "rudder-letsencrypt-prod"
    assert provider.validate_image_reference(GKE_IMAGE) == GKE_IMAGE
    with pytest.raises(ValueError, match="Artifact Registry immutable digest"):
        provider.validate_image_reference("asia-south1-docker.pkg.dev/p/rudder/app:latest")
    assert provider.accounting_node_hostname() == "gke-runtime"
    binder = provider.backup_identity_binder()
    assert isinstance(binder, HttpBackupIdentityBroker)
    store = provider.backup_store()
    assert store is not None
    assert store.display_name == "GCS"
    assert store.destination_root == "gs://rudder-backups"
    assert store.requires_identity_binding is True
    assert store.cluster_env == {"GOOGLE_CLOUD_PROJECT": "invytt-2483d"}
    assert store.pod_labels == {}

    not_ready = GkeProvider(_gke())
    assert not_ready.backup_store() is None
    assert not_ready.backup_identity_binder() is None


@pytest.mark.parametrize(
    "settings", [_kind(), _kind_with_minio(), _gke(), _gke_with_backups()]
)
def test_runtime_settings_carry_exactly_the_provider_backup_store(settings: Settings) -> None:
    """Kind and GKE keep the legacy field encoding; it must decode to the
    descriptor their ``backup_store()`` returns."""

    provider = targets.cloud_provider(settings)
    runtime = provider.runtime_settings()

    assert runtime.backup_store is None
    assert runtime.effective_backup_store == provider.backup_store()
    assert runtime.backup_configured is (provider.backup_store() is not None)
    assert runtime == targets.runtime_settings_from(settings)


def test_a_provider_without_legacy_fields_hands_over_its_descriptor() -> None:
    store = BackupObjectStore(
        display_name="Example",
        destination_root="s3://example",
        barman_credentials={"s3Credentials": {"inheritFromIAMRole": True}},
        egress=(EgressRule(cidr=None, ports=(("TCP", 443),)),),
        requires_identity_binding=True,
    )

    class DescriptorProvider(KindProvider):
        def backup_store(self) -> BackupObjectStore | None:
            return store

        def _backup_runtime_fields(self) -> dict[str, Any]:
            return CloudProvider._backup_runtime_fields(self)

    runtime = DescriptorProvider(_kind()).runtime_settings()

    assert runtime.backup_store is store
    assert runtime.effective_backup_store is store
    assert runtime.backup_configured is True
    assert runtime.s3_backup_configured is False
    assert runtime.gcs_backup_configured is False


def test_an_incomplete_provider_fails_at_construction() -> None:
    class Incomplete(CloudProvider):
        name = "kind"
        display_name = "Incomplete"
        image_builder = "buildkit"
        requires_immutable_digest = False

        def workload_placement(self) -> WorkloadPlacement:
            return WorkloadPlacement()

    with pytest.raises(TypeError):
        Incomplete(_kind())  # type: ignore[abstract]


@pytest.mark.asyncio
async def test_kubernetes_client_authentication_per_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []

    async def from_kubeconfig(runtime_settings, *, kubeconfig_path: str):
        calls.append(("kubeconfig", kubeconfig_path))
        return "kubeconfig-client"

    async def from_in_cluster(runtime_settings):
        calls.append(("in-cluster", runtime_settings.local_domain))
        return "in-cluster-client"

    monkeypatch.setattr(targets.AsyncKubernetesApi, "from_kubeconfig", from_kubeconfig)
    monkeypatch.setattr(targets.AsyncKubernetesApi, "from_in_cluster", from_in_cluster)

    kind = KindProvider(_kind())
    gke = GkeProvider(_gke())
    assert await kind.kubernetes_client(kind.runtime_settings()) == "kubeconfig-client"
    assert await gke.kubernetes_client(gke.runtime_settings()) == "in-cluster-client"
    assert calls == [("kubeconfig", "/tmp/kind-kubeconfig"), ("in-cluster", "rudder.invytt.com")]


def test_validate_gke_image_is_still_exported_by_the_builder() -> None:
    assert builder.validate_gke_image is validate_gke_image


def test_secrets_never_appear_in_value_type_reprs() -> None:
    credentials = RegistryCredentials(
        registry_host="registry.example", username="user", password="registry-secret"
    )
    static = StaticS3Credentials(access_key="access-secret", secret_key="key-secret", region="r")

    assert "registry-secret" not in repr(credentials)
    assert "access-secret" not in repr(static)
    assert "key-secret" not in repr(static)


def test_broker_for_target_builds_the_gke_broker_only_when_configured() -> None:
    iam_calls: list[str] = []

    def iam_factory():
        iam_calls.append("iam")
        return object()

    broker = broker_for_target(
        "gke",
        project_id="invytt-2483d",
        backup_service_account="rudder-backup@invytt-2483d.iam.gserviceaccount.com",
        iam_factory=iam_factory,  # type: ignore[arg-type]
    )
    assert isinstance(broker, GkeBackupIdentityBroker)
    assert iam_calls == ["iam"]

    assert (
        broker_for_target(
            "gke", project_id="", backup_service_account="", iam_factory=iam_factory  # type: ignore[arg-type]
        )
        is None
    )
    assert iam_calls == ["iam"]

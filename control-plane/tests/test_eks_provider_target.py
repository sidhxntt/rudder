"""EksProvider answers every interface member; selection and runtime settings."""

from __future__ import annotations

from typing import Any

import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime import targets
from rudder_cp.runtime.backup_identity import HttpBackupIdentityBroker
from rudder_cp.runtime.providers.base import BackupObjectStore, CloudProvider, EgressRule
from rudder_cp.runtime.providers.eks import EksProvider

REGISTRY = "123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder"
BROKER_URL = "http://rudder-backup-identity-broker.rudder-system.svc.cluster.local"
PLATFORM_TOLERATION = {
    "key": "rudder.pool",
    "operator": "Equal",
    "value": "platform",
    "effect": "NoSchedule",
}


def _settings(**overrides: Any) -> Settings:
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
        "buildkit_tls_ca_file": "/tls/ca.crt",
        "buildkit_tls_cert_file": "/tls/tls.crt",
        "buildkit_tls_key_file": "/tls/tls.key",
        "kubernetes_api_server_endpoint_cidr": "10.0.32.0/20",
    }
    values.update(overrides)
    return Settings(_env_file=None, secret_keys="", **values)  # type: ignore[call-arg]


def _ready(**overrides: Any) -> Settings:
    return _settings(
        kubernetes_backup_aws_s3_bucket="rudder-eks-backups",
        kubernetes_backup_aws_identity_ready=True,
        kubernetes_backup_identity_broker_url=BROKER_URL,
        **overrides,
    )


def test_cloud_provider_selects_eks_with_its_final_flags() -> None:
    provider = targets.cloud_provider(_settings())

    assert type(provider) is EksProvider
    assert isinstance(provider, CloudProvider)
    assert (provider.name, provider.display_name) == ("eks", "EKS")
    assert provider.image_builder == "buildkit"
    assert provider.requires_immutable_digest is True
    assert provider.registry_insecure is False


def test_every_synchronous_interface_member_answers() -> None:
    provider = EksProvider(_ready())

    assert provider.workload_placement().node_selector == {"rudder.pool": "workloads"}
    assert provider.certificate_issuer() == "rudder-acme"
    image = f"{REGISTRY}/svc@sha256:{'a' * 64}"
    assert provider.validate_image_reference(image) == image
    assert isinstance(provider.backup_store(), BackupObjectStore)
    assert isinstance(provider.backup_identity_binder(), HttpBackupIdentityBroker)
    assert provider.accounting_node_hostname() == "eks-runtime"


@pytest.mark.asyncio
async def test_eks_uses_the_mounted_service_account(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    async def from_in_cluster(runtime_settings):
        seen.append(runtime_settings)
        return "in-cluster-client"

    async def from_kubeconfig(*_args, **_kwargs):
        raise AssertionError("EKS must never use a kubeconfig")

    monkeypatch.setattr(targets.AsyncKubernetesApi, "from_in_cluster", from_in_cluster)
    monkeypatch.setattr(targets.AsyncKubernetesApi, "from_kubeconfig", from_kubeconfig)

    assert await targets.load_kubernetes_client(_settings()) == "in-cluster-client"
    assert seen[0].local_domain == "rudder.example.com"


def test_workloads_pool_gets_a_selector_and_no_toleration() -> None:
    placement = EksProvider(_settings()).workload_placement()

    assert dict(placement.node_selector) == {"rudder.pool": "workloads"}
    assert placement.tolerations == ()


def test_platform_pool_gets_the_platform_toleration() -> None:
    placement = EksProvider(_settings(kubernetes_workload_pool="platform")).workload_placement()

    assert dict(placement.node_selector) == {"rudder.pool": "platform"}
    assert [dict(item) for item in placement.tolerations] == [PLATFORM_TOLERATION]


def test_runtime_settings_without_backups() -> None:
    runtime = targets.runtime_settings_from(_settings())

    assert runtime.local_domain == "rudder.example.com"
    assert runtime.ingress_class == "nginx"
    assert runtime.certificate_issuer == "rudder-acme"
    assert dict(runtime.workload_node_selector) == {"rudder.pool": "workloads"}
    assert runtime.workload_tolerations == ()
    assert runtime.kubernetes_api_server_endpoint_cidr == "10.0.32.0/20"
    assert runtime.kubernetes_api_server_endpoint_port == 443
    assert runtime.backup_store is None
    assert runtime.effective_backup_store is None
    assert runtime.backup_configured is False
    # No legacy static-S3 or GCS encoding leaks into an EKS runtime.
    assert (runtime.backup_s3_bucket, runtime.backup_gcs_bucket) == ("", "")
    assert targets.backup_identity_broker_from(_settings()) is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"kubernetes_backup_aws_s3_bucket": "rudder-eks-backups"},
        {
            "kubernetes_backup_aws_s3_bucket": "rudder-eks-backups",
            "kubernetes_backup_identity_broker_url": BROKER_URL,
        },
    ],
)
def test_backups_stay_off_until_the_platform_marks_identity_ready(
    overrides: dict[str, Any],
) -> None:
    settings = _settings(**overrides)
    provider = EksProvider(settings)

    assert provider.backup_store() is None
    assert provider.backup_identity_binder() is None
    assert provider.runtime_settings().backup_configured is False


def test_runtime_settings_with_ready_backups() -> None:
    settings = _ready()
    runtime = targets.runtime_settings_from(settings)

    assert runtime.backup_configured is True
    store = runtime.effective_backup_store
    assert store == BackupObjectStore(
        display_name="S3",
        destination_root="s3://rudder-eks-backups",
        barman_credentials={"s3Credentials": {"inheritFromIAMRole": True}},
        cluster_env={"AWS_REGION": "ap-south-1", "AWS_DEFAULT_REGION": "ap-south-1"},
        egress=(
            EgressRule(cidr=None, ports=(("TCP", 53), ("UDP", 53))),
            EgressRule(cidr="169.254.170.23/32", ports=(("TCP", 80),)),
            EgressRule(cidr=None, ports=(("TCP", 443),)),
        ),
        requires_identity_binding=True,
    )
    assert store.static_credentials is None
    assert dict(store.service_account_annotations) == {}
    assert dict(store.pod_labels) == {}

    broker = targets.backup_identity_broker_from(settings)
    assert isinstance(broker, HttpBackupIdentityBroker)
    assert broker.base_url == BROKER_URL

"""AksProvider through the single selection point and the interface."""

from __future__ import annotations

from typing import Any

import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime import targets
from rudder_cp.runtime.backup_identity import HttpBackupIdentityBroker
from rudder_cp.runtime.providers.aks import AksProvider
from rudder_cp.runtime.providers.base import CloudProvider, WorkloadPlacement

VALID: dict[str, Any] = {
    "runtime": "kubernetes",
    "kubernetes_target": "aks",
    "base_domain": "rudder.example.com",
    "kubernetes_public_domain": "rudder.example.com",
    "kubernetes_certificate_issuer": "rudder-acme",
    "registry": "rudderexample.azurecr.io/rudder",
    "kubernetes_workload_pool": "workloads",
    "kubernetes_api_server_endpoint_cidr": "10.0.0.1/32",
    "buildkit_addr": "tcp://buildkitd.rudder-build.svc.cluster.local:1234",
    "buildkit_tls_ca_file": "/etc/rudder/buildkit-tls/ca.crt",
    "buildkit_tls_cert_file": "/etc/rudder/buildkit-tls/tls.crt",
    "buildkit_tls_key_file": "/etc/rudder/buildkit-tls/tls.key",
}
BACKUP: dict[str, Any] = {
    "kubernetes_backup_azure_storage_account": "rudderbackups",
    "kubernetes_backup_azure_container": "backups",
    "kubernetes_backup_azure_client_id": "00000000-0000-0000-0000-0000000000b1",
    "kubernetes_backup_azure_identity_ready": True,
    "kubernetes_backup_identity_broker_url": "http://rudder-backup-identity-broker.rudder-system",
}
PLATFORM_TOLERATION = {
    "key": "rudder.pool",
    "operator": "Equal",
    "value": "platform",
    "effect": "NoSchedule",
}


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, secret_keys="", **{**VALID, **overrides})  # type: ignore[call-arg]


def test_cloud_provider_selects_aks_with_its_flags() -> None:
    provider = targets.cloud_provider(_settings())

    assert type(provider) is AksProvider
    assert isinstance(provider, CloudProvider)
    assert (provider.name, provider.display_name) == ("aks", "AKS")
    assert provider.image_builder == "buildkit"
    assert provider.requires_immutable_digest is True
    assert provider.registry_insecure is False
    assert provider.certificate_issuer() == "rudder-acme"
    assert provider.accounting_node_hostname() == "aks-runtime"


def test_workloads_pool_has_a_selector_and_no_toleration() -> None:
    placement = AksProvider(_settings()).workload_placement()
    assert placement == WorkloadPlacement(node_selector={"rudder.pool": "workloads"})
    assert placement.tolerations == ()


def test_platform_pool_tolerates_the_platform_taint() -> None:
    placement = AksProvider(_settings(kubernetes_workload_pool="platform")).workload_placement()
    assert dict(placement.node_selector) == {"rudder.pool": "platform"}
    assert [dict(item) for item in placement.tolerations] == [PLATFORM_TOLERATION]


def test_runtime_settings_without_backups() -> None:
    runtime = targets.runtime_settings_from(_settings())

    assert runtime.local_domain == "rudder.example.com"
    assert runtime.certificate_issuer == "rudder-acme"
    assert runtime.workload_node_selector == {"rudder.pool": "workloads"}
    assert runtime.workload_tolerations == ()
    assert runtime.kubernetes_api_server_endpoint_cidr == "10.0.0.1/32"
    assert runtime.backup_store is None
    assert runtime.effective_backup_store is None
    assert runtime.backup_configured is False
    assert targets.backup_identity_broker_from(_settings()) is None


def test_runtime_settings_with_ready_backups_carry_the_descriptor() -> None:
    settings = _settings(**BACKUP)
    runtime = targets.runtime_settings_from(settings)

    assert runtime.backup_store is not None
    assert runtime.effective_backup_store is runtime.backup_store
    assert runtime.backup_configured is True
    assert runtime.backup_store.display_name == "Azure Blob"
    # No legacy fields leak through.
    assert (runtime.backup_s3_bucket, runtime.backup_gcs_bucket) == ("", "")

    broker = targets.backup_identity_broker_from(settings)
    assert isinstance(broker, HttpBackupIdentityBroker)
    assert broker.base_url == "http://rudder-backup-identity-broker.rudder-system"


@pytest.mark.asyncio
async def test_kubernetes_client_uses_the_mounted_service_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    async def from_in_cluster(runtime):
        calls.append(runtime)
        return "in-cluster-client"

    async def from_kubeconfig(*_args, **_kwargs):
        pytest.fail("AKS must never read an operator kubeconfig")

    monkeypatch.setattr(targets.AsyncKubernetesApi, "from_in_cluster", from_in_cluster)
    monkeypatch.setattr(targets.AsyncKubernetesApi, "from_kubeconfig", from_kubeconfig)

    assert await targets.load_kubernetes_client(_settings()) == "in-cluster-client"
    assert calls[0].workload_node_selector == {"rudder.pool": "workloads"}


@pytest.mark.asyncio
async def test_ensure_image_repository_is_a_no_op() -> None:
    # ACR creates repositories implicitly on the first push.
    assert await AksProvider(_settings()).ensure_image_repository("x") is None

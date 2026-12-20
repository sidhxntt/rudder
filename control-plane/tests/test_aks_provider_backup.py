"""AKS CNPG backups to Azure Blob, rendered through the real KubernetesRuntime."""

from __future__ import annotations

from typing import Any

import pytest
from kubernetes_asyncio import client
from kubernetes_asyncio.client import ApiException

from rudder_cp.config import Settings
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, KubernetesRuntime, RuntimeSettings
from rudder_cp.runtime.models import ComposeService, KubernetesRelease
from rudder_cp.runtime.providers.aks import AksProvider
from rudder_cp.runtime.providers.base import EgressRule

NAMESPACE = "rudder-shop-production"
CLIENT_ID = "00000000-0000-0000-0000-0000000000b1"
BACKUP: dict[str, Any] = {
    "kubernetes_target": "aks",
    "kubernetes_workload_pool": "workloads",
    "kubernetes_certificate_issuer": "rudder-acme",
    "kubernetes_backup_azure_storage_account": "rudderbackups",
    "kubernetes_backup_azure_container": "backups",
    "kubernetes_backup_azure_client_id": CLIENT_ID,
    "kubernetes_backup_azure_identity_ready": True,
    "kubernetes_backup_identity_broker_url": "http://broker",
}


def _provider(**overrides: Any) -> AksProvider:
    return AksProvider(Settings.model_construct(**{**BACKUP, **overrides}))


def test_backup_store_descriptor() -> None:
    store = _provider().backup_store()

    assert store is not None
    assert store.display_name == "Azure Blob"
    assert store.destination_root == "https://rudderbackups.blob.core.windows.net/backups"
    assert store.barman_credentials == {"azureCredentials": {"inheritFromAzureAD": True}}
    assert store.service_account_annotations == {"azure.workload.identity/client-id": CLIENT_ID}
    assert store.pod_labels == {"azure.workload.identity/use": "true"}
    assert store.cluster_env == {}
    assert store.endpoint_url == ""
    assert store.static_credentials is None
    assert store.egress == (
        EgressRule(cidr=None, ports=(("TCP", 53), ("UDP", 53))),
        EgressRule(cidr=None, ports=(("TCP", 443),)),
    )
    assert store.requires_identity_binding is True


@pytest.mark.parametrize(
    "missing",
    [
        {"kubernetes_backup_azure_storage_account": ""},
        {"kubernetes_backup_azure_container": ""},
        {"kubernetes_backup_azure_client_id": ""},
        {"kubernetes_backup_azure_identity_ready": False},
        {"kubernetes_backup_identity_broker_url": ""},
    ],
)
def test_nothing_is_offered_until_every_input_and_the_ready_flag_are_set(
    missing: dict[str, Any],
) -> None:
    provider = _provider(**missing)
    assert provider.backup_store() is None
    assert provider.backup_identity_binder() is None
    assert provider.runtime_settings().backup_configured is False


# ---- rendering -------------------------------------------------------------


def _serialise(value: object) -> object:
    return object.__new__(client.ApiClient).sanitize_for_serialization(value)


class _Broker:
    def __init__(self, calls: list[tuple[str, object]]) -> None:
        self.calls = calls

    async def ensure_cnpg_binding(self, *, namespace: str, service_account_name: str) -> None:
        self.calls.append(("broker-binding", (namespace, service_account_name)))


class _Custom:
    def __init__(self, calls: list[tuple[str, object]]) -> None:
        self.calls = calls

    async def get_namespaced_custom_object(self, **_kwargs):
        raise ApiException(status=404)

    async def create_namespaced_custom_object(self, **kwargs) -> None:
        self.calls.append(("create Cluster", kwargs["body"]))


class _Api:
    """Records runtime calls; CNPG objects come from the real adapter."""

    def __init__(self, settings: RuntimeSettings) -> None:
        self.calls: list[tuple[str, object]] = []
        real = object.__new__(AsyncKubernetesApi)
        real.settings = settings
        real.custom = _Custom(self.calls)

        async def create_or_replace(_read, _create, _replace, name, body, *, namespace) -> None:
            assert namespace == NAMESPACE
            kind = type(body).__name__.removeprefix("V1")
            self.calls.append((f"apply {kind}/{name}", _serialise(body)))

        stub = type("Stub", (), {"__getattr__": lambda _self, _name: None})()
        real.core = real.networking = stub
        real._create_or_replace = create_or_replace
        self.real = real

    async def ensure_namespace(self, namespace, labels) -> None:
        self.calls.append(("namespace", namespace))

    async def ensure_guardrails(self, namespace, labels) -> None:
        self.calls.append(("guardrails", namespace))

    async def ensure_workload_service_account(self, namespace, *, name, labels) -> None:
        self.calls.append(("workload-service-account", name))

    async def ensure_cnpg_backup_service_account(self, namespace, *, name, labels) -> None:
        await self.real.ensure_cnpg_backup_service_account(namespace, name=name, labels=labels)

    async def apply_cloudnative_postgres(self, namespace, spec) -> None:
        await self.real.apply_cloudnative_postgres(namespace, spec)

    async def apply_cloudnative_postgres_scheduled_backup(self, namespace, spec) -> None:
        self.calls.append(("scheduled-backup", spec.name))

    async def apply_service(self, namespace, spec) -> None:
        self.calls.append(("service", spec.name))

    async def wait_cloudnative_postgres_ready(
        self, namespace, spec, *, timeout_seconds, poll_seconds
    ) -> str:
        return f"pod-{spec.name}-1"

    async def delete_release(self, namespace, release_id) -> None:
        self.calls.append(("cleanup", release_id))


def _release() -> KubernetesRelease:
    return KubernetesRelease(
        namespace=NAMESPACE,
        release_id="aabbccdd-1234-5678-9abc-def012345678",
        services=(
            ComposeService(
                name="postgres",
                image="postgres:16-alpine",
                port=5432,
                stateful=True,
                volume_mount_path="/var/lib/postgresql/data",
                managed_database_engine="postgres",
                environment={
                    "POSTGRES_DB": "app",
                    "POSTGRES_USER": "rudder",
                    "POSTGRES_PASSWORD": "not-in-logs",
                },
            ),
        ),
    )


@pytest.mark.asyncio
async def test_rendered_cluster_service_account_and_egress() -> None:
    settings = _provider().runtime_settings()
    api = _Api(settings)
    runtime = KubernetesRuntime(api, settings, backup_identity_broker=_Broker(api.calls))
    await runtime.apply(_release(), project_id="project", environment_id="environment")
    names = [name for name, _value in api.calls]
    rendered = dict(api.calls)

    # Identity first: the ServiceAccount, then the broker, then the Cluster.
    assert names.index("apply ServiceAccount/postgres") < names.index("broker-binding")
    assert names.index("broker-binding") < names.index("create Cluster")
    assert rendered["broker-binding"] == (NAMESPACE, "postgres")
    assert "scheduled-backup" in names
    # No storage key Secret is ever created.
    assert not [name for name in names if name.startswith("apply Secret/postgres-backup")]

    account = rendered["apply ServiceAccount/postgres"]
    assert account["metadata"]["annotations"] == {"azure.workload.identity/client-id": CLIENT_ID}

    cluster = rendered["create Cluster"]["spec"]
    assert cluster["backup"]["barmanObjectStore"] == {
        "destinationPath": (
            "https://rudderbackups.blob.core.windows.net/backups/rudder/"
            "rudder-shop-production/postgres"
        ),
        "azureCredentials": {"inheritFromAzureAD": True},
        "wal": {"compression": "gzip"},
    }
    assert cluster["serviceAccountTemplate"] == {
        "metadata": {"annotations": {"azure.workload.identity/client-id": CLIENT_ID}}
    }
    assert cluster["inheritedMetadata"] == {"labels": {"azure.workload.identity/use": "true"}}
    assert "env" not in cluster
    # Customer databases land on the untainted workloads pool.
    assert cluster["affinity"] == {"nodeSelector": {"rudder.pool": "workloads"}}

    egress = rendered["apply NetworkPolicy/postgres-backup-egress"]["spec"]
    assert egress["podSelector"] == {"matchLabels": {"cnpg.io/cluster": "postgres"}}
    assert egress["egress"] == [
        {"ports": [{"port": 53, "protocol": "TCP"}, {"port": 53, "protocol": "UDP"}]},
        {"ports": [{"port": 443, "protocol": "TCP"}]},
    ]


@pytest.mark.asyncio
async def test_nothing_backup_related_renders_when_not_ready() -> None:
    settings = _provider(kubernetes_backup_azure_identity_ready=False).runtime_settings()
    api = _Api(settings)
    runtime = KubernetesRuntime(api, settings, backup_identity_broker=_Broker(api.calls))
    await runtime.apply(_release(), project_id="project", environment_id="environment")
    names = [name for name, _value in api.calls]
    rendered = dict(api.calls)

    assert "broker-binding" not in names
    assert "apply ServiceAccount/postgres" not in names
    assert "scheduled-backup" not in names
    assert not [name for name in names if name.endswith("-backup-egress")]
    cluster = rendered["create Cluster"]["spec"]
    assert "backup" not in cluster
    assert "inheritedMetadata" not in cluster
    assert "serviceAccountTemplate" not in cluster

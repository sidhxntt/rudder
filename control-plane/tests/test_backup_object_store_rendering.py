"""The CNPG backup renderer is driven only by a ``BackupObjectStore``.

Hand-made EKS-like and AKS-like descriptors prove that a new provider needs
no renderer change: destination, credentials, ServiceAccount annotations,
Pod labels, Cluster env, egress and the identity-binding order all come from
the descriptor.
"""

from __future__ import annotations

import pytest
from kubernetes_asyncio import client
from kubernetes_asyncio.client import ApiException

from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, KubernetesRuntime, RuntimeSettings
from rudder_cp.runtime.models import ComposeService, KubernetesRelease
from rudder_cp.runtime.providers.base import BackupObjectStore, EgressRule

NAMESPACE = "rudder-shop-production"

EKS_LIKE = BackupObjectStore(
    display_name="S3",
    destination_root="s3://rudder-eks-backups",
    barman_credentials={"s3Credentials": {"inheritFromIAMRole": True}},
    cluster_env={"AWS_REGION": "ap-south-1"},
    egress=(
        EgressRule(cidr=None, ports=(("TCP", 53), ("UDP", 53))),
        EgressRule(cidr="169.254.170.23/32", ports=(("TCP", 80),)),
        EgressRule(cidr=None, ports=(("TCP", 443),)),
    ),
    requires_identity_binding=True,
)

AKS_LIKE = BackupObjectStore(
    display_name="Azure Blob",
    destination_root="https://rudderbackups.blob.core.windows.net/backups",
    barman_credentials={"azureCredentials": {"inheritFromAzureAD": True}},
    service_account_annotations={
        "azure.workload.identity/client-id": "00000000-0000-0000-0000-00000000c1d0"
    },
    pod_labels={"azure.workload.identity/use": "true"},
    egress=(
        EgressRule(cidr=None, ports=(("TCP", 53), ("UDP", 53))),
        EgressRule(cidr=None, ports=(("TCP", 443),)),
    ),
    requires_identity_binding=True,
)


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
        names = (
            "read_namespaced_secret",
            "create_namespaced_secret",
            "replace_namespaced_secret",
            "read_namespaced_service_account",
            "create_namespaced_service_account",
            "replace_namespaced_service_account",
            "read_namespaced_network_policy",
            "create_namespaced_network_policy",
            "replace_namespaced_network_policy",
        )
        stub = type("Stub", (), dict.fromkeys(names))()
        real.core = stub
        real.networking = stub

        async def create_or_replace(_read, _create, _replace, name, body, *, namespace) -> None:
            assert namespace == NAMESPACE
            kind = type(body).__name__.removeprefix("V1")
            self.calls.append((f"apply {kind}/{name}", _serialise(body)))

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


async def _render(store: BackupObjectStore) -> list[tuple[str, object]]:
    settings = RuntimeSettings(backup_store=store)
    api = _Api(settings)
    runtime = KubernetesRuntime(api, settings, backup_identity_broker=_Broker(api.calls))
    await runtime.apply(_release(), project_id="project", environment_id="environment")
    return api.calls


def _by_name(calls: list[tuple[str, object]]) -> dict[str, object]:
    return dict(calls)


@pytest.mark.asyncio
async def test_eks_like_store_renders_without_any_annotation_or_secret() -> None:
    calls = await _render(EKS_LIKE)
    names = [name for name, _value in calls]

    # Identity first: ServiceAccount, then the broker, then the Cluster.
    assert names.index("apply ServiceAccount/postgres") < names.index("broker-binding")
    assert names.index("broker-binding") < names.index("create Cluster")
    assert "apply Secret/postgres-backup-s3" not in names
    assert "scheduled-backup" in names

    account = _by_name(calls)["apply ServiceAccount/postgres"]
    assert "annotations" not in account["metadata"]
    cluster = _by_name(calls)["create Cluster"]["spec"]
    assert cluster["backup"]["barmanObjectStore"] == {
        "destinationPath": "s3://rudder-eks-backups/rudder/rudder-shop-production/postgres",
        "s3Credentials": {"inheritFromIAMRole": True},
        "wal": {"compression": "gzip"},
    }
    assert cluster["env"] == [{"name": "AWS_REGION", "value": "ap-south-1"}]
    assert "serviceAccountTemplate" not in cluster
    assert "inheritedMetadata" not in cluster

    egress = _by_name(calls)["apply NetworkPolicy/postgres-backup-egress"]["spec"]["egress"]
    assert egress == [
        {"ports": [{"port": 53, "protocol": "TCP"}, {"port": 53, "protocol": "UDP"}]},
        {
            "ports": [{"port": 80, "protocol": "TCP"}],
            "to": [{"ipBlock": {"cidr": "169.254.170.23/32"}}],
        },
        {"ports": [{"port": 443, "protocol": "TCP"}]},
    ]


@pytest.mark.asyncio
async def test_aks_like_store_renders_workload_identity_annotation_and_label() -> None:
    calls = await _render(AKS_LIKE)
    names = [name for name, _value in calls]

    assert names.index("apply ServiceAccount/postgres") < names.index("broker-binding")
    assert names.index("broker-binding") < names.index("create Cluster")

    account = _by_name(calls)["apply ServiceAccount/postgres"]
    assert account["metadata"]["annotations"] == {
        "azure.workload.identity/client-id": "00000000-0000-0000-0000-00000000c1d0"
    }
    cluster = _by_name(calls)["create Cluster"]["spec"]
    assert cluster["backup"]["barmanObjectStore"] == {
        "destinationPath": (
            "https://rudderbackups.blob.core.windows.net/backups/rudder/"
            "rudder-shop-production/postgres"
        ),
        "azureCredentials": {"inheritFromAzureAD": True},
        "wal": {"compression": "gzip"},
    }
    assert cluster["serviceAccountTemplate"] == {
        "metadata": {
            "annotations": {
                "azure.workload.identity/client-id": "00000000-0000-0000-0000-00000000c1d0"
            }
        }
    }
    assert cluster["inheritedMetadata"] == {"labels": {"azure.workload.identity/use": "true"}}
    assert "env" not in cluster
    egress = _by_name(calls)["apply NetworkPolicy/postgres-backup-egress"]["spec"]["egress"]
    assert [rule.get("to") for rule in egress] == [None, None]


@pytest.mark.asyncio
async def test_missing_broker_message_names_the_store() -> None:
    settings = RuntimeSettings(backup_store=AKS_LIKE)
    runtime = KubernetesRuntime(_Api(settings), settings, backup_identity_broker=None)

    with pytest.raises(
        RuntimeError,
        match=r"^Azure Blob PostgreSQL backups require the environment backup identity broker\.$",
    ):
        await runtime.apply(_release(), project_id="project", environment_id="environment")


def test_rendered_body_cannot_mutate_the_descriptor() -> None:
    api = object.__new__(AsyncKubernetesApi)
    api.settings = RuntimeSettings(backup_store=EKS_LIKE)

    rendered = api.cloudnative_postgres_object_store(NAMESPACE, "postgres")
    rendered["s3Credentials"]["inheritFromIAMRole"] = False

    assert EKS_LIKE.barman_credentials == {"s3Credentials": {"inheritFromIAMRole": True}}


def test_a_descriptor_takes_precedence_over_legacy_fields() -> None:
    settings = RuntimeSettings(
        backup_store=EKS_LIKE,
        backup_gcs_bucket="legacy",
        backup_gcp_service_account="legacy@example.iam.gserviceaccount.com",
    )

    assert settings.effective_backup_store is EKS_LIKE
    assert settings.backup_configured is True


@pytest.mark.asyncio
async def test_a_store_without_identity_binding_cannot_create_the_cnpg_account() -> None:
    api = object.__new__(AsyncKubernetesApi)
    api.settings = RuntimeSettings(
        backup_store=BackupObjectStore(
            display_name="Plain",
            destination_root="s3://plain",
            barman_credentials={},
        )
    )

    with pytest.raises(RuntimeError, match="requires a cloud backup identity"):
        await api.ensure_cnpg_backup_service_account(NAMESPACE, name="postgres", labels={})

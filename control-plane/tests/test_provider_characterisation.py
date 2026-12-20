"""Characterisation snapshots for the Kind and GKE Kubernetes targets.

These tests were written against the pre-``CloudProvider`` code and must stay
byte-identical across the provider extraction. They pin what each target
renders and dispatches today: the runtime settings translation, the managed
PostgreSQL objects (CNPG Cluster, backup egress NetworkPolicy, S3 Secret,
backup ServiceAccount) and their call order, the image build dispatch, the
accounting anchor and the rollback digest guard.

Fakes are local on purpose: this file must not depend on another test module.
"""

from __future__ import annotations

import dataclasses
from typing import Any
from uuid import UUID, uuid4

import pytest
from kubernetes_asyncio import client
from kubernetes_asyncio.client import ApiException
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings
from rudder_cp.logs.store import BuildLogStore
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Instance,
    InstanceStatus,
    Node,
    NodeStatus,
)
from rudder_cp.runtime import targets
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, KubernetesRuntime
from rudder_cp.runtime.models import ComposeService, KubernetesRelease
from rudder_cp.services import builder, deploy, rollbacks
from rudder_cp.services.builder import BuildRequest

GKE_REGISTRY = "asia-south1-docker.pkg.dev/invytt-2483d/rudder"
GKE_SERVICE_ACCOUNT = "rudder-backup@invytt-2483d.iam.gserviceaccount.com"
BROKER_URL = "http://rudder-backup-identity-broker.rudder-system"
NAMESPACE = "rudder-shop-production"


def _kind_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "runtime": "kubernetes",
        "kubernetes_target": "kind",
        "kubernetes_kubeconfig": "/tmp/kind-kubeconfig",
        "registry": "kind-registry:5000",
        "secret_keys": "",
        "kubernetes_api_server_endpoint_cidr": "172.20.0.7/32",
        "kubernetes_api_server_endpoint_port": 6443,
        "kubernetes_backup_s3_endpoint": "http://minio:9000",
        "kubernetes_backup_s3_bucket": "rudder-backups",
        "kubernetes_backup_s3_access_key": "rudder-local",
        "kubernetes_backup_s3_secret_key": "not-in-logs",
        "kubernetes_backup_s3_region": "us-east-1",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def _gke_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "runtime": "kubernetes",
        "kubernetes_target": "gke",
        "base_domain": "rudder.invytt.com",
        "kubernetes_public_domain": "rudder.invytt.com",
        "kubernetes_certificate_issuer": "rudder-letsencrypt-prod",
        "registry": GKE_REGISTRY,
        "secret_keys": "",
        "gcp_project_id": "invytt-2483d",
        "gcp_region": "asia-south1",
        "kubernetes_api_server_endpoint_cidr": "10.80.0.15/32",
        "kubernetes_backup_gcs_bucket": "rudder-backups",
        "kubernetes_backup_gcp_service_account": GKE_SERVICE_ACCOUNT,
        "kubernetes_backup_gcs_identity_ready": True,
        "kubernetes_backup_identity_broker_url": BROKER_URL,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


# Every RuntimeSettings field that existed before the provider extraction.
_RUNTIME_FIELDS = (
    "local_domain",
    "ingress_class",
    "certificate_issuer",
    "readiness_timeout_seconds",
    "readiness_poll_seconds",
    "backup_s3_endpoint",
    "backup_s3_bucket",
    "backup_s3_access_key",
    "backup_s3_secret_key",
    "backup_s3_region",
    "backup_schedule",
    "backup_gcs_bucket",
    "backup_gcp_service_account",
    "backup_gcp_project_id",
    "workload_node_selector",
    "workload_tolerations",
    "kubernetes_api_server_endpoint_cidr",
    "kubernetes_api_server_endpoint_port",
)


def _runtime_snapshot(settings: Settings) -> dict[str, object]:
    runtime = targets.runtime_settings_from(settings)
    names = {field.name for field in dataclasses.fields(runtime)}
    assert set(_RUNTIME_FIELDS) <= names
    return {name: getattr(runtime, name) for name in _RUNTIME_FIELDS}


def test_kind_runtime_settings_snapshot() -> None:
    assert _runtime_snapshot(_kind_settings()) == {
        "local_domain": "localhost",
        "ingress_class": "nginx",
        "certificate_issuer": "",
        "readiness_timeout_seconds": 180,
        "readiness_poll_seconds": 2.0,
        "backup_s3_endpoint": "http://minio:9000",
        "backup_s3_bucket": "rudder-backups",
        "backup_s3_access_key": "rudder-local",
        "backup_s3_secret_key": "not-in-logs",
        "backup_s3_region": "us-east-1",
        "backup_schedule": "0 0 2 * * *",
        "backup_gcs_bucket": "",
        "backup_gcp_service_account": "",
        "backup_gcp_project_id": "",
        "workload_node_selector": {},
        "workload_tolerations": (),
        "kubernetes_api_server_endpoint_cidr": "172.20.0.7/32",
        "kubernetes_api_server_endpoint_port": 6443,
    }


def test_kind_runtime_settings_without_backups_snapshot() -> None:
    settings = _kind_settings(
        kubernetes_backup_s3_endpoint="",
        kubernetes_backup_s3_bucket="",
        kubernetes_backup_s3_access_key="",
        kubernetes_backup_s3_secret_key="",
    )
    snapshot = _runtime_snapshot(settings)
    assert snapshot["backup_s3_endpoint"] == ""
    assert snapshot["backup_gcs_bucket"] == ""
    assert targets.runtime_settings_from(settings).backup_configured is False


def test_gke_runtime_settings_snapshot() -> None:
    assert _runtime_snapshot(_gke_settings()) == {
        "local_domain": "rudder.invytt.com",
        "ingress_class": "nginx",
        "certificate_issuer": "rudder-letsencrypt-prod",
        "readiness_timeout_seconds": 180,
        "readiness_poll_seconds": 2.0,
        "backup_s3_endpoint": "",
        "backup_s3_bucket": "",
        "backup_s3_access_key": "",
        "backup_s3_secret_key": "",
        "backup_s3_region": "us-east-1",
        "backup_schedule": "0 0 2 * * *",
        "backup_gcs_bucket": "rudder-backups",
        "backup_gcp_service_account": GKE_SERVICE_ACCOUNT,
        "backup_gcp_project_id": "invytt-2483d",
        "workload_node_selector": {"rudder.pool": "platform"},
        "workload_tolerations": (
            {
                "key": "rudder.pool",
                "operator": "Equal",
                "value": "platform",
                "effect": "NoSchedule",
            },
        ),
        "kubernetes_api_server_endpoint_cidr": "10.80.0.15/32",
        "kubernetes_api_server_endpoint_port": 443,
    }


def test_gke_runtime_settings_before_backup_identity_is_ready_snapshot() -> None:
    snapshot = _runtime_snapshot(
        _gke_settings(
            kubernetes_backup_gcs_identity_ready=False,
            kubernetes_backup_identity_broker_url="",
        )
    )
    assert snapshot["backup_gcs_bucket"] == ""
    assert snapshot["backup_gcp_service_account"] == ""
    assert snapshot["backup_gcp_project_id"] == ""
    assert snapshot["certificate_issuer"] == "rudder-letsencrypt-prod"
    assert snapshot["workload_node_selector"] == {"rudder.pool": "platform"}


def test_backup_identity_broker_mapping_snapshot() -> None:
    assert targets.backup_identity_broker_from(_kind_settings()) is None
    assert (
        targets.backup_identity_broker_from(
            _gke_settings(
                kubernetes_backup_gcs_identity_ready=False,
                kubernetes_backup_identity_broker_url="",
            )
        )
        is None
    )
    broker = targets.backup_identity_broker_from(_gke_settings())
    assert type(broker).__name__ == "HttpBackupIdentityBroker"
    assert broker.base_url == BROKER_URL


# --------------------------------------------------------------- rendering


def _serialise(value: object) -> object:
    """Kubernetes models and dicts to plain JSON-shaped data."""
    serialiser = object.__new__(client.ApiClient)
    return serialiser.sanitize_for_serialization(value)


class _RecordingBroker:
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
        self.calls.append(
            (
                f"create {kwargs['plural']}",
                {"namespace": kwargs["namespace"], "body": kwargs["body"]},
            )
        )


class _RenderingApi:
    """Records every runtime call; renders CNPG objects with the real adapter.

    The managed-PostgreSQL methods delegate to a real ``AsyncKubernetesApi``
    whose Kubernetes clients are replaced by recorders, so the snapshot is
    the exact body the product would send.
    """

    def __init__(self, runtime_settings) -> None:
        self.calls: list[tuple[str, object]] = []
        real = object.__new__(AsyncKubernetesApi)
        real.settings = runtime_settings
        real.custom = _Custom(self.calls)
        sentinel = object()
        real.core = type(
            "Core",
            (),
            {
                "read_namespaced_secret": sentinel,
                "create_namespaced_secret": sentinel,
                "replace_namespaced_secret": sentinel,
                "read_namespaced_service_account": sentinel,
                "create_namespaced_service_account": sentinel,
                "replace_namespaced_service_account": sentinel,
            },
        )()
        real.networking = type(
            "Networking",
            (),
            {
                "read_namespaced_network_policy": sentinel,
                "create_namespaced_network_policy": sentinel,
                "replace_namespaced_network_policy": sentinel,
            },
        )()

        async def create_or_replace(_read, _create, _replace, name, body, *, namespace) -> None:
            kind = type(body).__name__.removeprefix("V1")
            self.calls.append(
                (f"apply {kind}/{name}", {"namespace": namespace, "body": _serialise(body)})
            )

        real._create_or_replace = create_or_replace
        self.real = real

    async def ensure_namespace(self, namespace: str, labels: dict[str, str]) -> None:
        self.calls.append(("namespace", namespace))

    async def ensure_guardrails(self, namespace: str, labels: dict[str, str]) -> None:
        self.calls.append(("guardrails", namespace))

    async def ensure_workload_service_account(
        self, namespace: str, *, name: str, labels: dict[str, str]
    ) -> None:
        self.calls.append(("workload-service-account", name))

    async def ensure_cnpg_backup_service_account(
        self, namespace: str, *, name: str, labels: dict[str, str]
    ) -> None:
        await self.real.ensure_cnpg_backup_service_account(namespace, name=name, labels=labels)

    async def apply_cloudnative_postgres(self, namespace: str, spec) -> None:
        await self.real.apply_cloudnative_postgres(namespace, spec)

    async def apply_cloudnative_postgres_scheduled_backup(self, namespace: str, spec) -> None:
        self.calls.append(("scheduled-backup", spec.name))

    async def apply_service(self, namespace: str, spec) -> None:
        self.calls.append(("service", spec.name))

    async def wait_cloudnative_postgres_ready(
        self, namespace: str, spec, *, timeout_seconds: int, poll_seconds: float
    ) -> str:
        self.calls.append(("cloudnative-postgres-ready", spec.name))
        return f"pod-{spec.name}-1"

    async def promote_public_service(self, namespace: str, spec) -> None:
        self.calls.append(("ingress", spec.name))

    async def delete_release(self, namespace: str, release_id: str) -> None:
        self.calls.append(("cleanup", release_id))


def _postgres_release() -> KubernetesRelease:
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
                    "POSTGRES_PASSWORD": "fixed-password",
                },
            ),
        ),
    )


async def _render(settings: Settings) -> list[tuple[str, object]]:
    api = _RenderingApi(targets.runtime_settings_from(settings))
    runtime = KubernetesRuntime(
        api,
        targets.runtime_settings_from(settings),
        backup_identity_broker=(
            _RecordingBroker(api.calls)
            if targets.backup_identity_broker_from(settings) is not None
            else None
        ),
    )
    await runtime.apply(_postgres_release(), project_id="project", environment_id="environment")
    return api.calls


_LABELS = {
    "app.kubernetes.io/managed-by": "rudder",
    "rudder.project": "project",
    "rudder.environment": "environment",
    "rudder.release": "stateful",
    "rudder.service": "postgres",
    "rudder.workload": "postgres",
}

_APP_USER_SECRET = {
    "namespace": NAMESPACE,
    "body": {
        "metadata": {"labels": _LABELS, "name": "postgres-app-user"},
        "type": "kubernetes.io/basic-auth",
        "data": {"username": "cnVkZGVy", "password": "Zml4ZWQtcGFzc3dvcmQ="},  # gitleaks:allow
    },
}

_INITDB = {
    "initdb": {"database": "app", "owner": "rudder", "secret": {"name": "postgres-app-user"}}
}


@pytest.mark.asyncio
async def test_kind_minio_managed_postgres_render_snapshot() -> None:
    calls = await _render(_kind_settings())

    assert calls == [
        ("namespace", NAMESPACE),
        ("guardrails", NAMESPACE),
        ("workload-service-account", "rudder-workload"),
        (
            "apply NetworkPolicy/postgres-backup-egress",
            {
                "namespace": NAMESPACE,
                "body": {
                    "metadata": {"labels": _LABELS, "name": "postgres-backup-egress"},
                    "spec": {
                        "egress": [{"ports": [{"port": 9000, "protocol": "TCP"}]}],
                        "podSelector": {"matchLabels": {"cnpg.io/cluster": "postgres"}},
                        "policyTypes": ["Egress"],
                    },
                },
            },
        ),
        ("apply Secret/postgres-app-user", _APP_USER_SECRET),
        (
            "apply Secret/postgres-backup-s3",
            {
                "namespace": NAMESPACE,
                "body": {
                    "metadata": {"labels": _LABELS, "name": "postgres-backup-s3"},
                    "type": "Opaque",
                    "data": {
                        "ACCESS_KEY_ID": "cnVkZGVyLWxvY2Fs",
                        "ACCESS_SECRET_KEY": "bm90LWluLWxvZ3M=",  # gitleaks:allow
                        "REGION": "dXMtZWFzdC0x",
                    },
                },
            },
        ),
        (
            "create clusters",
            {
                "namespace": NAMESPACE,
                "body": {
                    "apiVersion": "postgresql.cnpg.io/v1",
                    "kind": "Cluster",
                    "metadata": {"name": "postgres", "labels": _LABELS},
                    "spec": {
                        "instances": 1,
                        "storage": {"size": "1024Mi"},
                        "bootstrap": _INITDB,
                        "backup": {
                            "retentionPolicy": "7d",
                            "barmanObjectStore": {
                                "destinationPath": (
                                    "s3://rudder-backups/rudder/rudder-shop-production/postgres"
                                ),
                                "endpointURL": "http://minio:9000",
                                "s3Credentials": {
                                    "accessKeyId": {
                                        "name": "postgres-backup-s3",
                                        "key": "ACCESS_KEY_ID",
                                    },
                                    "secretAccessKey": {
                                        "name": "postgres-backup-s3",
                                        "key": "ACCESS_SECRET_KEY",
                                    },
                                    "region": {"name": "postgres-backup-s3", "key": "REGION"},
                                },
                                "wal": {"compression": "gzip"},
                            },
                        },
                    },
                },
            },
        ),
        ("scheduled-backup", "postgres-scheduled-backup"),
        ("service", "postgres"),
        ("service", "postgres-read"),
        ("cloudnative-postgres-ready", "postgres"),
    ]


@pytest.mark.asyncio
async def test_kind_without_backups_managed_postgres_render_snapshot() -> None:
    calls = await _render(
        _kind_settings(
            kubernetes_backup_s3_endpoint="",
            kubernetes_backup_s3_bucket="",
            kubernetes_backup_s3_access_key="",
            kubernetes_backup_s3_secret_key="",
        )
    )

    assert calls == [
        ("namespace", NAMESPACE),
        ("guardrails", NAMESPACE),
        ("workload-service-account", "rudder-workload"),
        ("apply Secret/postgres-app-user", _APP_USER_SECRET),
        (
            "create clusters",
            {
                "namespace": NAMESPACE,
                "body": {
                    "apiVersion": "postgresql.cnpg.io/v1",
                    "kind": "Cluster",
                    "metadata": {"name": "postgres", "labels": _LABELS},
                    "spec": {
                        "instances": 1,
                        "storage": {"size": "1024Mi"},
                        "bootstrap": _INITDB,
                    },
                },
            },
        ),
        ("service", "postgres"),
        ("service", "postgres-read"),
        ("cloudnative-postgres-ready", "postgres"),
    ]


_GKE_PLATFORM_AFFINITY = {
    "nodeSelector": {"rudder.pool": "platform"},
    "tolerations": [
        {"key": "rudder.pool", "operator": "Equal", "value": "platform", "effect": "NoSchedule"}
    ],
}


@pytest.mark.asyncio
async def test_gke_gcs_managed_postgres_render_snapshot() -> None:
    calls = await _render(_gke_settings())

    assert calls == [
        ("namespace", NAMESPACE),
        ("guardrails", NAMESPACE),
        ("workload-service-account", "rudder-workload"),
        # The CNPG ServiceAccount exists and is bound before the Cluster.
        (
            "apply ServiceAccount/postgres",
            {
                "namespace": NAMESPACE,
                "body": {
                    "metadata": {
                        "annotations": {"iam.gke.io/gcp-service-account": GKE_SERVICE_ACCOUNT},
                        "labels": _LABELS,
                        "name": "postgres",
                    }
                },
            },
        ),
        ("broker-binding", (NAMESPACE, "postgres")),
        (
            "apply NetworkPolicy/postgres-backup-egress",
            {
                "namespace": NAMESPACE,
                "body": {
                    "metadata": {"labels": _LABELS, "name": "postgres-backup-egress"},
                    "spec": {
                        "egress": [
                            {
                                "ports": [
                                    {"port": 53, "protocol": "TCP"},
                                    {"port": 53, "protocol": "UDP"},
                                ]
                            },
                            {
                                "ports": [
                                    {"port": 987, "protocol": "TCP"},
                                    {"port": 988, "protocol": "TCP"},
                                ],
                                "to": [{"ipBlock": {"cidr": "169.254.169.252/32"}}],
                            },
                            {"ports": [{"port": 443, "protocol": "TCP"}]},
                        ],
                        "podSelector": {"matchLabels": {"cnpg.io/cluster": "postgres"}},
                        "policyTypes": ["Egress"],
                    },
                },
            },
        ),
        ("apply Secret/postgres-app-user", _APP_USER_SECRET),
        (
            "create clusters",
            {
                "namespace": NAMESPACE,
                "body": {
                    "apiVersion": "postgresql.cnpg.io/v1",
                    "kind": "Cluster",
                    "metadata": {"name": "postgres", "labels": _LABELS},
                    "spec": {
                        "instances": 1,
                        "storage": {"size": "1024Mi"},
                        "bootstrap": _INITDB,
                        "env": [{"name": "GOOGLE_CLOUD_PROJECT", "value": "invytt-2483d"}],
                        "affinity": _GKE_PLATFORM_AFFINITY,
                        "backup": {
                            "retentionPolicy": "7d",
                            "barmanObjectStore": {
                                "destinationPath": (
                                    "gs://rudder-backups/rudder/rudder-shop-production/postgres"
                                ),
                                "googleCredentials": {"gkeEnvironment": True},
                                "wal": {"compression": "gzip"},
                            },
                        },
                        "serviceAccountTemplate": {
                            "metadata": {
                                "annotations": {
                                    "iam.gke.io/gcp-service-account": GKE_SERVICE_ACCOUNT
                                }
                            }
                        },
                    },
                },
            },
        ),
        ("scheduled-backup", "postgres-scheduled-backup"),
        ("service", "postgres"),
        ("service", "postgres-read"),
        ("cloudnative-postgres-ready", "postgres"),
    ]


@pytest.mark.asyncio
async def test_gke_before_backup_identity_is_ready_render_snapshot() -> None:
    calls = await _render(
        _gke_settings(
            kubernetes_backup_gcs_identity_ready=False,
            kubernetes_backup_identity_broker_url="",
        )
    )

    assert [name for name, _value in calls] == [
        "namespace",
        "guardrails",
        "workload-service-account",
        "apply Secret/postgres-app-user",
        "create clusters",
        "service",
        "service",
        "cloudnative-postgres-ready",
    ]
    cluster = dict(calls)["create clusters"]["body"]
    assert cluster["spec"] == {
        "instances": 1,
        "storage": {"size": "1024Mi"},
        "bootstrap": _INITDB,
        "affinity": _GKE_PLATFORM_AFFINITY,
    }


@pytest.mark.asyncio
async def test_gcs_backup_without_a_broker_fails_with_the_current_message() -> None:
    settings = _gke_settings()
    runtime = KubernetesRuntime(
        _RenderingApi(targets.runtime_settings_from(settings)),
        targets.runtime_settings_from(settings),
        backup_identity_broker=None,
    )

    with pytest.raises(
        RuntimeError,
        match=r"^GCS PostgreSQL backups require the environment backup identity broker\.$",
    ):
        await runtime.apply(
            _postgres_release(), project_id="project", environment_id="environment"
        )


def test_object_store_and_egress_helpers_snapshot() -> None:
    api = object.__new__(AsyncKubernetesApi)
    api.settings = targets.runtime_settings_from(_gke_settings())
    assert api.cloudnative_postgres_object_store("rudder-env", "restore") == {
        "destinationPath": "gs://rudder-backups/rudder/rudder-env/restore",
        "googleCredentials": {"gkeEnvironment": True},
        "wal": {"compression": "gzip"},
    }
    assert _serialise(api.cloudnative_postgres_backup_egress_rules()) == [
        {"ports": [{"port": 53, "protocol": "TCP"}, {"port": 53, "protocol": "UDP"}]},
        {
            "ports": [{"port": 987, "protocol": "TCP"}, {"port": 988, "protocol": "TCP"}],
            "to": [{"ipBlock": {"cidr": "169.254.169.252/32"}}],
        },
        {"ports": [{"port": 443, "protocol": "TCP"}]},
    ]

    api.settings = targets.runtime_settings_from(_kind_settings())
    assert api.cloudnative_postgres_object_store("rudder-env", "restore") == {
        "destinationPath": "s3://rudder-backups/rudder/rudder-env/restore",
        "endpointURL": "http://minio:9000",
        "s3Credentials": {
            "accessKeyId": {"name": "restore-backup-s3", "key": "ACCESS_KEY_ID"},
            "secretAccessKey": {"name": "restore-backup-s3", "key": "ACCESS_SECRET_KEY"},
            "region": {"name": "restore-backup-s3", "key": "REGION"},
        },
        "wal": {"compression": "gzip"},
    }
    assert _serialise(api.cloudnative_postgres_backup_egress_rules()) == [
        {"ports": [{"port": 9000, "protocol": "TCP"}]}
    ]


# ------------------------------------------------------------------ builds


def _build_request() -> BuildRequest:
    return BuildRequest(
        deployment_id=uuid4(),
        service_id=UUID("11111111-2222-3333-4444-555555555555"),
        source_repo="acme/shop",
        source_branch="main",
        commit_sha="a" * 40,
        dockerfile_path=None,
        container_port=3000,
        start_command=None,
    )


async def _fake_clone(_request, _sha, repo_dir, _store, _settings) -> None:
    repo_dir.mkdir(parents=True)
    (repo_dir / "package.json").write_text(
        '{"scripts":{"start":"node index.js"}}', encoding="utf-8"
    )
    (repo_dir / "index.js").write_text("console.log('ready')\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_gke_build_dispatch_snapshot(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    async def fake_cloud_build(*, image_tag: str, dockerfile_name: str, **_kwargs) -> str:
        called.append(f"cloud-build {image_tag} {dockerfile_name}")
        return "sha256:" + "b" * 64

    async def buildkit_must_not_run(*_args, **_kwargs):
        raise AssertionError("GKE must not use BuildKit")

    monkeypatch.setattr(builder, "_clone_at_sha", _fake_clone)
    monkeypatch.setattr(builder, "_cloud_build", fake_cloud_build)
    monkeypatch.setattr(builder, "_buildctl", buildkit_must_not_run)

    result = await builder.build_image(
        _build_request(), BuildLogStore(tmp_path / "logs"), _gke_settings()
    )

    repository = f"{GKE_REGISTRY}/11111111-2222-3333-4444-555555555555"
    assert called == [f"cloud-build {repository}:{'a' * 40} Dockerfile"]
    assert result.image_tag == f"{repository}@sha256:{'b' * 64}"
    assert result.commit_sha == "a" * 40


@pytest.mark.asyncio
async def test_gke_build_rejects_a_non_digest_cloud_build_result(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_cloud_build(**_kwargs) -> str:
        return "latest"

    monkeypatch.setattr(builder, "_clone_at_sha", _fake_clone)
    monkeypatch.setattr(builder, "_cloud_build", fake_cloud_build)

    with pytest.raises(builder.BuildFailed, match=r"^Unexpected build error: ValueError$"):
        await builder.build_image(
            _build_request(), BuildLogStore(tmp_path / "logs"), _gke_settings()
        )


@pytest.mark.asyncio
async def test_kind_build_dispatch_snapshot(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    streamed: list[tuple[list[str], object]] = []

    async def fake_stream(command, _request, _store, _settings, **kwargs) -> int:
        streamed.append((command, kwargs.get("env")))
        return 0

    async def cloud_build_must_not_run(**_kwargs):
        raise AssertionError("Kind must not use Cloud Build")

    monkeypatch.setattr(builder, "_clone_at_sha", _fake_clone)
    monkeypatch.setattr(builder, "_stream", fake_stream)
    monkeypatch.setattr(builder, "_cloud_build", cloud_build_must_not_run)

    result = await builder.build_image(
        _build_request(), BuildLogStore(tmp_path / "logs"), _kind_settings()
    )

    image_tag = f"kind-registry:5000/11111111-2222-3333-4444-555555555555:{'a' * 40}"
    assert result.image_tag == image_tag
    assert result.commit_sha == "a" * 40
    assert len(streamed) == 1
    command, env = streamed[0]
    assert env is None
    # Work directories are random; everything else is fixed.
    context = next(arg for arg in command if arg.startswith("context="))
    dockerfile = next(arg for arg in command if arg.startswith("dockerfile="))
    assert context.endswith("/repo") and dockerfile.endswith("/repo")
    assert command == [
        "buildctl",
        "--addr",
        "tcp://registry:1234",
        "build",
        "--frontend",
        "dockerfile.v0",
        "--local",
        context,
        "--local",
        dockerfile,
        "--opt",
        "filename=Dockerfile",
        "--opt",
        "build-arg:PORT=3000",
        "--output",
        f"type=image,name={image_tag},push=true,registry.insecure=true",
        "--progress",
        "plain",
    ]


# -------------------------------------------------------------- accounting


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'characterisation.db'}")
    SQLModel.metadata.create_all(engine)
    return engine


def test_kind_accounting_anchor_is_the_healthy_agent_node(engine) -> None:
    with Session(engine) as session:
        session.add(Node(hostname="b-node", ip_address="10.0.0.2", status=NodeStatus.HEALTHY))
        session.add(Node(hostname="a-node", ip_address="10.0.0.1", status=NodeStatus.HEALTHY))
        session.commit()

        anchor = deploy._kubernetes_accounting_anchor(session, _kind_settings())

        assert anchor is not None
        assert anchor.hostname == "a-node"
        assert session.exec(select(Node).where(Node.hostname == "gke-runtime")).first() is None


def test_kind_accounting_anchor_without_an_agent_is_none(engine) -> None:
    with Session(engine) as session:
        assert deploy._kubernetes_accounting_anchor(session, _kind_settings()) is None


def test_gke_accounting_anchor_creates_then_reuses_the_virtual_node(engine) -> None:
    with Session(engine) as session:
        created = deploy._kubernetes_accounting_anchor(session, _gke_settings())
        reused = deploy._kubernetes_accounting_anchor(session, _gke_settings())

        assert created is not None and reused is not None
        assert created.id == reused.id
        assert created.hostname == "gke-runtime"
        assert created.ip_address == "0.0.0.0"
        assert created.status is NodeStatus.HEALTHY
        assert created.reported_state == {"runtime": "kubernetes", "accounting_only": True}
        assert len(session.exec(select(Node)).all()) == 1


# ---------------------------------------------------------------- rollback


@pytest.mark.asyncio
async def test_gke_rollback_rejects_a_tag_reference_with_the_current_message(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def route_must_not_move(*_args, **_kwargs):
        raise AssertionError("a rejected image must not move the stable route")

    monkeypatch.setattr(rollbacks, "_restore_kubernetes_public_route", route_must_not_move)
    with Session(engine) as session:
        source = Deployment(
            service_id=uuid4(),
            status=DeploymentStatus.SUPERSEDED,
            image_tag=f"{GKE_REGISTRY}/app:old",
        )
        session.add(source)
        session.commit()
        session.add(
            Instance(
                deployment_id=source.id,
                node_id=uuid4(),
                container_id="old-healthy",
                status=InstanceStatus.HEALTHY,
            )
        )
        session.commit()

        with pytest.raises(
            ValueError,
            match=r"^GKE releases require an Artifact Registry immutable digest reference\.$",
        ):
            await rollbacks.restore_immutable_deployment(
                session, deployment_id=source.id, settings=_gke_settings()
            )
        session.refresh(source)
        assert source.status is DeploymentStatus.SUPERSEDED

"""Tests for the narrow GKE Workload Identity backup broker."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from rudder_cp.backup_broker import create_backup_identity_broker_app
from rudder_cp.runtime.backup_identity import (
    GkeBackupIdentityBroker,
    HttpBackupIdentityBroker,
    MetadataGoogleIamPolicyApi,
)


class FakeGoogleIam:
    def __init__(self, policy: dict[str, object]) -> None:
        self.policy = policy
        self.updated: list[tuple[str, dict[str, object]]] = []

    async def get_policy(self, service_account: str) -> dict[str, object]:
        assert service_account == "rudder-backup@example.iam.gserviceaccount.com"
        return self.policy

    async def set_policy(self, service_account: str, policy: dict[str, object]) -> None:
        self.updated.append((service_account, policy))


@pytest.mark.asyncio
async def test_metadata_iam_client_uses_a_short_lived_workload_token() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "metadata.google.internal":
            assert request.headers["Metadata-Flavor"] == "Google"
            return httpx.Response(200, json={"access_token": "short-lived"})
        assert request.headers["Authorization"] == "Bearer short-lived"
        if request.url.path.endswith(":getIamPolicy"):
            return httpx.Response(200, json={"etag": "opaque", "bindings": []})
        assert request.url.path.endswith(":setIamPolicy")
        assert json.loads(request.content) == {"policy": {"etag": "opaque", "bindings": []}}
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        iam = MetadataGoogleIamPolicyApi(http=client)
        policy = await iam.get_policy("rudder-backup@example.iam.gserviceaccount.com")
        await iam.set_policy("rudder-backup@example.iam.gserviceaccount.com", policy)

    assert [request.url.host for request in requests] == [
        "metadata.google.internal",
        "iam.googleapis.com",
        "metadata.google.internal",
        "iam.googleapis.com",
    ]


@pytest.mark.asyncio
async def test_broker_binds_only_the_generated_environment_postgres_account() -> None:
    iam = FakeGoogleIam({"version": 1, "bindings": []})
    broker = GkeBackupIdentityBroker(
        project_id="example",
        backup_service_account="rudder-backup@example.iam.gserviceaccount.com",
        iam=iam,
    )

    await broker.ensure_cnpg_binding(
        namespace="rudder-shop-production", service_account_name="postgres"
    )

    assert iam.updated == [
        (
            "rudder-backup@example.iam.gserviceaccount.com",
            {
                "version": 1,
                "bindings": [
                    {
                        "role": "roles/iam.workloadIdentityUser",
                        "members": [
                            "serviceAccount:example.svc.id.goog["
                            "rudder-shop-production/postgres]"
                        ],
                    }
                ],
            },
        )
    ]


@pytest.mark.asyncio
async def test_broker_is_idempotent_for_the_same_environment_postgres_account() -> None:
    iam = FakeGoogleIam(
        {
            "etag": "opaque",
            "bindings": [
                {
                    "role": "roles/iam.workloadIdentityUser",
                    "members": [
                        "serviceAccount:example.svc.id.goog["
                        "rudder-shop-production/postgres]"
                    ],
                }
            ],
        }
    )
    broker = GkeBackupIdentityBroker(
        project_id="example",
        backup_service_account="rudder-backup@example.iam.gserviceaccount.com",
        iam=iam,
    )

    await broker.ensure_cnpg_binding(
        namespace="rudder-shop-production", service_account_name="postgres"
    )

    assert iam.updated == []


@pytest.mark.asyncio
async def test_broker_rejects_non_rudder_or_invalid_service_accounts() -> None:
    iam = FakeGoogleIam({"bindings": []})
    broker = GkeBackupIdentityBroker(
        project_id="example",
        backup_service_account="rudder-backup@example.iam.gserviceaccount.com",
        iam=iam,
    )

    with pytest.raises(ValueError, match="Rudder environment namespace"):
        await broker.ensure_cnpg_binding(namespace="default", service_account_name="postgres")
    with pytest.raises(ValueError, match="generated PostgreSQL ServiceAccount"):
        await broker.ensure_cnpg_binding(
        namespace="rudder-shop-production", service_account_name="not/a-service-account"
    )


@pytest.mark.asyncio
async def test_control_plane_client_calls_only_the_private_broker_endpoint() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "bound"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        broker = HttpBackupIdentityBroker(
            base_url="http://rudder-backup-identity-broker.rudder-system",
            http=client,
        )
        await broker.ensure_cnpg_binding(
            namespace="rudder-shop-production", service_account_name="postgres"
        )

    assert len(requests) == 1
    assert str(requests[0].url) == (
        "http://rudder-backup-identity-broker.rudder-system/"
        "internal/backup-identities/cloudnativepg"
    )
    assert json.loads(requests[0].content) == {
        "namespace": "rudder-shop-production",
        "service_account_name": "postgres",
    }


def test_private_broker_rejects_a_non_environment_service_account() -> None:
    iam = FakeGoogleIam({"bindings": []})
    app = create_backup_identity_broker_app(
        project_id="example",
        backup_service_account="rudder-backup@example.iam.gserviceaccount.com",
        iam_factory=lambda: iam,
    )

    with TestClient(app) as client:
        response = client.post(
            "/internal/backup-identities/cloudnativepg",
            json={"namespace": "default", "service_account_name": "postgres"},
        )

    assert response.status_code == 422
    assert iam.updated == []


def test_private_broker_has_no_public_docs_surface() -> None:
    app = create_backup_identity_broker_app(
        project_id="example",
        backup_service_account="rudder-backup@example.iam.gserviceaccount.com",
        iam_factory=lambda: FakeGoogleIam({"bindings": []}),
    )

    with TestClient(app) as client:
        assert client.get("/docs").status_code == 404


# ---- unbinding on environment deletion ---------------------------------------

BACKUP_GSA = "rudder-backup@example.iam.gserviceaccount.com"


def _member(namespace: str, account: str = "postgres", project: str = "example") -> str:
    return f"serviceAccount:{project}.svc.id.goog[{namespace}/{account}]"


class StatefulGoogleIam(FakeGoogleIam):
    """Keeps the written policy, so a second call sees the first one's result."""

    def __init__(self, policy: dict[str, object], *, conflicts: int = 0) -> None:
        super().__init__(policy)
        self.conflicts = conflicts

    async def set_policy(self, service_account: str, policy: dict[str, object]) -> None:
        if self.conflicts:
            self.conflicts -= 1
            request = httpx.Request("POST", "https://iam.googleapis.com/x:setIamPolicy")
            raise httpx.HTTPStatusError(
                "etag mismatch", request=request, response=httpx.Response(409, request=request)
            )
        await super().set_policy(service_account, policy)
        self.policy = policy


def _gke_broker(iam: FakeGoogleIam) -> GkeBackupIdentityBroker:
    return GkeBackupIdentityBroker(
        project_id="example", backup_service_account=BACKUP_GSA, iam=iam
    )


@pytest.mark.asyncio
async def test_gke_unbind_removes_only_the_deleted_namespaces_members() -> None:
    iam = StatefulGoogleIam(
        {
            "version": 1,
            "etag": "opaque",
            "bindings": [
                {
                    "role": "roles/iam.workloadIdentityUser",
                    "members": [
                        _member("rudder-shop-production"),
                        _member("rudder-shop-production", "orders-db"),
                        _member("rudder-shop-production-2"),  # same prefix, other env
                        _member("rudder-shop-production", project="other"),  # other pool
                    ],
                },
                {"role": "roles/iam.serviceAccountTokenCreator", "members": ["user:x@example.com"]},
            ],
        }
    )

    removed = await _gke_broker(iam).remove_cnpg_bindings(namespace="rudder-shop-production")

    assert removed == 2
    assert iam.updated == [
        (
            BACKUP_GSA,
            {
                "version": 1,
                "etag": "opaque",
                "bindings": [
                    {
                        "role": "roles/iam.workloadIdentityUser",
                        "members": [
                            _member("rudder-shop-production-2"),
                            _member("rudder-shop-production", project="other"),
                        ],
                    },
                    {
                        "role": "roles/iam.serviceAccountTokenCreator",
                        "members": ["user:x@example.com"],
                    },
                ],
            },
        )
    ]


@pytest.mark.asyncio
async def test_gke_unbind_of_one_account_drops_an_emptied_binding() -> None:
    iam = StatefulGoogleIam(
        {
            "bindings": [
                {
                    "role": "roles/iam.workloadIdentityUser",
                    "members": [_member("rudder-shop-production")],
                }
            ]
        }
    )

    removed = await _gke_broker(iam).remove_cnpg_bindings(
        namespace="rudder-shop-production", service_account_name="postgres"
    )

    assert removed == 1
    assert iam.updated == [(BACKUP_GSA, {"bindings": []})]


@pytest.mark.asyncio
async def test_gke_unbind_is_idempotent_and_writes_nothing_when_nothing_matches() -> None:
    iam = StatefulGoogleIam(
        {
            "bindings": [
                {
                    "role": "roles/iam.workloadIdentityUser",
                    "members": [_member("rudder-shop-production"), _member("rudder-other")],
                }
            ]
        }
    )
    broker = _gke_broker(iam)

    assert await broker.remove_cnpg_bindings(namespace="rudder-shop-production") == 1
    assert await broker.remove_cnpg_bindings(namespace="rudder-shop-production") == 0
    assert len(iam.updated) == 1


@pytest.mark.asyncio
async def test_gke_unbind_rereads_the_policy_after_a_concurrent_write() -> None:
    iam = StatefulGoogleIam(
        {
            "bindings": [
                {
                    "role": "roles/iam.workloadIdentityUser",
                    "members": [_member("rudder-shop-production")],
                }
            ]
        },
        conflicts=1,
    )
    assert await _gke_broker(iam).remove_cnpg_bindings(namespace="rudder-shop-production") == 1
    assert iam.updated == [(BACKUP_GSA, {"bindings": []})]


class _NoIam:
    async def get_policy(self, service_account: str) -> dict[str, object]:
        raise AssertionError("no IAM call for a rejected request")

    async def set_policy(self, service_account: str, policy: dict[str, object]) -> None:
        raise AssertionError("no IAM call for a rejected request")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "account", "message"),
    [
        ("default", None, "Rudder environment namespace"),
        ("rudder-Shop", None, "Rudder environment namespace"),
        ("rudder-shop", "not/a-service-account", "generated PostgreSQL ServiceAccount"),
    ],
)
async def test_gke_unbind_guards_run_before_any_iam_call(
    namespace: str, account: str | None, message: str
) -> None:
    broker = GkeBackupIdentityBroker(
        project_id="example", backup_service_account=BACKUP_GSA, iam=_NoIam()
    )
    with pytest.raises(ValueError, match=message):
        await broker.remove_cnpg_bindings(namespace=namespace, service_account_name=account)


@pytest.mark.asyncio
async def test_control_plane_client_unbinds_through_the_private_delete_route() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "unbound", "removed": 2})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        broker = HttpBackupIdentityBroker(
            base_url="http://rudder-backup-identity-broker.rudder-system/", http=client
        )
        everything = await broker.remove_cnpg_bindings(namespace="rudder-shop-production")
        one = await broker.remove_cnpg_bindings(
            namespace="rudder-shop-production", service_account_name="postgres"
        )

    assert (everything, one) == (2, 2)
    assert [request.method for request in requests] == ["DELETE", "DELETE"]
    assert str(requests[0].url) == (
        "http://rudder-backup-identity-broker.rudder-system/"
        "internal/backup-identities/cloudnativepg/rudder-shop-production"
    )
    assert dict(requests[1].url.params) == {"service_account_name": "postgres"}


@pytest.mark.asyncio
async def test_control_plane_client_reports_a_failed_unbind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "backup identity broker is not configured"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        broker = HttpBackupIdentityBroker(base_url="http://broker", http=client)
        with pytest.raises(RuntimeError, match="could not unbind"):
            await broker.remove_cnpg_bindings(namespace="rudder-shop-production")


@pytest.mark.asyncio
async def test_control_plane_client_validates_before_calling_the_broker() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request for a rejected namespace")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        broker = HttpBackupIdentityBroker(base_url="http://broker", http=client)
        with pytest.raises(ValueError, match="Rudder environment namespace"):
            await broker.remove_cnpg_bindings(namespace="kube-system")


def _gke_app(iam: FakeGoogleIam):
    return create_backup_identity_broker_app(
        project_id="example", backup_service_account=BACKUP_GSA, iam_factory=lambda: iam
    )


def test_private_broker_unbinds_idempotently_on_gke() -> None:
    iam = StatefulGoogleIam(
        {
            "bindings": [
                {
                    "role": "roles/iam.workloadIdentityUser",
                    "members": [_member("rudder-shop-production"), _member("rudder-other")],
                }
            ]
        }
    )
    with TestClient(_gke_app(iam)) as client:
        first = client.delete("/internal/backup-identities/cloudnativepg/rudder-shop-production")
        again = client.delete("/internal/backup-identities/cloudnativepg/rudder-shop-production")

    assert first.status_code == 200
    assert first.json() == {"status": "unbound", "removed": 1}
    assert again.json() == {"status": "unbound", "removed": 0}
    assert len(iam.updated) == 1


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/internal/backup-identities/cloudnativepg/default", None),
        ("/internal/backup-identities/cloudnativepg/kube-system", None),
        ("/internal/backup-identities/cloudnativepg/rudder-Shop", None),
        (
            "/internal/backup-identities/cloudnativepg/rudder-shop-production",
            {"service_account_name": "Postgres_1"},
        ),
    ],
)
def test_private_broker_unbind_applies_the_bind_guards(
    path: str, params: dict[str, str] | None
) -> None:
    def no_iam() -> FakeGoogleIam:
        raise AssertionError("the guards run before the broker is built")

    app = create_backup_identity_broker_app(
        project_id="example", backup_service_account=BACKUP_GSA, iam_factory=no_iam
    )
    with TestClient(app) as client:
        response = client.delete(path, params=params)

    assert response.status_code == 422


def test_private_broker_unbind_answers_503_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("RUDDER_KUBERNETES_TARGET", raising=False)
    monkeypatch.delenv("RUDDER_GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT", raising=False)
    app = create_backup_identity_broker_app(iam_factory=lambda: FakeGoogleIam({}))
    with TestClient(app) as client:
        response = client.delete(
            "/internal/backup-identities/cloudnativepg/rudder-shop-production"
        )
    assert response.status_code == 503


def test_private_broker_exposes_only_the_internal_routes() -> None:
    app = _gke_app(FakeGoogleIam({"bindings": []}))
    routes = {
        (method, route.path)
        for route in app.routes
        for method in getattr(route, "methods", None) or ()
        if route.path.startswith("/internal") or route.path == "/healthz"
    }
    assert routes == {
        ("GET", "/healthz"),
        ("POST", "/internal/backup-identities/cloudnativepg"),
        ("DELETE", "/internal/backup-identities/cloudnativepg/{namespace}"),
    }

"""The AKS backup identity broker against a mocked ARM API."""

from __future__ import annotations

import hashlib
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from rudder_cp.backup_broker import create_backup_identity_broker_app
from rudder_cp.runtime.providers import aks, azure_api, broker_for_target

SUBSCRIPTION = "00000000-0000-0000-0000-00000000dddd"
ISSUER = "https://centralindia.oic.prod-aks.azure.com/tenant/cluster/"
OLD_ISSUER = "https://centralindia.oic.prod-aks.azure.com/tenant/old-cluster/"
ARM_TOKEN = "fake-arm-access-token"  # gitleaks:allow
IDENTITY = azure_api.UserAssignedIdentity(
    subscription_id=SUBSCRIPTION, resource_group="rudder-production", name="rudder-backup"
)
BASE_PATH = (
    f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rudder-production/providers/"
    "Microsoft.ManagedIdentity/userAssignedIdentities/rudder-backup/federatedIdentityCredentials"
)


def _name(namespace: str, account: str = "postgres") -> str:
    return "rudder-" + hashlib.sha256(f"{namespace}/{account}".encode()).hexdigest()[:16]


def _fic(namespace: str, account: str = "postgres", *, issuer: str = ISSUER, name: str = ""):
    return {
        "name": name or _name(namespace, account),
        "properties": {
            "issuer": issuer,
            "subject": f"system:serviceaccount:{namespace}:{account}",
            "audiences": ["api://AzureADTokenExchange"],
        },
    }


class FakeArm:
    """A stateful federatedIdentityCredentials collection."""

    def __init__(self, items: list[dict] | None = None, *, page_size: int = 100) -> None:
        self.items = {item["name"]: item for item in items or []}
        self.page_size = page_size
        self.requests: list[httpx.Request] = []
        self.put_failures: list[int] = []
        self.delete_failures: list[int] = []
        self.delete_status: int | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "management.azure.com"
        assert request.headers["authorization"] == f"Bearer {ARM_TOKEN}"
        assert request.url.params["api-version"] == "2023-01-31"
        path = request.url.path
        if request.method == "GET" and path == BASE_PATH:
            start = int(request.url.params.get("$skiptoken", "0"))
            items = list(self.items.values())
            page = items[start : start + self.page_size]
            body: dict = {"value": page}
            if start + self.page_size < len(items):
                body["nextLink"] = (
                    f"https://management.azure.com{BASE_PATH}"
                    f"?api-version=2023-01-31&$skiptoken={start + self.page_size}"
                )
            return httpx.Response(200, json=body)
        assert path.startswith(BASE_PATH + "/")
        name = path.removeprefix(BASE_PATH + "/")
        if request.method == "PUT":
            if self.put_failures:
                status = self.put_failures.pop(0)
                return httpx.Response(status, json={"error": {"code": "Conflict", "message": "x"}})
            if name not in self.items and len(self.items) >= 20:
                return httpx.Response(400, json={"error": {"code": "TooMany", "message": "cap"}})
            created = name not in self.items
            self.items[name] = {"name": name, **json.loads(request.content)}
            return httpx.Response(201 if created else 200, json=self.items[name])
        if request.method == "DELETE":
            if self.delete_failures:
                status = self.delete_failures.pop(0)
                return httpx.Response(status, json={"error": {"code": "Conflict", "message": "x"}})
            if self.delete_status is not None:
                return httpx.Response(
                    self.delete_status, json={"error": {"code": "AuthorizationFailed"}}
                )
            return httpx.Response(200 if self.items.pop(name, None) else 204)
        return httpx.Response(405)

    def methods(self) -> list[str]:
        return [request.method for request in self.requests]


class FakeNamespaces:
    def __init__(self, alive: set[str], *, forbidden: bool = False) -> None:
        self.alive = alive
        self.forbidden = forbidden
        self.asked: list[str] = []

    async def namespace_exists(self, name: str) -> bool:
        self.asked.append(name)
        if self.forbidden:
            raise aks.NamespaceLookupForbiddenError("forbidden")
        return name in self.alive


async def _token(_http: httpx.AsyncClient) -> str:
    return ARM_TOKEN


async def _bind(
    arm: FakeArm,
    namespaces: FakeNamespaces | None = None,
    *,
    namespace: str = "rudder-shop-production",
    sleeps: list[float] | None = None,
) -> None:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(arm.handle)) as http:
        broker = aks.AksBackupIdentityBroker(
            identity=IDENTITY,
            oidc_issuer_url=ISSUER,
            http=http,
            namespaces=namespaces or FakeNamespaces(set()),
            token_provider=_token,
            sleep=sleep,
        )
        await broker.ensure_cnpg_binding(namespace=namespace, service_account_name="postgres")


def test_fic_name_is_deterministic() -> None:
    assert aks.federated_credential_name("rudder-a", "postgres") == _name("rudder-a")
    assert len(_name("rudder-a")) == len("rudder-") + 16


@pytest.mark.asyncio
async def test_put_body_trusts_exactly_one_service_account() -> None:
    arm = FakeArm()
    await _bind(arm)

    assert arm.methods() == ["GET", "PUT"]
    put = arm.requests[1]
    assert put.url.path == f"{BASE_PATH}/{_name('rudder-shop-production')}"
    assert json.loads(put.content) == {
        "properties": {
            "issuer": ISSUER,
            "subject": "system:serviceaccount:rudder-shop-production:postgres",
            "audiences": ["api://AzureADTokenExchange"],
        }
    }


@pytest.mark.asyncio
async def test_an_existing_subject_is_idempotent() -> None:
    arm = FakeArm([_fic("rudder-shop-production")])
    await _bind(arm)
    assert arm.methods() == ["GET"]


@pytest.mark.asyncio
async def test_an_operator_made_credential_for_the_subject_is_respected() -> None:
    arm = FakeArm([_fic("rudder-shop-production", name="hand-made")])
    await _bind(arm)
    assert arm.methods() == ["GET"]


@pytest.mark.asyncio
async def test_an_operator_made_credential_with_a_wrong_audience_is_never_overwritten() -> None:
    item = _fic("rudder-shop-production", name="hand-made")
    item["properties"]["audiences"] = ["api://something-else"]
    arm = FakeArm([item])
    with pytest.raises(RuntimeError, match="unexpected audience"):
        await _bind(arm)
    assert arm.methods() == ["GET"]


@pytest.mark.asyncio
async def test_a_new_cluster_issuer_updates_rudders_own_credential_in_place() -> None:
    arm = FakeArm(
        [_fic("rudder-shop-production", issuer=OLD_ISSUER)]
        + [_fic(f"rudder-env-{index}") for index in range(19)]
    )
    await _bind(arm)  # 20 FICs already, but this is an update, not a 21st
    assert arm.methods() == ["GET", "PUT"]
    assert arm.items[_name("rudder-shop-production")]["properties"]["issuer"] == ISSUER


@pytest.mark.asyncio
async def test_listing_follows_next_link() -> None:
    arm = FakeArm(
        [_fic(f"rudder-env-{index}") for index in range(5)] + [_fic("rudder-shop-production")],
        page_size=2,
    )
    await _bind(arm)
    assert arm.methods() == ["GET", "GET", "GET"]


@pytest.mark.asyncio
async def test_a_next_link_outside_arm_is_refused() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "management.azure.com"
        return httpx.Response(200, json={"value": [], "nextLink": "https://evil.example/x"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(azure_api.AzureApiError, match="outside Azure Resource Manager"):
            await azure_api.list_federated_credentials(IDENTITY, access_token=ARM_TOKEN, http=http)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [409, 429])
async def test_concurrent_write_conflicts_and_throttling_are_retried(status: int) -> None:
    arm = FakeArm()
    arm.put_failures = [status, status]
    sleeps: list[float] = []
    await _bind(arm, sleeps=sleeps)
    assert arm.methods() == ["GET", "PUT", "GET", "PUT", "GET", "PUT"]
    assert sleeps == [1.0, 2.0]
    assert _name("rudder-shop-production") in arm.items


@pytest.mark.asyncio
async def test_retries_are_bounded() -> None:
    arm = FakeArm()
    arm.put_failures = [409] * 10
    with pytest.raises(azure_api.AzureApiError) as excinfo:
        await _bind(arm, sleeps=[])
    assert excinfo.value.status_code == 409
    assert arm.methods().count("PUT") == 4
    assert ARM_TOKEN not in str(excinfo.value)


@pytest.mark.asyncio
async def test_other_arm_errors_are_not_retried() -> None:
    arm = FakeArm()
    arm.put_failures = [403]
    with pytest.raises(azure_api.AzureApiError, match="HTTP 403"):
        await _bind(arm, sleeps=[])
    assert arm.methods() == ["GET", "PUT"]


# ---- the 20-FIC ceiling ------------------------------------------------------


def _full(*, stale: int = 0) -> tuple[list[dict], set[str]]:
    """20 Rudder FICs; the first ``stale`` belong to deleted namespaces."""
    return [_fic(f"rudder-env-{index}") for index in range(20)], {
        f"rudder-env-{index}" for index in range(stale, 20)
    }


@pytest.mark.asyncio
async def test_at_the_limit_a_deleted_environments_credential_is_reclaimed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    items, alive = _full(stale=2)
    arm = FakeArm(items)
    namespaces = FakeNamespaces(alive)

    with caplog.at_level(logging.INFO, logger=aks.__name__):
        await _bind(arm, namespaces)

    assert arm.methods() == ["GET", "DELETE", "PUT"]
    deleted = arm.requests[1].url.path.removeprefix(BASE_PATH + "/")
    assert deleted in {_name("rudder-env-0"), _name("rudder-env-1")}
    assert len(arm.items) == 20
    assert _name("rudder-shop-production") in arm.items
    assert "reclaimed federated credential" in caplog.text
    assert "20 of 20" in caplog.text  # the early warning


@pytest.mark.asyncio
async def test_at_the_limit_with_only_live_environments_it_fails_closed() -> None:
    items, alive = _full(stale=0)
    arm = FakeArm(items)
    with pytest.raises(aks.BackupIdentityCapacityError) as excinfo:
        await _bind(arm, FakeNamespaces(alive))

    message = str(excinfo.value)
    assert message.startswith(
        "Azure backup identity capacity reached (20 federated credentials per managed identity)."
    )
    assert "rudder-backup" in message
    assert "docs/aks-operations.md" in message
    assert isinstance(excinfo.value, RuntimeError)
    assert arm.methods() == ["GET"]
    assert len(arm.items) == 20


@pytest.mark.asyncio
async def test_foreign_and_other_cluster_credentials_are_never_reclaimed() -> None:
    items = [_fic(f"rudder-env-{index}") for index in range(16)] + [
        _fic("rudder-gone-a", name="hand-made"),  # not Rudder's name
        _fic("rudder-gone-b", issuer=OLD_ISSUER),  # another cluster
        _fic("kube-system", account="default"),  # not an environment
        {
            "name": "rudder-runtime",
            "properties": {"issuer": ISSUER, "subject": "x", "audiences": []},
        },
    ]
    arm = FakeArm(items)
    namespaces = FakeNamespaces({f"rudder-env-{index}" for index in range(16)})
    with pytest.raises(aks.BackupIdentityCapacityError, match="live environment"):
        await _bind(arm, namespaces)
    assert "DELETE" not in arm.methods()
    assert set(namespaces.asked) <= {f"rudder-env-{index}" for index in range(16)}


@pytest.mark.asyncio
async def test_without_namespace_read_access_it_fails_closed_with_the_fix() -> None:
    items, alive = _full(stale=3)
    arm = FakeArm(items)
    with pytest.raises(aks.BackupIdentityCapacityError, match="needs get on namespaces"):
        await _bind(arm, FakeNamespaces(alive, forbidden=True))
    assert "DELETE" not in arm.methods()


@pytest.mark.asyncio
async def test_without_the_delete_permission_it_fails_closed_with_the_fix() -> None:
    items, alive = _full(stale=3)
    arm = FakeArm(items)
    arm.delete_status = 403
    with pytest.raises(aks.BackupIdentityCapacityError) as excinfo:
        await _bind(arm, FakeNamespaces(alive))
    assert (
        "Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials/delete"
        in str(excinfo.value)
    )
    assert arm.methods() == ["GET", "DELETE"]
    assert len(arm.items) == 20


@pytest.mark.asyncio
async def test_below_the_limit_nothing_is_deleted_or_looked_up() -> None:
    arm = FakeArm([_fic(f"rudder-env-{index}") for index in range(19)])
    namespaces = FakeNamespaces(set())  # every namespace "gone"
    await _bind(arm, namespaces)
    assert arm.methods() == ["GET", "PUT"]
    assert namespaces.asked == []


@pytest.mark.asyncio
async def test_a_credential_already_deleted_by_the_other_replica_counts_as_deleted() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        await azure_api.delete_federated_credential(
            IDENTITY, "rudder-0123456789abcdef", access_token=ARM_TOKEN, http=http
        )


# ---- unbinding on environment deletion ---------------------------------------


def _broker(http: httpx.AsyncClient, *, sleeps: list[float] | None = None):
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return aks.AksBackupIdentityBroker(
        identity=IDENTITY,
        oidc_issuer_url=ISSUER,
        http=http,
        namespaces=FakeNamespaces(set()),
        token_provider=_token,
        sleep=sleep,
    )


async def _unbind(
    arm: FakeArm,
    *,
    namespace: str = "rudder-shop-production",
    account: str | None = None,
    sleeps: list[float] | None = None,
) -> int:
    async with httpx.AsyncClient(transport=httpx.MockTransport(arm.handle)) as http:
        return await _broker(http, sleeps=sleeps).remove_cnpg_bindings(
            namespace=namespace, service_account_name=account
        )


def _deleted(arm: FakeArm) -> list[str]:
    return [
        request.url.path.removeprefix(BASE_PATH + "/")
        for request in arm.requests
        if request.method == "DELETE"
    ]


@pytest.mark.asyncio
async def test_unbind_deletes_only_rudders_credentials_for_the_namespace() -> None:
    arm = FakeArm(
        [
            _fic("rudder-shop-production"),
            _fic("rudder-shop-production", account="orders-db"),
            _fic("rudder-shop-production-2"),  # another environment, same prefix
            _fic("rudder-shop-production", account="app", name="hand-made"),  # not Rudder's
            _fic("rudder-shop-production", account="old", issuer=OLD_ISSUER),  # other cluster
        ]
    )

    removed = await _unbind(arm)

    assert removed == 2
    assert sorted(_deleted(arm)) == sorted(
        [_name("rudder-shop-production"), _name("rudder-shop-production", "orders-db")]
    )
    assert sorted(arm.items) == sorted(
        [
            _name("rudder-shop-production-2"),
            "hand-made",
            _name("rudder-shop-production", "old"),
        ]
    )


@pytest.mark.asyncio
async def test_unbind_of_one_service_account_deletes_only_its_credential() -> None:
    arm = FakeArm(
        [_fic("rudder-shop-production"), _fic("rudder-shop-production", account="orders-db")]
    )
    removed = await _unbind(arm, account="orders-db")
    assert removed == 1
    assert _deleted(arm) == [_name("rudder-shop-production", "orders-db")]


@pytest.mark.asyncio
async def test_unbind_is_idempotent() -> None:
    arm = FakeArm([_fic("rudder-shop-production")])
    assert await _unbind(arm) == 1
    assert await _unbind(arm) == 0
    assert arm.methods() == ["GET", "DELETE", "GET"]


@pytest.mark.asyncio
async def test_unbind_counts_a_credential_already_gone_as_deleted() -> None:
    arm = FakeArm([_fic("rudder-shop-production")])
    arm.delete_status = 404
    assert await _unbind(arm) == 1
    assert arm.methods() == ["GET", "DELETE"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [409, 429])
async def test_unbind_retries_conflicts_and_throttling(status: int) -> None:
    arm = FakeArm([_fic("rudder-shop-production")])
    arm.delete_failures = [status, status]
    sleeps: list[float] = []
    assert await _unbind(arm, sleeps=sleeps) == 1
    assert sleeps == [1.0, 2.0]
    assert arm.items == {}


@pytest.mark.asyncio
async def test_unbind_without_the_delete_permission_names_the_fix() -> None:
    arm = FakeArm([_fic("rudder-shop-production")])
    arm.delete_status = 403
    with pytest.raises(RuntimeError, match="federatedIdentityCredentials/delete"):
        await _unbind(arm, sleeps=[])
    assert arm.methods() == ["GET", "DELETE"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "account"),
    [
        ("kube-system", None),
        ("default", None),
        ("rudder-Shop", None),
        ("rudder-shop", "postgres:evil"),
    ],
)
async def test_unbind_guards_run_before_any_azure_call(
    namespace: str, account: str | None
) -> None:
    broker = aks.AksBackupIdentityBroker(
        identity=IDENTITY,
        oidc_issuer_url=ISSUER,
        namespaces=FakeNamespaces(set()),
        token_provider=lambda _http: pytest.fail("no Azure call for a rejected request"),
    )
    with pytest.raises(ValueError, match="backup identity requires"):
        await broker.remove_cnpg_bindings(namespace=namespace, service_account_name=account)


# ---- guards and wiring -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "account"),
    [
        ("kube-system", "postgres"),
        ("default", "postgres"),
        ("rudder-shop", "Postgres"),
        ("rudder-shop", "postgres:evil"),
        ("rudder-shop:x", "postgres"),
        ("rudder-Shop", "postgres"),
    ],
)
async def test_namespace_and_service_account_guards(namespace: str, account: str) -> None:
    broker = aks.AksBackupIdentityBroker(
        identity=IDENTITY,
        oidc_issuer_url=ISSUER,
        namespaces=FakeNamespaces(set()),
        token_provider=lambda _http: pytest.fail("no Azure call for a rejected request"),
    )
    with pytest.raises(ValueError, match="backup identity requires"):
        await broker.ensure_cnpg_binding(namespace=namespace, service_account_name=account)


BROKER_ENV = {
    "RUDDER_AZURE_SUBSCRIPTION_ID": SUBSCRIPTION,
    "RUDDER_AZURE_RESOURCE_GROUP": "rudder-production",
    "RUDDER_AZURE_BACKUP_IDENTITY_NAME": "rudder-backup",
    "RUDDER_AZURE_AKS_OIDC_ISSUER_URL": ISSUER,
}


def test_broker_factory_reads_its_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in BROKER_ENV.items():
        monkeypatch.setenv(name, value)

    broker = broker_for_target("aks", project_id="", backup_service_account="", iam_factory=object)

    assert isinstance(broker, aks.AksBackupIdentityBroker)
    assert broker.identity == IDENTITY
    assert broker.oidc_issuer_url == ISSUER
    assert isinstance(broker.namespaces, aks.InClusterNamespaceLookup)


@pytest.mark.parametrize("missing", sorted(BROKER_ENV))
def test_broker_factory_names_each_missing_variable(missing: str) -> None:
    environ = {name: value for name, value in BROKER_ENV.items() if name != missing}
    with pytest.raises(ValueError, match=missing):
        aks.broker_from_environment(environ)


def test_broker_factory_requires_an_https_issuer() -> None:
    with pytest.raises(ValueError, match="https OIDC issuer"):
        aks.broker_from_environment(
            {**BROKER_ENV, "RUDDER_AZURE_AKS_OIDC_ISSUER_URL": "http://issuer"}
        )


def test_broker_app_answers_503_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUDDER_KUBERNETES_TARGET", "aks")
    for name in BROKER_ENV:
        monkeypatch.delenv(name, raising=False)
    app = create_backup_identity_broker_app(
        iam_factory=lambda: pytest.fail("no GKE IAM client on AKS")
    )
    with TestClient(app) as client:
        response = client.post(
            "/internal/backup-identities/cloudnativepg",
            json={"namespace": "rudder-shop-production", "service_account_name": "postgres"},
        )
    assert response.status_code == 503
    assert "RUDDER_AZURE_SUBSCRIPTION_ID" in response.json()["detail"]


def test_broker_app_binds_through_the_aks_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUDDER_KUBERNETES_TARGET", "aks")
    for name, value in BROKER_ENV.items():
        monkeypatch.setenv(name, value)
    calls: list[tuple[str, str]] = []

    async def ensure(self, *, namespace: str, service_account_name: str) -> None:
        assert self.identity == IDENTITY
        calls.append((namespace, service_account_name))

    monkeypatch.setattr(aks.AksBackupIdentityBroker, "ensure_cnpg_binding", ensure)
    app = create_backup_identity_broker_app(
        iam_factory=lambda: pytest.fail("no GKE IAM client on AKS")
    )
    with TestClient(app) as client:
        response = client.post(
            "/internal/backup-identities/cloudnativepg",
            json={"namespace": "rudder-shop-production", "service_account_name": "postgres"},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "bound"}
    assert calls == [("rudder-shop-production", "postgres")]


def test_broker_app_unbinds_through_the_aks_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUDDER_KUBERNETES_TARGET", "aks")
    for name, value in BROKER_ENV.items():
        monkeypatch.setenv(name, value)
    calls: list[tuple[str, str | None]] = []

    async def remove(self, *, namespace: str, service_account_name: str | None = None) -> int:
        assert self.identity == IDENTITY
        calls.append((namespace, service_account_name))
        return 1

    monkeypatch.setattr(aks.AksBackupIdentityBroker, "remove_cnpg_bindings", remove)
    app = create_backup_identity_broker_app(
        iam_factory=lambda: pytest.fail("no GKE IAM client on AKS")
    )
    with TestClient(app) as client:
        everything = client.delete(
            "/internal/backup-identities/cloudnativepg/rudder-shop-production"
        )
        one = client.delete(
            "/internal/backup-identities/cloudnativepg/rudder-shop-production",
            params={"service_account_name": "postgres"},
        )
        bad_account = client.delete(
            "/internal/backup-identities/cloudnativepg/rudder-shop-production",
            params={"service_account_name": "postgres:evil"},
        )
    assert everything.json() == {"status": "unbound", "removed": 1}
    assert one.status_code == 200
    assert bad_account.status_code == 422
    assert calls == [("rudder-shop-production", None), ("rudder-shop-production", "postgres")]

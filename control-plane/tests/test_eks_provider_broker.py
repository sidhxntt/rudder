"""The EKS backup identity broker, against mocked EKS and Pod Identity HTTP."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from rudder_cp.backup_broker import create_backup_identity_broker_app
from rudder_cp.runtime.providers import aws_api, broker_for_target
from rudder_cp.runtime.providers.eks import (
    BROKER_ENVIRONMENT,
    EksBackupIdentityBroker,
    broker_from_environment,
)

ACCESS_KEY = "AKIAIOSFODNN7EXAMPLE"  # gitleaks:allow
SECRET_KEY = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # gitleaks:allow
NOW = datetime(2026, 12, 21, 10, 30, 0, tzinfo=UTC)
ROLE = "arn:aws:iam::123456789012:role/rudder-eks-backup"
OTHER_ROLE = "arn:aws:iam::123456789012:role/something-else"
EKS_HOST = "eks.ap-south-1.amazonaws.com"
BASE = "/clusters/rudder-eks/pod-identity-associations"
NAMESPACE = "rudder-shop-production"


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> httpx.AsyncClient:
        raise AssertionError("a test reached for a real HTTP client")

    monkeypatch.setattr(aws_api, "new_http_client", refuse)


@pytest.fixture(autouse=True)
def _pod_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = tmp_path / "eks-pod-identity-token"
    token.write_text("broker-projected-token", encoding="utf-8")  # gitleaks:allow
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", "http://169.254.170.23/v1/credentials")
    monkeypatch.setenv("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", str(token))


def _association(
    association_id: str, *, role: str = ROLE, sa: str = "postgres", **extra: Any
) -> dict[str, Any]:
    return {
        "associationId": association_id,
        "associationArn": (
            f"arn:aws:eks:ap-south-1:123456789012:podidentityassociation/rudder-eks/{association_id}"
        ),
        "clusterName": "rudder-eks",
        "namespace": NAMESPACE,
        "serviceAccount": sa,
        "roleArn": role,
        **extra,
    }


def _summary(association: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in association.items()
        if key in {"associationId", "associationArn", "clusterName", "namespace", "serviceAccount"}
    }


class _Eks:
    """A tiny in-memory EKS Pod Identity API plus the Pod Identity agent."""

    def __init__(self, *associations: dict[str, Any], page_size: int = 100) -> None:
        self.associations = {item["associationId"]: item for item in associations}
        self.requests: list[httpx.Request] = []
        self.page_size = page_size
        self.create_conflict: dict[str, Any] | None = None
        self.delete_missing = False
        # Listed, but deleted by the other replica before the describe.
        self.vanished: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "169.254.170.23":
            assert request.headers["authorization"] == "broker-projected-token"  # gitleaks:allow
            return httpx.Response(
                200,
                json={
                    "AccessKeyId": ACCESS_KEY,
                    "SecretAccessKey": SECRET_KEY,
                    "Token": "broker-session-token",  # gitleaks:allow
                    "Expiration": "2026-12-21T16:30:00Z",
                },
            )
        assert request.url.host == EKS_HOST
        authorization = request.headers["authorization"]
        assert authorization.startswith(
            f"AWS4-HMAC-SHA256 Credential={ACCESS_KEY}/20261221/ap-south-1/eks/aws4_request, "
        )
        assert request.headers["x-amz-security-token"] == "broker-session-token"  # gitleaks:allow
        path = request.url.path
        if request.method == "GET" and path == BASE:
            return self._list(request)
        if request.method == "POST" and path == BASE:
            assert request.headers["content-type"] == "application/json"
            assert "SignedHeaders=content-type;host;x-amz-date;x-amz-security-token," in (
                authorization
            )
            if self.create_conflict is not None:
                self.associations[self.create_conflict["associationId"]] = self.create_conflict
                return httpx.Response(
                    409,
                    json={"message": "association already exists"},
                    headers={"x-amzn-ErrorType": "ResourceInUseException:http://internal/"},
                )
            body = json.loads(request.content)
            created = _association("a-new", role=body["roleArn"], sa=body["serviceAccount"])
            self.associations["a-new"] = created
            return httpx.Response(200, json={"association": created})
        association_id = path.removeprefix(BASE + "/")
        if request.method == "GET" and association_id in self.vanished:
            return httpx.Response(
                404,
                json={"message": "gone"},
                headers={"x-amzn-ErrorType": "ResourceNotFoundException"},
            )
        if request.method == "GET":
            return httpx.Response(200, json={"association": self.associations[association_id]})
        if request.method == "DELETE":
            if self.delete_missing:
                return httpx.Response(
                    404,
                    json={"message": "gone"},
                    headers={"x-amzn-ErrorType": "ResourceNotFoundException"},
                )
            return httpx.Response(200, json={"association": self.associations.pop(association_id)})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    def _list(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["namespace"] == NAMESPACE
        assert params["maxResults"] == "100"
        matching = [
            _summary(item)
            for item in self.associations.values()
            if item["namespace"] == params["namespace"]
            and (
                "serviceAccount" not in params or item["serviceAccount"] == params["serviceAccount"]
            )
        ]
        start = int(params.get("nextToken", "0"))
        page = matching[start : start + self.page_size]
        body: dict[str, Any] = {"associations": page}
        if start + self.page_size < len(matching):
            body["nextToken"] = str(start + self.page_size)
        return httpx.Response(200, json=body)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def calls(self) -> list[tuple[str, str]]:
        return [
            (request.method, request.url.path)
            for request in self.requests
            if request.url.host == EKS_HOST
        ]


def _broker(http: httpx.AsyncClient) -> EksBackupIdentityBroker:
    return EksBackupIdentityBroker(
        region="ap-south-1",
        cluster_name="rudder-eks",
        backup_role_arn=ROLE,
        http=http,
        clock=lambda: NOW,
    )


@pytest.mark.asyncio
async def test_creates_one_association_for_the_environment_postgres_account() -> None:
    eks = _Eks()
    async with eks.client() as http:
        await _broker(http).ensure_cnpg_binding(
            namespace=NAMESPACE, service_account_name="postgres"
        )

    assert eks.calls() == [("GET", BASE), ("POST", BASE)]
    listing = next(r for r in eks.requests if r.method == "GET" and r.url.host == EKS_HOST)
    assert dict(listing.url.params) == {
        "namespace": NAMESPACE,
        "serviceAccount": "postgres",
        "maxResults": "100",
    }
    create = next(r for r in eks.requests if r.method == "POST")
    assert json.loads(create.content) == {
        "namespace": NAMESPACE,
        "serviceAccount": "postgres",
        "roleArn": ROLE,
    }


@pytest.mark.asyncio
async def test_an_existing_association_with_the_backup_role_is_idempotent() -> None:
    eks = _Eks(_association("a-1"))
    async with eks.client() as http:
        await _broker(http).ensure_cnpg_binding(
            namespace=NAMESPACE, service_account_name="postgres"
        )

    assert eks.calls() == [("GET", BASE), ("GET", f"{BASE}/a-1")]


@pytest.mark.parametrize(
    "existing",
    [
        _association("a-1", role=OTHER_ROLE),
        _association("a-1", targetRoleArn="arn:aws:iam::210987654321:role/elsewhere"),
        _association("a-1", disableSessionTags=True),
    ],
)
@pytest.mark.asyncio
async def test_a_conflicting_association_fails_closed_and_is_never_overwritten(
    existing: dict[str, Any],
) -> None:
    eks = _Eks(existing)
    async with eks.client() as http:
        with pytest.raises(RuntimeError, match="refusing to overwrite"):
            await _broker(http).ensure_cnpg_binding(
                namespace=NAMESPACE, service_account_name="postgres"
            )

    assert ("POST", BASE) not in eks.calls()
    assert ("DELETE", f"{BASE}/a-1") not in eks.calls()


@pytest.mark.asyncio
async def test_a_concurrent_create_by_the_other_replica_is_rechecked() -> None:
    eks = _Eks()
    eks.create_conflict = _association("a-raced")
    async with eks.client() as http:
        await _broker(http).ensure_cnpg_binding(
            namespace=NAMESPACE, service_account_name="postgres"
        )

    assert eks.calls() == [("GET", BASE), ("POST", BASE), ("GET", BASE), ("GET", f"{BASE}/a-raced")]


@pytest.mark.asyncio
async def test_a_concurrent_conflicting_create_still_fails_closed() -> None:
    eks = _Eks()
    eks.create_conflict = _association("a-raced", role=OTHER_ROLE)
    async with eks.client() as http:
        with pytest.raises(RuntimeError, match="refusing to overwrite"):
            await _broker(http).ensure_cnpg_binding(
                namespace=NAMESPACE, service_account_name="postgres"
            )


@pytest.mark.asyncio
async def test_listing_follows_pagination() -> None:
    eks = _Eks(_association("a-1"), _association("a-2", sa="postgres"), page_size=1)
    async with eks.client() as http:
        summaries = await aws_api.eks_list_pod_identity_associations(
            "ap-south-1", "rudder-eks", NAMESPACE, http=http, clock=lambda: NOW
        )

    assert [item["associationId"] for item in summaries] == ["a-1", "a-2"]
    assert "nextToken" not in [r for r in eks.requests if r.url.host == EKS_HOST][0].url.params
    assert [r for r in eks.requests if r.url.host == EKS_HOST][1].url.params["nextToken"] == "1"


@pytest.mark.parametrize(
    ("namespace", "service_account", "message"),
    [
        ("default", "postgres", "Rudder environment namespace"),
        ("kube-system", "postgres", "Rudder environment namespace"),
        ("rudder-system/../x", "postgres", "Rudder environment namespace"),
        (NAMESPACE, "Postgres_1", "generated PostgreSQL ServiceAccount"),
        (NAMESPACE, "postgres/../admin", "generated PostgreSQL ServiceAccount"),
    ],
)
@pytest.mark.asyncio
async def test_namespace_and_service_account_guards_run_before_any_call(
    namespace: str, service_account: str, message: str
) -> None:
    eks = _Eks()
    async with eks.client() as http:
        with pytest.raises(ValueError, match=message):
            await _broker(http).ensure_cnpg_binding(
                namespace=namespace, service_account_name=service_account
            )
        with pytest.raises(ValueError, match=message):
            await _broker(http).remove_cnpg_bindings(
                namespace=namespace, service_account_name=service_account
            )
    assert eks.requests == []


@pytest.mark.asyncio
async def test_environment_removal_deletes_only_backup_role_associations() -> None:
    eks = _Eks(
        _association("a-1"),
        _association("a-2", sa="orders-db"),
        _association("a-3", role=OTHER_ROLE, sa="app"),
    )
    async with eks.client() as http:
        deleted = await _broker(http).remove_cnpg_bindings(namespace=NAMESPACE)

    assert deleted == 2
    assert sorted(eks.associations) == ["a-3"]
    listing = next(r for r in eks.requests if r.method == "GET" and r.url.host == EKS_HOST)
    assert "serviceAccount" not in listing.url.params


@pytest.mark.asyncio
async def test_removal_tolerates_an_association_that_is_already_gone() -> None:
    eks = _Eks(_association("a-1"))
    eks.delete_missing = True
    async with eks.client() as http:
        deleted = await _broker(http).remove_cnpg_bindings(
            namespace=NAMESPACE, service_account_name="postgres"
        )
    assert deleted == 0


@pytest.mark.asyncio
async def test_removal_is_idempotent() -> None:
    eks = _Eks(_association("a-1"), _association("a-3", role=OTHER_ROLE, sa="app"))
    async with eks.client() as http:
        first = await _broker(http).remove_cnpg_bindings(namespace=NAMESPACE)
        calls_after_first = len(eks.calls())
        second = await _broker(http).remove_cnpg_bindings(namespace=NAMESPACE)

    assert (first, second) == (1, 0)
    assert sorted(eks.associations) == ["a-3"]
    # The second run lists and describes, and deletes nothing.
    assert ("DELETE", f"{BASE}/a-1") not in eks.calls()[calls_after_first:]
    assert all(method != "DELETE" for method, _ in eks.calls()[calls_after_first:])


@pytest.mark.asyncio
async def test_removal_of_one_service_account_leaves_the_others() -> None:
    eks = _Eks(_association("a-1"), _association("a-2", sa="orders-db"))
    async with eks.client() as http:
        deleted = await _broker(http).remove_cnpg_bindings(
            namespace=NAMESPACE, service_account_name="orders-db"
        )

    assert deleted == 1
    assert sorted(eks.associations) == ["a-1"]


@pytest.mark.asyncio
async def test_removal_skips_an_association_deleted_between_list_and_describe() -> None:
    eks = _Eks(_association("a-1"), _association("a-2", sa="orders-db"))
    eks.vanished = {"a-1"}
    async with eks.client() as http:
        deleted = await _broker(http).remove_cnpg_bindings(namespace=NAMESPACE)

    assert deleted == 1
    assert ("DELETE", f"{BASE}/a-1") not in eks.calls()
    assert ("DELETE", f"{BASE}/a-2") in eks.calls()


# ------------------------------------------------------------ configuration


_ENV = {
    "RUDDER_AWS_REGION": "ap-south-1",
    "RUDDER_AWS_EKS_CLUSTER_NAME": "rudder-eks",
    "RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN": ROLE,
}


def test_the_broker_reads_exactly_its_documented_variables() -> None:
    assert set(BROKER_ENVIRONMENT) == {"RUDDER_KUBERNETES_TARGET", *_ENV}
    broker = broker_from_environment(_ENV)
    assert (broker.region, broker.cluster_name, broker.backup_role_arn) == (
        "ap-south-1",
        "rudder-eks",
        ROLE,
    )


def test_broker_for_target_builds_the_eks_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    broker = broker_for_target(
        "eks",
        project_id="",
        backup_service_account="",
        iam_factory=lambda: pytest.fail("no GKE IAM client on EKS"),
    )
    assert isinstance(broker, EksBackupIdentityBroker)


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        (
            {},
            "requires RUDDER_AWS_REGION, RUDDER_AWS_EKS_CLUSTER_NAME, "
            "RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN.",
        ),
        ({**_ENV, "RUDDER_AWS_EKS_CLUSTER_NAME": ""}, "requires RUDDER_AWS_EKS_CLUSTER_NAME."),
        ({**_ENV, "RUDDER_AWS_REGION": "mumbai"}, "is not an AWS region name"),
        ({**_ENV, "RUDDER_AWS_EKS_CLUSTER_NAME": "-bad"}, "is not an EKS cluster name"),
        ({**_ENV, "RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN": "rudder-backup"}, "not an IAM role ARN"),
        (
            {**_ENV, "RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN": "arn:aws:iam::123456789012:user/x"},
            "not an IAM role ARN",
        ),
    ],
)
def test_broker_configuration_fails_closed(environ: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        broker_from_environment(environ)


def _app(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("RUDDER_KUBERNETES_TARGET", "eks")
    return create_backup_identity_broker_app(
        iam_factory=lambda: pytest.fail("no GKE IAM client on EKS"),
    )


def test_the_broker_app_reports_missing_eks_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)
    with TestClient(_app(monkeypatch)) as client:
        response = client.post(
            "/internal/backup-identities/cloudnativepg",
            json={"namespace": NAMESPACE, "service_account_name": "postgres"},
        )
    assert response.status_code == 503
    assert "EKS backup identity broker requires RUDDER_AWS_REGION" in response.text


def test_the_broker_app_binds_on_eks(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    eks = _Eks()
    monkeypatch.setattr(aws_api, "new_http_client", eks.client)
    monkeypatch.setattr(aws_api, "_utc_now", lambda: NOW)

    with TestClient(_app(monkeypatch)) as client:
        bound = client.post(
            "/internal/backup-identities/cloudnativepg",
            json={"namespace": NAMESPACE, "service_account_name": "postgres"},
        )
        refused = client.post(
            "/internal/backup-identities/cloudnativepg",
            json={"namespace": "kube-system", "service_account_name": "postgres"},
        )

    assert bound.status_code == 200
    assert bound.json() == {"status": "bound"}
    assert refused.status_code == 422
    assert [item["roleArn"] for item in eks.associations.values()] == [ROLE]


def test_the_broker_app_unbinds_on_eks(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in _ENV.items():
        monkeypatch.setenv(name, value)
    eks = _Eks(_association("a-1"), _association("a-3", role=OTHER_ROLE, sa="app"))
    monkeypatch.setattr(aws_api, "new_http_client", eks.client)
    monkeypatch.setattr(aws_api, "_utc_now", lambda: NOW)

    with TestClient(_app(monkeypatch)) as client:
        first = client.delete(f"/internal/backup-identities/cloudnativepg/{NAMESPACE}")
        again = client.delete(f"/internal/backup-identities/cloudnativepg/{NAMESPACE}")
        refused = client.delete("/internal/backup-identities/cloudnativepg/kube-system")

    assert first.status_code == 200
    assert first.json() == {"status": "unbound", "removed": 1}
    assert again.status_code == 200
    assert again.json() == {"status": "unbound", "removed": 0}
    assert refused.status_code == 422
    assert sorted(eks.associations) == ["a-3"]

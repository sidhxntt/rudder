"""Narrow GKE Workload Identity binding for CloudNativePG backups.

Only the separately deployed backup-identity broker mutates Google IAM.  The
control plane calls that private in-cluster service and never receives the IAM
permissions needed to change a Google service-account policy.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Protocol
from urllib.parse import quote

import httpx

from rudder_cp.runtime.models import dns_label

WORKLOAD_IDENTITY_USER_ROLE = "roles/iam.workloadIdentityUser"
# Google answers 409 when the policy etag changed under a read-modify-write
# (the other broker replica wrote in between); re-read and try again.
_POLICY_WRITE_ATTEMPTS = 3


def check_binding_request(namespace: str, service_account_name: str | None) -> None:
    """The broker contract every route and every provider enforces.

    Only a generated Rudder environment namespace and, when given, a generated
    PostgreSQL ServiceAccount name (a DNS label) are acceptable. ``None`` as
    the ServiceAccount means "every Rudder binding in the namespace" and is
    only meaningful for removal.
    """

    if not namespace.startswith("rudder-") or dns_label(namespace) != namespace:
        raise ValueError("backup identity requires a Rudder environment namespace")
    if service_account_name is not None and dns_label(service_account_name) != (
        service_account_name
    ):
        raise ValueError("backup identity requires a generated PostgreSQL ServiceAccount")


class GoogleIamPolicyApi(Protocol):
    """Minimal IAM policy surface needed by the backup-identity broker."""

    async def get_policy(self, service_account: str) -> dict[str, object]: ...

    async def set_policy(self, service_account: str, policy: dict[str, object]) -> None: ...


class MetadataGoogleIamPolicyApi:
    """Google IAM policy client authenticated by the GKE workload token.

    The metadata server issues the control plane's short-lived Workload
    Identity token.  No service-account key is read from configuration, a
    Kubernetes Secret, or a container filesystem.
    """

    _METADATA_TOKEN_URL = (
        "http://metadata.google.internal/computeMetadata/v1/instance/"
        "service-accounts/default/token"
    )
    _IAM_BASE_URL = "https://iam.googleapis.com/v1/projects/-/serviceAccounts"

    def __init__(self, *, http: httpx.AsyncClient | None = None) -> None:
        self.http = http or httpx.AsyncClient(timeout=10.0)

    async def _authorized_headers(self) -> dict[str, str]:
        response = await self.http.get(
            self._METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}
        )
        response.raise_for_status()
        payload = response.json()
        token = payload.get("access_token") if isinstance(payload, Mapping) else None
        if not isinstance(token, str) or not token:
            raise RuntimeError("GKE metadata server did not return an access token")
        return {"Authorization": f"Bearer {token}"}

    def _service_account_url(self, service_account: str, action: str) -> str:
        return f"{self._IAM_BASE_URL}/{quote(service_account, safe='@')}{action}"

    async def get_policy(self, service_account: str) -> dict[str, object]:
        response = await self.http.post(
            self._service_account_url(service_account, ":getIamPolicy"),
            headers=await self._authorized_headers(),
            json={},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("Google IAM returned an invalid service-account policy")
        return payload

    async def set_policy(self, service_account: str, policy: dict[str, object]) -> None:
        response = await self.http.post(
            self._service_account_url(service_account, ":setIamPolicy"),
            headers=await self._authorized_headers(),
            json={"policy": policy},
        )
        response.raise_for_status()


class GkeBackupIdentityBroker:
    """Broker-side policy writer for one dedicated GCP backup identity.

    This class is intentionally instantiated only by ``rudder_cp.backup_broker``.
    Keeping it here makes the exact policy contract independently testable.
    """

    def __init__(
        self,
        *,
        project_id: str,
        backup_service_account: str,
        iam: GoogleIamPolicyApi,
    ) -> None:
        self.project_id = project_id
        self.backup_service_account = backup_service_account
        self.iam = iam

    async def ensure_cnpg_binding(
        self, *, namespace: str, service_account_name: str
    ) -> None:
        """Grant Workload Identity to exactly one generated environment KSA.

        CNPG creates the ServiceAccount named after its Cluster.  The runtime
        supplies that stable name; this broker rejects an arbitrary namespace
        or malformed KSA before making a cloud IAM call.
        """

        check_binding_request(namespace, service_account_name)

        member = self._member(namespace, service_account_name)
        policy = await self.iam.get_policy(self.backup_service_account)
        bindings_raw = policy.get("bindings", [])
        bindings = [
            {
                **dict(binding),
                "members": list(binding.get("members", [])),
            }
            for binding in bindings_raw
            if isinstance(binding, Mapping)
        ]
        for binding in bindings:
            if binding.get("role") != WORKLOAD_IDENTITY_USER_ROLE:
                continue
            members = binding["members"]
            assert isinstance(members, list)
            if member in members:
                return
            members.append(member)
            await self.iam.set_policy(
                self.backup_service_account, {**policy, "bindings": bindings}
            )
            return

        bindings.append(
            {
                "role": WORKLOAD_IDENTITY_USER_ROLE,
                "members": [member],
            }
        )
        await self.iam.set_policy(self.backup_service_account, {**policy, "bindings": bindings})

    def _member(self, namespace: str, service_account_name: str) -> str:
        return f"serviceAccount:{self.project_id}.svc.id.goog[{namespace}/{service_account_name}]"

    async def remove_cnpg_bindings(
        self, *, namespace: str, service_account_name: str | None = None
    ) -> int:
        """Remove the Workload Identity members of one deleted environment.

        Every ``ensure_cnpg_binding`` adds one member to the backup GSA's
        ``roles/iam.workloadIdentityUser`` binding, so without removal the
        policy grows with every environment ever created (toward Google's
        per-policy principal limit) and keeps granting the GSA to namespaces
        that no longer exist. Only members of this project's workload pool in
        exactly this namespace (and ServiceAccount, when given) are removed;
        every other member and binding is left untouched. Idempotent: when no
        member matches, nothing is written. Returns the number removed.
        """

        check_binding_request(namespace, service_account_name)
        if service_account_name is not None:
            exact = self._member(namespace, service_account_name)

            def matches(member: object) -> bool:
                return member == exact
        else:
            # The closing "/" keeps rudder-a from matching rudder-ab.
            prefix = f"serviceAccount:{self.project_id}.svc.id.goog[{namespace}/"

            def matches(member: object) -> bool:
                return isinstance(member, str) and member.startswith(prefix)

        for attempt in range(_POLICY_WRITE_ATTEMPTS):
            policy = await self.iam.get_policy(self.backup_service_account)
            removed = 0
            bindings: list[dict[str, object]] = []
            for binding in policy.get("bindings", []):
                if not isinstance(binding, Mapping):
                    continue
                members = list(binding.get("members", []))
                if binding.get("role") == WORKLOAD_IDENTITY_USER_ROLE:
                    kept = [member for member in members if not matches(member)]
                    removed += len(members) - len(kept)
                    if not kept:
                        # Google rejects a binding without members.
                        continue
                    members = kept
                bindings.append({**dict(binding), "members": members})
            if not removed:
                return 0
            try:
                await self.iam.set_policy(
                    self.backup_service_account, {**policy, "bindings": bindings}
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 409 and attempt + 1 < _POLICY_WRITE_ATTEMPTS:
                    continue
                raise
            return removed
        raise AssertionError("unreachable")  # pragma: no cover


class HttpBackupIdentityBroker:
    """Control-plane client for the private backup identity broker service."""

    _PATH = "/internal/backup-identities/cloudnativepg"

    def __init__(self, *, base_url: str, http: httpx.AsyncClient | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.http = http

    @asynccontextmanager
    async def _client(self) -> AsyncIterator[httpx.AsyncClient]:
        if self.http is not None:
            yield self.http
            return
        # One short-lived client per call: the control plane builds this
        # object per deploy or deletion and never closes it.
        async with httpx.AsyncClient(timeout=10.0) as client:
            yield client

    async def ensure_cnpg_binding(
        self, *, namespace: str, service_account_name: str
    ) -> None:
        check_binding_request(namespace, service_account_name)
        try:
            async with self._client() as http:
                response = await http.post(
                    f"{self.base_url}{self._PATH}",
                    json={
                        "namespace": namespace,
                        "service_account_name": service_account_name,
                    },
                )
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise RuntimeError(
                "backup identity broker could not bind the CNPG service account"
            ) from exc

    async def remove_cnpg_bindings(
        self, *, namespace: str, service_account_name: str | None = None
    ) -> int:
        """Ask the broker to remove a deleted environment's backup identity.

        ``service_account_name=None`` removes every Rudder binding in the
        namespace. Idempotent on the broker side; returns the number removed.
        """

        check_binding_request(namespace, service_account_name)
        params = (
            {"service_account_name": service_account_name}
            if service_account_name is not None
            else None
        )
        try:
            async with self._client() as http:
                response = await http.delete(
                    f"{self.base_url}{self._PATH}/{quote(namespace, safe='')}",
                    params=params,
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise RuntimeError(
                "backup identity broker could not unbind the environment's CNPG "
                "service accounts"
            ) from exc
        removed = payload.get("removed") if isinstance(payload, Mapping) else None
        return removed if isinstance(removed, int) else 0

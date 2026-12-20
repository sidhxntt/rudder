"""AKS: Azure Kubernetes Service. Implemented (contract-tested), not Verified.

The control plane runs inside the cluster with its mounted ServiceAccount,
builds with the in-cluster rootless BuildKit over mTLS, pushes to Azure
Container Registry with a short-lived refresh token obtained through
Microsoft Entra Workload ID, releases only immutable ACR digests, and backs
PostgreSQL up to Azure Blob Storage. CNPG reaches Blob as the dedicated
backup user-assigned managed identity, bound per environment by the private
broker through a federated identity credential (FIC). No static Azure key
exists anywhere.

Module contract (``rudder_cp.runtime.providers``): ``AksProvider``,
``validate_settings(settings)`` and ``broker_from_environment()``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import weakref
from collections.abc import Awaitable, Callable, Mapping
from typing import ClassVar, Protocol

import httpx

from rudder_cp.config import KubernetesTarget, Settings
from rudder_cp.runtime.backup_identity import HttpBackupIdentityBroker, check_binding_request
from rudder_cp.runtime.providers import azure_api
from rudder_cp.runtime.providers.base import (
    BackupIdentityBinder,
    BackupObjectStore,
    CloudProvider,
    EgressRule,
    ImageBuilder,
    RegistryCredentials,
    WorkloadPlacement,
    validate_buildkit_mtls,
    validate_managed_cluster,
)
from rudder_cp.runtime.providers.gke import PLATFORM_TOLERATION

logger = logging.getLogger(__name__)

_SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
# RUDDER_REGISTRY: an ACR login server plus a repository path.
ACR_REPOSITORY = re.compile(r"^[a-z0-9]{5,50}\.azurecr\.io/[a-z0-9._/-]+$")
# Azure naming rules for the values interpolated into the Blob URL and the
# ServiceAccount annotation.
_STORAGE_ACCOUNT = re.compile(r"^[a-z0-9]{3,24}$")
_BLOB_CONTAINER = re.compile(r"^(?!.*--)[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")

WORKLOAD_IDENTITY_CLIENT_ID_ANNOTATION = "azure.workload.identity/client-id"
WORKLOAD_IDENTITY_USE_LABEL = "azure.workload.identity/use"

# ---- settings ----------------------------------------------------------------


def validate_settings(settings: Settings) -> None:
    """The AKS settings rules; raise ValueError with one message per rule."""

    validate_managed_cluster(
        settings,
        "aks",
        registry_description="an Azure Container Registry hostname",
        identity_backup_description="the Azure Blob Workload ID backup integration",
    )
    validate_buildkit_mtls(settings, "aks")
    if not ACR_REPOSITORY.fullmatch(settings.registry):
        raise ValueError(
            "RUDDER_KUBERNETES_TARGET=aks requires RUDDER_REGISTRY to be an Azure "
            "Container Registry repository such as <name>.azurecr.io/rudder."
        )
    account = settings.kubernetes_backup_azure_storage_account
    container = settings.kubernetes_backup_azure_container
    client_id = settings.kubernetes_backup_azure_client_id
    if account and not _STORAGE_ACCOUNT.fullmatch(account):
        raise ValueError(
            "RUDDER_KUBERNETES_BACKUP_AZURE_STORAGE_ACCOUNT must be an Azure storage "
            "account name (3-24 lowercase letters and digits)."
        )
    if container and not _BLOB_CONTAINER.fullmatch(container):
        raise ValueError(
            "RUDDER_KUBERNETES_BACKUP_AZURE_CONTAINER must be an Azure Blob container "
            "name (3-63 lowercase letters, digits and single hyphens)."
        )
    if client_id and not _GUID.fullmatch(client_id):
        raise ValueError(
            "RUDDER_KUBERNETES_BACKUP_AZURE_CLIENT_ID must be the backup managed "
            "identity's client ID (a GUID)."
        )
    if settings.kubernetes_backup_azure_identity_ready and not (
        account and container and client_id
    ):
        raise ValueError(
            "AKS Azure Blob backups require RUDDER_KUBERNETES_BACKUP_AZURE_STORAGE_ACCOUNT, "
            "RUDDER_KUBERNETES_BACKUP_AZURE_CONTAINER and "
            "RUDDER_KUBERNETES_BACKUP_AZURE_CLIENT_ID before the identity-ready flag "
            "can be enabled."
        )
    if (
        settings.kubernetes_backup_azure_identity_ready
        and not settings.kubernetes_backup_identity_broker_url
    ):
        raise ValueError(
            "AKS Azure Blob backups require RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL "
            "before the identity-ready flag can be enabled."
        )


# ---- images --------------------------------------------------------------------


def validate_acr_image(image: str, *, registry: str) -> str:
    """Accept only immutable ACR digests under the configured repository."""

    repository, separator, digest = image.partition("@")
    host = repository.split("/", 1)[0]
    if (
        not separator
        or not _SHA256_DIGEST.fullmatch(digest)
        or not azure_api.ACR_LOGIN_SERVER.fullmatch(host)
        or not ACR_REPOSITORY.fullmatch(repository)
        or not registry
        or not repository.startswith(f"{registry.rstrip('/')}/")
    ):
        raise ValueError(
            "AKS releases require an Azure Container Registry immutable digest reference."
        )
    return image


# ---- backups -------------------------------------------------------------------


def azure_blob_backup_store(
    *, storage_account: str, container: str, client_id: str
) -> BackupObjectStore:
    """Azure Blob through Entra Workload ID; never a storage key."""

    return BackupObjectStore(
        display_name="Azure Blob",
        destination_root=f"https://{storage_account}.blob.core.windows.net/{container}",
        # barman-cloud authenticates with azure-identity's default chain,
        # which picks up the Workload ID environment the webhook injects.
        barman_credentials={"azureCredentials": {"inheritFromAzureAD": True}},
        # The backup identity; the broker adds this exact ServiceAccount as a
        # federated credential subject before the Cluster exists.
        service_account_annotations={WORKLOAD_IDENTITY_CLIENT_ID_ANNOTATION: client_id},
        # Only labelled Pods are mutated by the Workload ID webhook. CNPG
        # copies inheritedMetadata onto its instance and recovery Pods.
        pod_labels={WORKLOAD_IDENTITY_USE_LABEL: "true"},
        egress=(
            EgressRule(cidr=None, ports=(("TCP", 53), ("UDP", 53))),
            # Microsoft Entra ID (token exchange) and Blob Storage. Neither
            # publishes stable CIDRs, and Workload ID needs no node-local
            # metadata proxy, unlike GKE.
            EgressRule(cidr=None, ports=(("TCP", 443),)),
        ),
        requires_identity_binding=True,
    )


# ---- provider ------------------------------------------------------------------


class AksProvider(CloudProvider):
    name: ClassVar[KubernetesTarget] = "aks"
    display_name: ClassVar[str] = "AKS"
    image_builder: ClassVar[ImageBuilder] = "buildkit"
    requires_immutable_digest: ClassVar[bool] = True
    registry_insecure: ClassVar[bool] = False

    def __init__(self, settings: Settings, *, http: httpx.AsyncClient | None = None) -> None:
        super().__init__(settings)
        self._http = http

    def workload_placement(self) -> WorkloadPlacement:
        pool = self.settings.kubernetes_workload_pool
        return WorkloadPlacement(
            node_selector={"rudder.pool": pool},
            # Only the platform pool is tainted; the workloads pool is not.
            tolerations=(dict(PLATFORM_TOLERATION),) if pool == "platform" else (),
        )

    def certificate_issuer(self) -> str:
        return self.settings.kubernetes_certificate_issuer

    def validate_image_reference(self, image: str) -> str:
        return validate_acr_image(image, registry=self.settings.registry)

    async def registry_credentials(self) -> RegistryCredentials | None:
        """An ACR refresh token for this build, obtained as the control plane's
        Workload ID identity (which holds AcrPush on the one registry)."""

        registry_host = self.settings.registry.split("/", 1)[0]
        identity = azure_api.WorkloadIdentityEnvironment.from_environ()
        access_token = await azure_api.workload_identity_token(azure_api.ACR_SCOPE, http=self._http)
        refresh_token = await azure_api.acr_refresh_token(
            registry_host,
            access_token=access_token,
            tenant_id=identity.tenant_id,
            http=self._http,
        )
        return RegistryCredentials(
            registry_host=registry_host,
            username=azure_api.ACR_REFRESH_TOKEN_USERNAME,
            password=refresh_token,
        )

    def backup_store(self) -> BackupObjectStore | None:
        settings = self.settings
        # Knowing an account and container must never expose a backup that
        # cannot work: the platform marks the broker-verified binding ready.
        if not settings.kubernetes_azure_backup_ready:
            return None
        return azure_blob_backup_store(
            storage_account=settings.kubernetes_backup_azure_storage_account,
            container=settings.kubernetes_backup_azure_container,
            client_id=settings.kubernetes_backup_azure_client_id,
        )

    def backup_identity_binder(self) -> BackupIdentityBinder | None:
        if not self.settings.kubernetes_azure_backup_ready:
            return None
        return HttpBackupIdentityBroker(
            base_url=self.settings.kubernetes_backup_identity_broker_url,
        )

    def accounting_node_hostname(self) -> str | None:
        # AKS places Pods itself; instances anchor to an accounting-only node.
        return "aks-runtime"


# ---- broker (runs only in the private backup identity broker Pod) -------------

FIC_NAME_PREFIX = "rudder-"
_FIC_NAME = re.compile(r"^rudder-[0-9a-f]{16}$")
_SUBJECT = re.compile(r"^system:serviceaccount:(?P<namespace>[^:]+):(?P<account>[^:]+)$")
_RETRY_DELAYS_SECONDS = (1.0, 2.0, 4.0)
# Tell the operator before the hard limit, not at it.
CAPACITY_WARNING_THRESHOLD = 16
CAPACITY_MESSAGE = (
    "Azure backup identity capacity reached "
    f"({azure_api.MAX_FEDERATED_CREDENTIALS} federated credentials per managed identity)."
)


def federated_credential_name(namespace: str, service_account_name: str) -> str:
    """Deterministic FIC name, so a repeated PUT is idempotent."""

    digest = hashlib.sha256(f"{namespace}/{service_account_name}".encode()).hexdigest()
    return f"{FIC_NAME_PREFIX}{digest[:16]}"


def service_account_subject(namespace: str, service_account_name: str) -> str:
    return f"system:serviceaccount:{namespace}:{service_account_name}"


class BackupIdentityCapacityError(RuntimeError):
    """The backup identity is full and no FIC could be reclaimed."""


class NamespaceLookupForbiddenError(RuntimeError):
    """The broker's ServiceAccount may not read namespaces."""


class NamespaceLookup(Protocol):
    async def namespace_exists(self, name: str) -> bool: ...


class InClusterNamespaceLookup:
    """Reads one namespace with the broker Pod's mounted ServiceAccount.

    It needs a ClusterRole with ``get`` on ``namespaces`` and nothing else.
    """

    async def namespace_exists(self, name: str) -> bool:
        from kubernetes_asyncio import client, config
        from kubernetes_asyncio.client import ApiException

        config.load_incluster_config()
        async with client.ApiClient() as api:
            try:
                await client.CoreV1Api(api).read_namespace(name)
            except ApiException as exc:
                if exc.status == 404:
                    return False
                if exc.status in (401, 403):
                    raise NamespaceLookupForbiddenError(
                        "the backup identity broker may not read namespaces"
                    ) from exc
                raise
        return True


_write_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def _write_lock() -> asyncio.Lock:
    """Serialise FIC writes in this process: Azure rejects concurrent writes
    on one identity with 409. The other broker replica is covered by retry."""

    loop = asyncio.get_running_loop()
    lock = _write_locks.get(loop)
    if lock is None:
        lock = _write_locks[loop] = asyncio.Lock()
    return lock


TokenProvider = Callable[[httpx.AsyncClient], Awaitable[str]]


async def _arm_token(http: httpx.AsyncClient) -> str:
    return await azure_api.workload_identity_token(azure_api.ARM_SCOPE, http=http)


class AksBackupIdentityBroker:
    """Broker-side FIC writer for the one dedicated backup identity.

    Each environment's CNPG ServiceAccount gets one FIC on the backup
    identity, and environment deletion removes it again
    (``remove_cnpg_bindings``). Azure allows at most 20, so at the limit the
    broker also reclaims the FIC of an environment whose namespace no longer
    exists (only FICs it created itself, for this cluster's issuer): the
    backstop for a removal that failed. If it cannot (no stale FIC, or it
    lacks the permission), it fails closed with a clear error.
    """

    def __init__(
        self,
        *,
        identity: azure_api.UserAssignedIdentity,
        oidc_issuer_url: str,
        http: httpx.AsyncClient | None = None,
        namespaces: NamespaceLookup | None = None,
        token_provider: TokenProvider = _arm_token,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.identity = identity
        self.oidc_issuer_url = oidc_issuer_url
        self.http = http
        self.namespaces = namespaces or InClusterNamespaceLookup()
        self.token_provider = token_provider
        self.sleep = sleep

    async def ensure_cnpg_binding(self, *, namespace: str, service_account_name: str) -> None:
        """Trust exactly one generated environment ServiceAccount."""

        check_binding_request(namespace, service_account_name)

        desired = azure_api.FederatedCredential(
            name=federated_credential_name(namespace, service_account_name),
            issuer=self.oidc_issuer_url,
            subject=service_account_subject(namespace, service_account_name),
            audiences=(azure_api.WORKLOAD_IDENTITY_AUDIENCE,),
        )
        async with _write_lock():
            if self.http is not None:
                await self._bind(desired, self.http)
            else:
                async with httpx.AsyncClient(timeout=10.0) as http:
                    await self._bind(desired, http)

    async def remove_cnpg_bindings(
        self, *, namespace: str, service_account_name: str | None = None
    ) -> int:
        """Delete the FICs of one deleted environment; return how many.

        Called through the broker's DELETE route once the control plane has
        deleted the namespace, so FICs do not pile up toward Azure's 20 per
        identity. Only FICs this broker created for this cluster are deleted:
        the deterministic ``rudder-<sha256(namespace/sa)[:16]>`` name for that
        exact subject, and this cluster's issuer. Idempotent: a FIC that is
        already gone (404) counts as deleted. Reclaiming at the cap remains
        the backstop when this call fails or never ran.
        """

        check_binding_request(namespace, service_account_name)
        async with _write_lock():
            if self.http is not None:
                return await self._unbind(namespace, service_account_name, self.http)
            async with httpx.AsyncClient(timeout=10.0) as http:
                return await self._unbind(namespace, service_account_name, http)

    async def _unbind(
        self, namespace: str, service_account_name: str | None, http: httpx.AsyncClient
    ) -> int:
        token = await self.token_provider(http)
        existing = await azure_api.list_federated_credentials(
            self.identity, access_token=token, http=http
        )
        targets = []
        for item in self._reclaimable(existing):
            subject = _SUBJECT.fullmatch(item.subject)
            assert subject is not None
            if subject["namespace"] == namespace and (
                service_account_name is None or subject["account"] == service_account_name
            ):
                targets.append(item)
        deleted = 0
        for item in sorted(targets, key=lambda c: c.name):
            await self._delete_with_retry(item.name, token, http)
            deleted += 1
            logger.info(
                "removed federated credential %s of deleted namespace %s on %s",
                item.name,
                namespace,
                self.identity.name,
            )
        return deleted

    async def _delete_with_retry(self, name: str, token: str, http: httpx.AsyncClient) -> None:
        attempts = len(_RETRY_DELAYS_SECONDS) + 1
        for attempt in range(attempts):
            try:
                await azure_api.delete_federated_credential(
                    self.identity, name, access_token=token, http=http
                )
                return
            except azure_api.AzureApiError as exc:
                if exc.status_code in (409, 429) and attempt + 1 < attempts:
                    await self.sleep(_RETRY_DELAYS_SECONDS[attempt])
                    continue
                if exc.status_code == 403:
                    raise RuntimeError(
                        f"The backup identity broker may not delete federated credential "
                        f"{name}: its role needs Microsoft.ManagedIdentity/"
                        "userAssignedIdentities/federatedIdentityCredentials/delete."
                    ) from exc
                raise

    async def _bind(self, desired: azure_api.FederatedCredential, http: httpx.AsyncClient) -> None:
        token = await self.token_provider(http)
        attempts = len(_RETRY_DELAYS_SECONDS) + 1
        for attempt in range(attempts):
            existing = await azure_api.list_federated_credentials(
                self.identity, access_token=token, http=http
            )
            match = next(
                (
                    item
                    for item in existing
                    if item.subject == desired.subject and item.issuer == desired.issuer
                ),
                None,
            )
            if match is not None:
                if match.audiences == desired.audiences:
                    return
                if match.name != desired.name:
                    # Never overwrite a credential Rudder did not create.
                    raise RuntimeError(
                        f"federated credential {match.name} on {self.identity.name} trusts "
                        f"{desired.subject} with an unexpected audience; fix or delete it"
                    )
            count = len(existing)
            if not any(item.name == desired.name for item in existing):
                if count >= azure_api.MAX_FEDERATED_CREDENTIALS:
                    await self._reclaim_one(existing, token, http)
                    count -= 1
                count += 1
            try:
                await azure_api.put_federated_credential(
                    self.identity, desired, access_token=token, http=http
                )
            except azure_api.AzureApiError as exc:
                # 409: a concurrent write on this identity (the other replica).
                # 429: FIC writes are throttled per identity.
                if exc.status_code in (409, 429) and attempt + 1 < attempts:
                    await self.sleep(_RETRY_DELAYS_SECONDS[attempt])
                    continue
                raise
            if count >= CAPACITY_WARNING_THRESHOLD:
                logger.warning(
                    "backup identity %s holds %d of %d federated credentials; "
                    "stale ones are reclaimed at the limit (docs/aks-operations.md)",
                    self.identity.name,
                    count,
                    azure_api.MAX_FEDERATED_CREDENTIALS,
                )
            return

    async def _reclaim_one(
        self,
        existing: list[azure_api.FederatedCredential],
        token: str,
        http: httpx.AsyncClient,
    ) -> None:
        """Delete the FIC of one deleted environment, or fail closed."""

        for item in sorted(self._reclaimable(existing), key=lambda c: c.name):
            subject = _SUBJECT.fullmatch(item.subject)
            assert subject is not None
            try:
                alive = await self.namespaces.namespace_exists(subject["namespace"])
            except NamespaceLookupForbiddenError as exc:
                raise self._capacity_error(
                    "The broker cannot tell which environments were deleted: its "
                    "ServiceAccount needs get on namespaces."
                ) from exc
            if alive:
                continue
            try:
                await azure_api.delete_federated_credential(
                    self.identity, item.name, access_token=token, http=http
                )
            except azure_api.AzureApiError as exc:
                if exc.status_code == 403:
                    raise self._capacity_error(
                        f"The broker may not delete the stale credential {item.name}: its "
                        "role needs Microsoft.ManagedIdentity/userAssignedIdentities/"
                        "federatedIdentityCredentials/delete."
                    ) from exc
                raise
            logger.info(
                "reclaimed federated credential %s of deleted namespace %s on %s",
                item.name,
                subject["namespace"],
                self.identity.name,
            )
            return
        raise self._capacity_error(
            "Every credential belongs to a live environment or was not created by Rudder."
        )

    def _reclaimable(
        self, existing: list[azure_api.FederatedCredential]
    ) -> list[azure_api.FederatedCredential]:
        """FICs this broker created for this cluster: the deterministic name
        matches the subject, and the issuer is this cluster's."""

        owned = []
        for item in existing:
            subject = _SUBJECT.fullmatch(item.subject)
            if (
                subject is not None
                and item.issuer == self.oidc_issuer_url
                and subject["namespace"].startswith("rudder-")
                and _FIC_NAME.fullmatch(item.name)
                and item.name == federated_credential_name(subject["namespace"], subject["account"])
            ):
                owned.append(item)
        return owned

    def _capacity_error(self, reason: str) -> BackupIdentityCapacityError:
        message = (
            f"{CAPACITY_MESSAGE} {reason} To free a slot, delete the federated "
            f"credential of a deleted environment from the {self.identity.name} "
            "identity (docs/aks-operations.md, 'The 20-FIC backup ceiling')."
        )
        logger.error("%s", message)
        return BackupIdentityCapacityError(message)


_BROKER_VARIABLES = (
    "RUDDER_AZURE_SUBSCRIPTION_ID",
    "RUDDER_AZURE_RESOURCE_GROUP",
    "RUDDER_AZURE_BACKUP_IDENTITY_NAME",
    "RUDDER_AZURE_AKS_OIDC_ISSUER_URL",
)


def broker_from_environment(environ: Mapping[str, str] | None = None) -> BackupIdentityBinder:
    """The AKS backup identity broker, configured from its own environment.

    Raises ValueError (the broker app answers 503) when it cannot run.
    """

    env = os.environ if environ is None else environ
    missing = [name for name in _BROKER_VARIABLES if not env.get(name)]
    if missing:
        raise ValueError("The AKS backup identity broker requires " + ", ".join(missing) + ".")
    issuer = env["RUDDER_AZURE_AKS_OIDC_ISSUER_URL"]
    if not issuer.startswith("https://"):
        raise ValueError(
            "RUDDER_AZURE_AKS_OIDC_ISSUER_URL must be the cluster's https OIDC issuer."
        )
    return AksBackupIdentityBroker(
        identity=azure_api.UserAssignedIdentity(
            subscription_id=env["RUDDER_AZURE_SUBSCRIPTION_ID"],
            resource_group=env["RUDDER_AZURE_RESOURCE_GROUP"],
            name=env["RUDDER_AZURE_BACKUP_IDENTITY_NAME"],
        ),
        oidc_issuer_url=issuer,
    )

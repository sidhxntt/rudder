"""The ``CloudProvider`` interface and the value types it exchanges.

A provider answers every target-specific question the control plane asks of a
Kubernetes cluster: how to authenticate, where customer Pods may schedule,
which TLS issuer to use, which image references are acceptable, how images
are built and pushed, where PostgreSQL backups go and which identity they use,
and how instances are anchored for accounting. Everything above Kubernetes
stays provider-neutral.

Providers are stateless wrappers around an immutable ``Settings``. They are
selected in exactly one place, ``rudder_cp.runtime.targets.cloud_provider``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Protocol

from rudder_cp.config import KubernetesTarget, Settings
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, RuntimeSettings

ImageBuilder = Literal["buildkit", "cloud-build"]


@dataclass(frozen=True, slots=True)
class WorkloadPlacement:
    """Target-owned scheduling constraints. They are merged last, so a
    release intent cannot override them (see ``KubernetesRuntime.apply``)."""

    node_selector: Mapping[str, str] = field(default_factory=dict)
    tolerations: tuple[Mapping[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class RegistryCredentials:
    """A short-lived push credential for one buildctl subprocess. It is
    written to a private temporary DOCKER_CONFIG, deleted after the build,
    and scrubbed from logs in the same way as Git tokens."""

    registry_host: str
    username: str
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class EgressRule:
    """One NetworkPolicy egress rule for CNPG instance Pods.
    cidr=None means 'any destination on these ports'."""

    cidr: str | None
    ports: tuple[tuple[Literal["TCP", "UDP"], int], ...]


@dataclass(frozen=True, slots=True)
class StaticS3Credentials:
    """Kind/MinIO only. Every managed cloud rejects static keys."""

    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    region: str


@dataclass(frozen=True, slots=True)
class BackupObjectStore:
    """Everything KubernetesRuntime needs to render a CNPG barman backup.

    destinationPath = f"{destination_root}/rudder/{namespace}/{cluster}".
    """

    display_name: str  # "S3-compatible", "GCS", "S3", "Azure Blob"
    destination_root: str  # "s3://b", "gs://b", "https://a.blob.core.windows.net/c"
    barman_credentials: Mapping[str, object]  # merged into barmanObjectStore
    endpoint_url: str = ""  # MinIO only
    static_credentials: StaticS3Credentials | None = None
    service_account_annotations: Mapping[str, str] = field(default_factory=dict)
    pod_labels: Mapping[str, str] = field(default_factory=dict)  # CNPG inheritedMetadata
    cluster_env: Mapping[str, str] = field(default_factory=dict)  # CNPG Cluster spec.env
    egress: tuple[EgressRule, ...] = ()
    requires_identity_binding: bool = False  # broker call before the Cluster exists


class BackupIdentityBinder(Protocol):
    """Bind and unbind a CNPG ServiceAccount to the backup identity.

    The control plane's ``HttpBackupIdentityBroker`` and each provider's
    broker-side class (GKE, EKS, AKS) satisfy this. Both methods validate the
    namespace (``rudder-`` prefix, a DNS label) and ServiceAccount first.
    Removal is idempotent: a binding that is already gone counts as removed.
    """

    async def ensure_cnpg_binding(self, *, namespace: str, service_account_name: str) -> None: ...

    async def remove_cnpg_bindings(
        self, *, namespace: str, service_account_name: str | None = None
    ) -> int:
        """Remove Rudder's bindings in a deleted environment's namespace
        (only that ServiceAccount's, when given); return how many."""
        ...


class CloudProvider(ABC):
    """One Kubernetes target. Subclasses state only how they differ."""

    name: ClassVar[KubernetesTarget]  # "kind" | "gke" | "eks" | "aks"
    display_name: ClassVar[str]  # "Kind" | "GKE" | "EKS" | "AKS"
    image_builder: ClassVar[ImageBuilder]
    requires_immutable_digest: ClassVar[bool]
    registry_insecure: ClassVar[bool] = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ---- cluster auth ---------------------------------------------------
    async def kubernetes_client(self, runtime: RuntimeSettings) -> AsyncKubernetesApi:
        """Default: the mounted ServiceAccount of a managed-cluster Pod."""
        return await AsyncKubernetesApi.from_in_cluster(runtime)

    # ---- placement ------------------------------------------------------
    @abstractmethod
    def workload_placement(self) -> WorkloadPlacement: ...

    # ---- TLS / DNS ------------------------------------------------------
    @abstractmethod
    def certificate_issuer(self) -> str:
        """The cert-manager ClusterIssuer name; '' disables TLS (Kind)."""

    # ---- registry -------------------------------------------------------
    @abstractmethod
    def validate_image_reference(self, image: str) -> str:
        """Return the image unchanged or raise ValueError."""

    async def ensure_image_repository(self, repository: str) -> None:  # noqa: B027
        """Create the per-service repository if the registry needs that.
        The default does nothing."""

    async def registry_credentials(self) -> RegistryCredentials | None:
        """A short-lived push credential for BuildKit; None means anonymous."""
        return None

    # ---- backup ---------------------------------------------------------
    @abstractmethod
    def backup_store(self) -> BackupObjectStore | None:
        """None means backups are not offered."""

    def backup_identity_binder(self) -> BackupIdentityBinder | None:
        return None

    # ---- accounting -----------------------------------------------------
    @abstractmethod
    def accounting_node_hostname(self) -> str | None:
        """None: anchor instances to a real healthy agent node (Kind).
        A name: create or reuse an accounting-only virtual node."""

    # ---- template, not overridden ---------------------------------------
    def runtime_settings(self) -> RuntimeSettings:
        """Compose RuntimeSettings from the answers above plus the neutral
        settings (domain, ingress class, readiness, API endpoint)."""

        settings = self.settings
        placement = self.workload_placement()
        return RuntimeSettings(
            local_domain=settings.kubernetes_public_domain or settings.kubernetes_local_domain,
            ingress_class=settings.kubernetes_ingress_class,
            certificate_issuer=self.certificate_issuer(),
            readiness_timeout_seconds=settings.kubernetes_readiness_timeout_seconds,
            backup_schedule=settings.kubernetes_backup_schedule,
            workload_node_selector=dict(placement.node_selector),
            workload_tolerations=tuple(placement.tolerations),
            kubernetes_api_server_endpoint_cidr=settings.kubernetes_api_server_endpoint_cidr,
            kubernetes_api_server_endpoint_port=settings.kubernetes_api_server_endpoint_port,
            **self._backup_runtime_fields(),
        )

    def _backup_runtime_fields(self) -> dict[str, Any]:
        """How ``backup_store()`` reaches ``RuntimeSettings``.

        A new provider hands the descriptor over as is. Kind and GKE override
        this to keep the legacy ``backup_s3_*``/``backup_gcs_*`` encoding, from
        which ``RuntimeSettings.effective_backup_store`` derives exactly the
        descriptor their ``backup_store()`` returns. That keeps existing
        callers working that switch the store with ``dataclasses.replace`` on
        those legacy fields (the Kind GCS-emulator drill does).
        """
        return {"backup_store": self.backup_store()}


def static_s3_runtime_fields(settings: Settings) -> dict[str, Any]:
    """The S3-compatible fields every target has always passed through.

    Managed-target validation forbids static S3 keys, so outside Kind these
    are empty (the region keeps its default).
    """

    return {
        "backup_s3_endpoint": settings.kubernetes_backup_s3_endpoint,
        "backup_s3_bucket": settings.kubernetes_backup_s3_bucket,
        "backup_s3_access_key": settings.kubernetes_backup_s3_access_key,
        "backup_s3_secret_key": settings.kubernetes_backup_s3_secret_key,
        "backup_s3_region": settings.kubernetes_backup_s3_region,
    }


def validate_managed_cluster(
    settings: Settings,
    target: str,
    *,
    registry_description: str,
    identity_backup_description: str,
    allowed_workload_pools: frozenset[str] = frozenset({"platform", "workloads"}),
    workload_pool_message: str | None = None,
) -> None:
    """The rules every managed cloud target shares; raise ValueError.

    The checks run in a fixed order so that the first message names the
    first problem: the Kubernetes runtime, the workload pool, a public
    non-localhost domain equal to ``base_domain``, a certificate issuer, a
    non-local registry, and no static S3 keys.
    """

    if settings.runtime != "kubernetes":
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} requires RUDDER_RUNTIME=kubernetes."
        )
    if settings.kubernetes_workload_pool not in allowed_workload_pools:
        raise ValueError(
            workload_pool_message
            or (
                f"RUDDER_KUBERNETES_TARGET={target} requires "
                "RUDDER_KUBERNETES_WORKLOAD_POOL="
                + " or ".join(sorted(allowed_workload_pools))
                + "."
            )
        )
    if (
        not settings.kubernetes_public_domain
        or settings.kubernetes_public_domain.endswith(".localhost")
        or settings.kubernetes_public_domain == "localhost"
    ):
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} requires a non-localhost "
            "RUDDER_KUBERNETES_PUBLIC_DOMAIN."
        )
    if settings.base_domain != settings.kubernetes_public_domain:
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} requires RUDDER_BASE_DOMAIN to match "
            "RUDDER_KUBERNETES_PUBLIC_DOMAIN."
        )
    if not settings.kubernetes_certificate_issuer:
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} requires RUDDER_KUBERNETES_CERTIFICATE_ISSUER."
        )
    if settings.registry.startswith("localhost:") or settings.registry.startswith(
        "kind-registry:"
    ):
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} requires {registry_description}, "
            "not a local registry."
        )
    if any(
        (
            settings.kubernetes_backup_s3_endpoint,
            settings.kubernetes_backup_s3_bucket,
            settings.kubernetes_backup_s3_access_key,
            settings.kubernetes_backup_s3_secret_key,
        )
    ):
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} forbids static S3 backup credentials. "
            f"Use {identity_backup_description} instead."
        )


def validate_buildkit_mtls(settings: Settings, target: str) -> None:
    """A managed cluster's in-cluster BuildKit must be dialled over mTLS.

    The Compose default address only exists on a local machine, and an
    unauthenticated builder would run anyone's Dockerfile steps.
    """

    if settings.buildkit_addr == Settings.model_fields["buildkit_addr"].default:
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} requires RUDDER_BUILDKIT_ADDR to name "
            "the in-cluster BuildKit service, not the local Compose builder."
        )
    if not settings.buildkit_tls_configured:
        raise ValueError(
            f"RUDDER_KUBERNETES_TARGET={target} requires BuildKit mTLS: set "
            "RUDDER_BUILDKIT_TLS_CA_FILE, RUDDER_BUILDKIT_TLS_CERT_FILE and "
            "RUDDER_BUILDKIT_TLS_KEY_FILE."
        )

"""Kind: the explicit local developer target.

Kind uses the operator's kubeconfig, the Compose BuildKit service and the
plain-HTTP local registry, schedules customer Pods anywhere, serves routes
without TLS, and backs PostgreSQL up to the local MinIO with static keys.
"""

from __future__ import annotations

from typing import Any, ClassVar
from urllib.parse import urlsplit

from rudder_cp.config import KubernetesTarget, Settings
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, RuntimeSettings
from rudder_cp.runtime.providers.base import (
    BackupObjectStore,
    CloudProvider,
    EgressRule,
    ImageBuilder,
    StaticS3Credentials,
    WorkloadPlacement,
    static_s3_runtime_fields,
)


def s3_compatible_backup_store(
    *, endpoint: str, bucket: str, access_key: str, secret_key: str, region: str
) -> BackupObjectStore:
    """The local MinIO object store, addressed with static keys."""

    return BackupObjectStore(
        display_name="S3-compatible",
        destination_root=f"s3://{bucket}",
        # The renderer writes s3Credentials as references to the per-cluster
        # Secret it creates from ``static_credentials``.
        barman_credentials={},
        endpoint_url=endpoint,
        static_credentials=StaticS3Credentials(
            access_key=access_key, secret_key=secret_key, region=region
        ),
        # The S3-compatible target (local Kind MinIO) is addressed by host
        # name, which NetworkPolicy cannot select. Allow only TCP to the
        # endpoint's port, and only from the CNPG database Pods. Without
        # this, an enforcing CNI leaves WAL archiving hanging under the
        # environment default-deny policy and no backup ever completes.
        # The environment policy already permits DNS resolution.
        egress=(EgressRule(cidr=None, ports=(("TCP", _endpoint_port(endpoint)),)),),
    )


def _endpoint_port(endpoint: str) -> int:
    """Return the TCP port of an object-store endpoint URL."""
    parsed = urlsplit(endpoint)
    return parsed.port or (80 if parsed.scheme == "http" else 443)


def validate_settings(settings: Settings) -> None:
    """Kind is the unrestricted local developer target: no extra rules."""


class KindProvider(CloudProvider):
    name: ClassVar[KubernetesTarget] = "kind"
    display_name: ClassVar[str] = "Kind"
    image_builder: ClassVar[ImageBuilder] = "buildkit"
    requires_immutable_digest: ClassVar[bool] = False
    # The local registry runs without TLS (D7).
    registry_insecure: ClassVar[bool] = True

    async def kubernetes_client(self, runtime: RuntimeSettings) -> AsyncKubernetesApi:
        """Kind is reached through the operator's explicit kubeconfig."""
        return await AsyncKubernetesApi.from_kubeconfig(
            runtime,
            kubeconfig_path=self.settings.kubernetes_kubeconfig,
        )

    def workload_placement(self) -> WorkloadPlacement:
        # Kind stays unrestricted for the local developer workflow.
        return WorkloadPlacement()

    def certificate_issuer(self) -> str:
        return ""

    def validate_image_reference(self, image: str) -> str:
        # Local releases are addressed by ``repo:sha`` tags.
        return image

    def backup_store(self) -> BackupObjectStore | None:
        settings = self.settings
        if not settings.kubernetes_s3_backup_configured:
            return None
        return s3_compatible_backup_store(
            endpoint=settings.kubernetes_backup_s3_endpoint,
            bucket=settings.kubernetes_backup_s3_bucket,
            access_key=settings.kubernetes_backup_s3_access_key,
            secret_key=settings.kubernetes_backup_s3_secret_key,
            region=settings.kubernetes_backup_s3_region,
        )

    def accounting_node_hostname(self) -> str | None:
        return None

    def _backup_runtime_fields(self) -> dict[str, Any]:
        return static_s3_runtime_fields(self.settings)

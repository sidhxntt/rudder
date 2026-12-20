"""GKE: the paused GCP reference target.

The control plane runs inside the cluster with its mounted ServiceAccount,
builds through Cloud Build (the mechanics stay in ``services/builder.py``),
releases only immutable Artifact Registry digests, schedules customer Pods on
the tainted shared ``platform`` pool, and backs PostgreSQL up to GCS through
GKE Workload Identity bound per environment by the private broker.
"""

from __future__ import annotations

import re
from typing import Any, ClassVar

from rudder_cp.config import KubernetesTarget, Settings
from rudder_cp.runtime.backup_identity import HttpBackupIdentityBroker
from rudder_cp.runtime.providers.base import (
    BackupIdentityBinder,
    BackupObjectStore,
    CloudProvider,
    EgressRule,
    ImageBuilder,
    WorkloadPlacement,
    static_s3_runtime_fields,
    validate_managed_cluster,
)

_SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

# The GKE topology taints its shared platform pool; customer workloads must
# tolerate it until project-wide CPU quota permits a dedicated workload pool.
PLATFORM_TOLERATION: dict[str, str] = {
    "key": "rudder.pool",
    "operator": "Equal",
    "value": "platform",
    "effect": "NoSchedule",
}


def validate_gke_image(image: str) -> str:
    """Accept only immutable Artifact Registry references for GKE releases."""

    repository, separator, digest = image.partition("@")
    hostname = repository.split("/", 1)[0]
    if (
        not separator
        or not _SHA256_DIGEST.fullmatch(digest)
        or not hostname.endswith("-docker.pkg.dev")
        or repository.count("/") < 2
    ):
        raise ValueError(
            "GKE releases require an Artifact Registry immutable digest reference."
        )
    return image


def gcs_backup_store(*, bucket: str, service_account: str, project_id: str) -> BackupObjectStore:
    """GCS through GKE Workload Identity; never a key."""

    return BackupObjectStore(
        display_name="GCS",
        destination_root=f"gs://{bucket}",
        barman_credentials={"googleCredentials": {"gkeEnvironment": True}},
        # The account must be pre-bound to this exact CNPG ServiceAccount by
        # the separately authorised platform broker.
        service_account_annotations={"iam.gke.io/gcp-service-account": service_account},
        cluster_env={"GOOGLE_CLOUD_PROJECT": project_id} if project_id else {},
        egress=(
            # Calico evaluates service egress after DNS service translation,
            # so a fixed kube-dns ClusterIP does not work for a fresh CNPG
            # recovery Pod. Keep this capability constrained to DNS ports and
            # the CNPG cluster selector instead.
            EgressRule(cidr=None, ports=(("TCP", 53), ("UDP", 53))),
            # GKE Standard with Calico routes Workload Identity metadata
            # traffic through this local proxy.
            EgressRule(cidr="169.254.169.252/32", ports=(("TCP", 987), ("TCP", 988))),
            # Google APIs do not publish stable CIDRs. Keep HTTPS narrowly
            # scoped to the managed PostgreSQL Pods.
            EgressRule(cidr=None, ports=(("TCP", 443),)),
        ),
        requires_identity_binding=True,
    )


def validate_settings(settings: Settings) -> None:
    """The GKE settings rules. Messages are part of the contract: tests and
    operators match on them, so they must not drift."""

    validate_managed_cluster(
        settings,
        "gke",
        registry_description="an Artifact Registry hostname",
        identity_backup_description="the GCS Workload Identity backup integration",
        # The 12-vCPU quota forces customer workloads onto the shared pool.
        allowed_workload_pools=frozenset({"platform"}),
        workload_pool_message=(
            "The current 12-vCPU GKE topology requires "
            "RUDDER_KUBERNETES_WORKLOAD_POOL=platform."
        ),
    )
    if bool(settings.kubernetes_backup_gcs_bucket) != bool(
        settings.kubernetes_backup_gcp_service_account
    ):
        raise ValueError("GKE GCS backups require both a GCS bucket and service account.")
    if (
        settings.kubernetes_backup_gcs_identity_ready
        and not settings.kubernetes_gcs_backup_configured
    ):
        raise ValueError(
            "GKE GCS backups require a bucket and service account before the "
            "identity-ready flag can be enabled."
        )
    if (
        settings.kubernetes_backup_gcs_identity_ready
        and not settings.kubernetes_backup_identity_broker_url
    ):
        raise ValueError(
            "GKE GCS backups require RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL "
            "before the identity-ready flag can be enabled."
        )


class GkeProvider(CloudProvider):
    name: ClassVar[KubernetesTarget] = "gke"
    display_name: ClassVar[str] = "GKE"
    image_builder: ClassVar[ImageBuilder] = "cloud-build"
    requires_immutable_digest: ClassVar[bool] = True
    registry_insecure: ClassVar[bool] = False

    def workload_placement(self) -> WorkloadPlacement:
        return WorkloadPlacement(
            node_selector={"rudder.pool": self.settings.kubernetes_workload_pool},
            tolerations=(dict(PLATFORM_TOLERATION),),
        )

    def certificate_issuer(self) -> str:
        return self.settings.kubernetes_certificate_issuer

    def validate_image_reference(self, image: str) -> str:
        return validate_gke_image(image)

    def backup_store(self) -> BackupObjectStore | None:
        settings = self.settings
        # Merely knowing a bucket and GSA must never expose a non-functional
        # backup: the platform marks the broker-verified binding ready first.
        if not settings.kubernetes_gcs_backup_ready:
            return None
        return gcs_backup_store(
            bucket=settings.kubernetes_backup_gcs_bucket,
            service_account=settings.kubernetes_backup_gcp_service_account,
            project_id=settings.gcp_project_id,
        )

    def backup_identity_binder(self) -> BackupIdentityBinder | None:
        if not self.settings.kubernetes_gcs_backup_ready:
            return None
        return HttpBackupIdentityBroker(
            base_url=self.settings.kubernetes_backup_identity_broker_url,
        )

    def accounting_node_hostname(self) -> str | None:
        # GKE places Pods itself; instances anchor to an accounting-only node.
        return "gke-runtime"

    def _backup_runtime_fields(self) -> dict[str, Any]:
        settings = self.settings
        ready = settings.kubernetes_gcs_backup_ready
        return {
            **static_s3_runtime_fields(settings),
            "backup_gcs_bucket": settings.kubernetes_backup_gcs_bucket if ready else "",
            "backup_gcp_service_account": (
                settings.kubernetes_backup_gcp_service_account if ready else ""
            ),
            "backup_gcp_project_id": settings.gcp_project_id if ready else "",
        }

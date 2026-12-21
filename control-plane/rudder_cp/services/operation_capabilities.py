"""Which service operations the active runtime can actually carry out.

An operation request writes durable intent. Something must later reconcile
that intent, or the audit row stays ``pending`` forever:

* ``rollback`` is applied by ``operation_dispatch.reconcile_pending_rollbacks``
  on every runtime. On Kubernetes it moves the stable Ingress of an imported
  service, so it needs the service's GitHub-import mapping there.
* every other kind is applied only by an imported Kubernetes release
  (``operation_dispatch.queue_pending_operation_reconciliations`` followed by
  ``deploy._deploy_imported_kubernetes``). The Docker runtime never applies
  them, and the Kubernetes runtime only for services of a GitHub-imported graph.
* ``restore`` has no implementation on any runtime.

The capability flags shown to the dashboard and the 422 refusals of the request
endpoints are both derived from this module, so they cannot disagree.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    GitHubImportService,
    OperationKind,
    Service,
    ServiceKind,
    ServiceManagedCapabilities,
)

DOCKER_RUNTIME_REASON = (
    "The Docker runtime does not apply service operations; only restoring an "
    "immutable release takes effect there. Change replicas and limits in the "
    "service settings, or run the control plane with RUDDER_RUNTIME=kubernetes."
)
NOT_IMPORTED_REASON = (
    "The Kubernetes runtime applies service operations only to services from a "
    "GitHub import, and this service was not imported, so nothing would ever "
    "reconcile the request. Import the repository with GitHub import."
)
RESTORE_REASON = (
    "Restore is not available: Rudder takes PostgreSQL backups but has no "
    "recovery-cluster cutover yet. Recover a backup into a new CloudNativePG "
    "cluster with the operator procedure in docs/phases/phase-3.md "
    "(Database restore drill)."
)
CNPG_REASON = (
    "Read replicas, storage expansion and backups require a catalog-managed "
    "PostgreSQL primary on Kubernetes with CloudNativePG enabled "
    "(RUDDER_KUBERNETES_POSTGRES_OPERATOR=cloudnativepg)."
)
BACKUP_TARGET_REASON = (
    "Backups require a configured backup destination "
    "(an S3-compatible bucket, or a verified GCS, S3 or Azure identity)."
)
APP_ONLY_REASON = "This operation requires an application service."
NO_JOB_COMMANDS_REASON = (
    "No one-off or scheduled commands are approved by this service's template."
)

_APP_ONLY = frozenset(
    {
        OperationKind.AUTOSCALING,
        OperationKind.PLACEMENT,
        OperationKind.ROLLOUT,
        OperationKind.SCHEDULE,
        OperationKind.JOB,
        OperationKind.ROLLBACK,
    }
)
_CNPG_KINDS = frozenset(
    {OperationKind.BACKUP, OperationKind.READ_REPLICA, OperationKind.STORAGE}
)


@dataclass(frozen=True)
class Support:
    available: bool
    reason: str | None = None


_OK = Support(True)


def kubernetes_operations_supported(session: Session, service: Service) -> bool:
    """The single predicate for "the Kubernetes runtime reconciles this service's operations".

    Today only a service in a GitHub-imported graph is released, and therefore
    reconciled, by the Kubernetes runtime. When directly created services gain
    a Kubernetes release path, widen this function; the capability flags, the
    422 refusals and the worker's pending-intent sweep all follow it.
    """
    return (
        session.exec(
            select(GitHubImportService.id).where(GitHubImportService.service_id == service.id)
        ).first()
        is not None
    )


def _capabilities(session: Session, service: Service) -> ServiceManagedCapabilities | None:
    return session.exec(
        select(ServiceManagedCapabilities).where(
            ServiceManagedCapabilities.service_id == service.id
        )
    ).first()


def _runtime_reason(kind: OperationKind, settings: Settings, *, supported: bool) -> str | None:
    """``supported`` is :func:`kubernetes_operations_supported` for the service."""
    if kind is OperationKind.RESTORE:
        return RESTORE_REASON
    if kind is OperationKind.ROLLBACK:
        return NOT_IMPORTED_REASON if settings.runtime == "kubernetes" and not supported else None
    if settings.runtime != "kubernetes":
        return DOCKER_RUNTIME_REASON
    return None if supported else NOT_IMPORTED_REASON


def reconcile_blocker(
    session: Session, service: Service, settings: Settings, kind: OperationKind
) -> str | None:
    """Why the active runtime would never reconcile ``kind`` for ``service``.

    Only the runtime boundary is checked here. Service-kind, engine and
    allowlist validation stay in ``services.operations`` with their existing
    messages.
    """
    return _runtime_reason(
        kind, settings, supported=kubernetes_operations_supported(session, service)
    )


def _cnpg_blocker(
    capabilities: ServiceManagedCapabilities | None, settings: Settings
) -> str | None:
    if not (
        capabilities is not None
        and capabilities.database_engine == "postgres"
        and capabilities.data_role == "primary"
        and capabilities.source == "catalog"
        and settings.kubernetes_postgres_operator == "cloudnativepg"
    ):
        return CNPG_REASON
    return None


def operation_support(
    session: Session, service: Service, settings: Settings
) -> dict[OperationKind, Support]:
    """Availability and the reason for every operation kind on this service."""
    supported = kubernetes_operations_supported(session, service)
    capabilities = _capabilities(session, service)
    support: dict[OperationKind, Support] = {}
    for kind in OperationKind:
        # Runtime boundary first: it is the reason nothing would happen at all.
        runtime_reason = _runtime_reason(kind, settings, supported=supported)
        if runtime_reason is not None:
            support[kind] = Support(False, runtime_reason)
            continue
        if kind in _APP_ONLY and service.kind is not ServiceKind.APP:
            support[kind] = Support(False, APP_ONLY_REASON)
            continue
        if kind in {OperationKind.JOB, OperationKind.SCHEDULE} and not (
            capabilities is not None and capabilities.allowed_job_commands
        ):
            support[kind] = Support(False, NO_JOB_COMMANDS_REASON)
            continue
        if kind in _CNPG_KINDS:
            cnpg_reason = _cnpg_blocker(capabilities, settings)
            if cnpg_reason is not None:
                support[kind] = Support(False, cnpg_reason)
                continue
            if kind is OperationKind.BACKUP and not settings.kubernetes_backup_configured:
                support[kind] = Support(False, BACKUP_TARGET_REASON)
                continue
        support[kind] = _OK
    return support

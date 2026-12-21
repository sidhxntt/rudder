"""Which service operations the active runtime can actually carry out.

An operation request writes durable intent. Something must later reconcile
that intent, or the audit row stays ``pending`` forever:

* ``rollback`` is applied by ``operation_dispatch.reconcile_pending_rollbacks``
  on every runtime. On Kubernetes it moves the stable Ingress (and a
  standalone service's stable private name) of the service.
* every other kind is applied only by a Kubernetes release
  (``operation_dispatch.queue_pending_operation_reconciliations`` followed by
  ``deploy._release_on_kubernetes``): the application release of a
  GitHub-imported graph for its members, or the service's own release for a
  directly created (standalone) service. The Docker runtime never applies
  them. On Kubernetes only a service the runtime refuses to release (see
  ``kubernetes_releases.kubernetes_release_refusal``) is unsupported.
* ``restore`` has no implementation on any runtime.

The capability flags shown to the dashboard and the 422 refusals of the request
endpoints are both derived from this module, so they cannot disagree.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    OperationKind,
    Service,
    ServiceKind,
    ServiceManagedCapabilities,
)
from rudder_cp.services import kubernetes_releases

DOCKER_RUNTIME_REASON = (
    "The Docker runtime does not apply service operations; only restoring an "
    "immutable release takes effect there. Change replicas and limits in the "
    "service settings, or run the control plane with RUDDER_RUNTIME=kubernetes."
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


def kubernetes_operations_blocker(
    session: Session, service: Service, settings: Settings
) -> str | None:
    """The single predicate for "the Kubernetes runtime reconciles this service's operations".

    None when it does: a member of a GitHub-imported graph (through its
    application's release) or a standalone service (through its own release).
    Otherwise the reason the runtime refuses to release the service. The
    capability flags, the 422 refusals and the worker's pending-intent sweep
    all follow it.
    """
    return kubernetes_releases.kubernetes_operations_blocker(session, service, settings)


def kubernetes_operations_supported(
    session: Session, service: Service, settings: Settings
) -> bool:
    return kubernetes_operations_blocker(session, service, settings) is None


def _capabilities(session: Session, service: Service) -> ServiceManagedCapabilities | None:
    return session.exec(
        select(ServiceManagedCapabilities).where(
            ServiceManagedCapabilities.service_id == service.id
        )
    ).first()


def _runtime_reason(
    kind: OperationKind, settings: Settings, *, blocker: str | None
) -> str | None:
    """``blocker`` is :func:`kubernetes_operations_blocker` for the service."""
    if kind is OperationKind.RESTORE:
        return RESTORE_REASON
    if kind is OperationKind.ROLLBACK:
        return blocker if settings.runtime == "kubernetes" else None
    if settings.runtime != "kubernetes":
        return DOCKER_RUNTIME_REASON
    return blocker


def reconcile_blocker(
    session: Session, service: Service, settings: Settings, kind: OperationKind
) -> str | None:
    """Why the active runtime would never reconcile ``kind`` for ``service``.

    Only the runtime boundary is checked here. Service-kind, engine and
    allowlist validation stay in ``services.operations`` with their existing
    messages.
    """
    return _runtime_reason(kind, settings, blocker=_blocker(session, service, settings))


def _blocker(session: Session, service: Service, settings: Settings) -> str | None:
    if settings.runtime != "kubernetes":
        return None
    return kubernetes_operations_blocker(session, service, settings)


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
    blocker = _blocker(session, service, settings)
    capabilities = _capabilities(session, service)
    support: dict[OperationKind, Support] = {}
    for kind in OperationKind:
        # Runtime boundary first: it is the reason nothing would happen at all.
        runtime_reason = _runtime_reason(kind, settings, blocker=blocker)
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

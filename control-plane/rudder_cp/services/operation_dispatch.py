"""Dispatch persisted operation intent without ever rebuilding source code.

The API only writes durable desired state.  This worker-side bridge turns that
state into either an immutable-image reconciliation candidate or an instant
rollback of an already healthy immutable deployment.  It deliberately has no
builder dependency: a manual scale, HPA, schedule, or resource change must not
checkout a repository or produce a second image.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    GitHubImport,
    GitHubImportService,
    OperationKind,
    OperationStatus,
    Service,
    ServiceOperation,
    ServiceOperationsState,
)
from rudder_cp.models.base import utc_now
from rudder_cp.services.kubernetes_releases import is_standalone
from rudder_cp.services.operation_capabilities import reconcile_blocker
from rudder_cp.services.rollbacks import restore_immutable_deployment

# Operations that only change a CloudNativePG Cluster (its Backup objects, its
# instance count, its storage). On Kubernetes they are reconciled in place by
# ``services.data_operations`` and never re-release the application.
DATA_OPERATION_KINDS = frozenset(
    {OperationKind.BACKUP, OperationKind.READ_REPLICA, OperationKind.STORAGE}
)
# ``Deployment.reason`` of a re-release that applies pending operations.
OPERATIONS_RELEASE_REASON = "operations"


def pending_operation_kinds(session: Session, service_id: UUID) -> set[OperationKind]:
    """Kinds of the service's pending or progressing non-rollback operations."""
    return set(
        session.exec(
            select(ServiceOperation.kind).where(
                ServiceOperation.service_id == service_id,
                ServiceOperation.status.in_(  # type: ignore[attr-defined]
                    [OperationStatus.PENDING, OperationStatus.PROGRESSING]
                ),
                ServiceOperation.kind != OperationKind.ROLLBACK,
            )
        ).all()
    )


def pending_operations_are_data_only(session: Session, service_id: UUID) -> bool:
    kinds = pending_operation_kinds(session, service_id)
    return bool(kinds) and kinds <= DATA_OPERATION_KINDS


def fail_unreconcilable_operations(session: Session, *, settings: Settings) -> int:
    """Close pending intent that the active runtime will never apply.

    The request endpoints now refuse such operations, but rows accepted
    earlier (or before a runtime switch) would otherwise stay ``pending``
    forever. On the Docker runtime they also kept the service's
    ``pending_reconciliation`` flag set, so an imported app was redeployed on
    every worker tick. Each row is failed with the same reason the API gives;
    nothing is deleted.
    """
    rows = session.exec(
        select(ServiceOperation).where(
            ServiceOperation.status == OperationStatus.PENDING,
            ServiceOperation.kind != OperationKind.ROLLBACK,
        )
    ).all()
    failed_by_service: dict[UUID, set[str]] = {}
    for operation in rows:
        service = session.get(Service, operation.service_id)
        if service is None:
            continue
        reason = reconcile_blocker(session, service, settings, operation.kind)
        if reason is None:
            continue
        operation.status = OperationStatus.FAILED
        operation.observed = {"status": "failed", "reason": reason}
        operation.error_message = reason
        operation.completed_at = datetime.now(UTC)
        session.add(operation)
        failed_by_service.setdefault(operation.service_id, set()).add(str(operation.id))

    for service_id, failed_ids in failed_by_service.items():
        still_pending = session.exec(
            select(ServiceOperation.id).where(
                ServiceOperation.service_id == service_id,
                ServiceOperation.status.in_(  # type: ignore[attr-defined]
                    [OperationStatus.PENDING, OperationStatus.PROGRESSING]
                ),
                ServiceOperation.id.not_in(  # type: ignore[attr-defined]
                    [UUID(value) for value in failed_ids]
                ),
            )
        ).first()
        state = session.exec(
            select(ServiceOperationsState).where(ServiceOperationsState.service_id == service_id)
        ).first()
        if state is None or still_pending is not None:
            continue
        desired = dict(state.desired)
        backups = desired.get("backups")
        # A backup is a one-shot action; a failed one must not run later.
        if isinstance(backups, dict) and backups.get("operation_id") in failed_ids:
            desired.pop("backups")
        state.desired = desired
        state.pending_reconciliation = False
        state.observed = {
            **state.observed,
            "reconciliation": {
                "pending": False,
                "applied_version": state.version,
                "status": "failed",
            },
        }
        state.updated_at = utc_now()
        session.add(state)
    if failed_by_service:
        session.commit()
    return sum(len(ids) for ids in failed_by_service.values())


async def reconcile_pending_rollbacks(session: Session, *, settings: Settings) -> int:
    """Restore requested immutable deployments without a build or a restart."""
    rows = session.exec(
        select(ServiceOperation).where(
            ServiceOperation.kind == OperationKind.ROLLBACK,
            ServiceOperation.status.in_(  # type: ignore[attr-defined]
                [OperationStatus.PENDING, OperationStatus.PROGRESSING]
            ),
        )
    ).all()
    completed = 0
    for operation in rows:
        target_raw = operation.requested.get("deployment_id")
        try:
            target_id = UUID(str(target_raw))
            deployment = await restore_immutable_deployment(
                session, deployment_id=target_id, settings=settings
            )
        except Exception as exc:
            operation.status = OperationStatus.FAILED
            operation.observed = {"status": "failed", "mechanism": "immutable_route_restore"}
            operation.error_message = str(exc)
        else:
            operation.status = OperationStatus.HEALTHY
            operation.observed = {
                "status": "healthy",
                "deployment_id": str(deployment.id),
                "image_tag": deployment.image_tag,
                "mechanism": "immutable_route_restore",
            }
            operation.error_message = None
        operation.completed_at = datetime.now(UTC)
        session.add(operation)
        state = session.exec(
            select(ServiceOperationsState).where(
                ServiceOperationsState.service_id == operation.service_id
            )
        ).first()
        if state is not None:
            state.pending_reconciliation = False
            state.observed = {
                **state.observed,
                "reconciliation": {
                    "pending": False,
                    "applied_version": state.version,
                    "status": operation.status.value,
                },
            }
            state.updated_at = utc_now()
            session.add(state)
        completed += 1
    if completed:
        session.commit()
    return completed


def queue_pending_operation_reconciliations(
    session: Session, *, settings: Settings | None = None
) -> list[UUID]:
    """Queue one immutable-image release per release owner with pending intent.

    Imported graph members share their import's app deployment.  Coalescing
    pending intent by owner prevents three edits (for example scale +
    resources + HPA) from producing three source builds or competing
    candidate releases. On the Kubernetes runtime a standalone service is its
    own release owner; the Docker runtime does not apply operations to it.

    Data operations (backup, read replicas, storage) never queue a release on
    Kubernetes: ``services.data_operations`` reconciles the CloudNativePG
    Cluster in place. A release queued here records ``reason="operations"``
    so the deploy history labels it instead of showing a duplicate row.
    """
    states = session.exec(
        select(ServiceOperationsState).where(ServiceOperationsState.pending_reconciliation.is_(True))
    ).all()
    queued: list[UUID] = []
    seen_apps: set[UUID] = set()
    for state in states:
        if (
            settings is not None
            and settings.runtime == "kubernetes"
            and pending_operations_are_data_only(session, state.service_id)
        ):
            continue
        owner_id = release_owner(session, state.service_id, settings=settings)
        if owner_id is None or owner_id in seen_apps:
            continue
        seen_apps.add(owner_id)

        # Rollbacks move the existing live pointer and are handled above. They
        # must never become a new candidate deployment.
        pending_non_rollback = session.exec(
            select(ServiceOperation).where(
                ServiceOperation.service_id == state.service_id,
                ServiceOperation.status.in_(  # type: ignore[attr-defined]
                    [OperationStatus.PENDING, OperationStatus.PROGRESSING]
                ),
                ServiceOperation.kind != OperationKind.ROLLBACK,
            )
        ).first()
        if pending_non_rollback is None:
            continue

        in_flight = session.exec(
            select(Deployment).where(
                Deployment.service_id == owner_id,
                Deployment.status.in_(  # type: ignore[attr-defined]
                    [DeploymentStatus.QUEUED, DeploymentStatus.BUILDING, DeploymentStatus.DEPLOYING]
                ),
            )
        ).first()
        if in_flight is not None:
            continue
        source = session.exec(
            select(Deployment)
            .where(
                Deployment.service_id == owner_id,
                Deployment.status == DeploymentStatus.LIVE,
                Deployment.image_tag.is_not(None),  # type: ignore[union-attr]
            )
            .order_by(Deployment.became_live_at.desc(), Deployment.created_at.desc())
        ).first()
        if source is None or not source.image_tag:
            # No immutable artifact exists yet. Leave the intent pending until
            # the user performs the first source deployment.
            continue
        candidate = Deployment(
            service_id=owner_id,
            status=DeploymentStatus.QUEUED,
            image_tag=source.image_tag,
            commit_sha=source.commit_sha,
            reason=OPERATIONS_RELEASE_REASON,
        )
        session.add(candidate)
        session.flush()
        queued.append(candidate.id)
    if queued:
        session.commit()
    return queued


def release_owner(
    session: Session, service_id: UUID, *, settings: Settings | None
) -> UUID | None:
    """The service whose deployment releases ``service_id``'s pending intent."""
    mapping = session.exec(
        select(GitHubImportService).where(GitHubImportService.service_id == service_id)
    ).first()
    if mapping is not None:
        imported = session.get(GitHubImport, mapping.github_import_id)
        return imported.app_service_id if imported is not None else None
    if settings is None or settings.runtime != "kubernetes":
        return None
    service = session.get(Service, service_id)
    if service is None or not is_standalone(session, service):
        return None
    return service.id

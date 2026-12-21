"""Reconcile database operations in place, without re-releasing the application.

A backup, a read-replica count or a storage size only changes the
CloudNativePG Cluster of a catalog PostgreSQL service (and its Backup /
ScheduledBackup objects). Re-releasing the application for that, as every
other operation does, added a duplicate deployment for the same commit and
restarted workloads that had nothing to do with the request.

On the Kubernetes runtime the worker therefore reconciles a service whose
pending operations are all data operations
(``operation_dispatch.DATA_OPERATION_KINDS``) directly:

1. find the release owner's live deployment (the imported application, or the
   standalone service itself); with none, the intent waits for the first
   release, which applies it;
2. describe the member exactly as that live release does
   (``deploy.imported_members_builder`` / ``deploy.standalone_members_builder``);
3. apply only its CloudNativePG Cluster
   (``KubernetesRuntime.reconcile_managed_postgres``) and wait for readiness;
4. record the observed outcome on the operation rows
   (``operation_reconciler.reconcile_runtime_operations``).

No Deployment row is created, no image is built and no Ingress moves. The
owner's deploy lock is held, so this never races a release of the same graph.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from uuid import UUID

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Environment,
    GitHubImport,
    Service,
    ServiceOperationsState,
)
from rudder_cp.runtime.kubernetes import KubernetesRuntime
from rudder_cp.runtime.models import dns_label
from rudder_cp.runtime.targets import (
    backup_identity_broker_from,
    load_kubernetes_client,
    runtime_settings_from,
)
from rudder_cp.services.deploy import (
    imported_members_builder,
    standalone_members_builder,
)
from rudder_cp.services.kubernetes_namespace import environment_namespace
from rudder_cp.services.locks import service_deploy_lock
from rudder_cp.services.operation_dispatch import (
    pending_operations_are_data_only,
    release_owner,
)
from rudder_cp.services.operation_reconciler import (
    mark_runtime_operations_failed,
    mark_runtime_operations_progressing,
    reconcile_runtime_operations,
)

log = logging.getLogger("rudder_cp.data_operations")

_IN_FLIGHT = [DeploymentStatus.QUEUED, DeploymentStatus.BUILDING, DeploymentStatus.DEPLOYING]


async def reconcile_pending_data_operations(
    session: Session, *, engine: Engine, settings: Settings
) -> int:
    """Apply every pending data-only operation intent in place.

    Returns how many services were reconciled (successfully or not).
    """
    if settings.runtime != "kubernetes":
        return 0
    states = session.exec(
        select(ServiceOperationsState).where(
            ServiceOperationsState.pending_reconciliation.is_(True)  # type: ignore[attr-defined]
        )
    ).all()
    service_ids = [
        state.service_id
        for state in states
        if pending_operations_are_data_only(session, state.service_id)
    ]
    reconciled = 0
    for service_id in service_ids:
        owner_id = release_owner(session, service_id, settings=settings)
        if owner_id is None:
            continue
        async with service_deploy_lock(engine, owner_id) as acquired:
            if not acquired:
                # A release of this graph is running; retry on a later tick.
                continue
            if await _reconcile_one(session, service_id, owner_id, settings=settings):
                reconciled += 1
    return reconciled


async def _reconcile_one(
    session: Session, service_id: UUID, owner_id: UUID, *, settings: Settings
) -> bool:
    owner = session.get(Service, owner_id)
    if owner is None:
        return False
    in_flight = session.exec(
        select(Deployment.id).where(
            Deployment.service_id == owner_id,
            Deployment.status.in_(_IN_FLIGHT),  # type: ignore[attr-defined]
        )
    ).first()
    if in_flight is not None:
        # The queued release applies the same desired state.
        return False
    live = session.exec(
        select(Deployment)
        .where(
            Deployment.service_id == owner_id,
            Deployment.status == DeploymentStatus.LIVE,
            Deployment.image_tag.is_not(None),  # type: ignore[union-attr]
        )
        .order_by(Deployment.became_live_at.desc())  # type: ignore[union-attr]
    ).first()
    if live is None:
        # Nothing is running yet; the first release applies the intent.
        return False

    imported = session.exec(
        select(GitHubImport).where(GitHubImport.app_service_id == owner_id)
    ).first()
    if imported is not None:
        project_id = imported.project_id
        build_members = imported_members_builder(
            live, owner, imported, session=session, settings=settings
        )
    else:
        environment = session.get(Environment, owner.environment_id)
        if environment is None:
            return False
        project_id = environment.project_id
        build_members = standalone_members_builder(live, owner, session=session)

    api = None
    try:
        built = await build_members(None)
        member = next(
            (spec for release_member, spec in built if release_member.service_id == service_id),
            None,
        )
        if member is None or member.managed_database_engine != "postgres":
            raise ValueError(
                "Backups, read replicas and storage are reconciled only for a "
                "catalog-managed PostgreSQL service in a live release."
            )
        mark_runtime_operations_progressing(session, service_ids=[service_id])
        namespace = dns_label(environment_namespace(settings, owner.environment_id))
        api = await load_kubernetes_client(settings)
        runtime = KubernetesRuntime(
            api,
            runtime_settings_from(settings),
            backup_identity_broker=backup_identity_broker_from(settings),
        )
        observed = await runtime.reconcile_managed_postgres(
            namespace,
            member,
            project_id=str(project_id),
            environment_id=str(owner.environment_id),
        )
    except Exception as exc:  # noqa: BLE001 - recorded on the operation rows
        log.warning("in-place data operation for %s failed: %s", service_id, exc)
        session.rollback()
        mark_runtime_operations_failed(
            session,
            service_ids=[service_id],
            reason=f"Could not apply the database operation in place: {exc}",
        )
        return True
    finally:
        if api is not None:
            with suppress(Exception):
                await api.close()
    reconcile_runtime_operations(session, service_id=service_id, runtime_observed=observed)
    return True

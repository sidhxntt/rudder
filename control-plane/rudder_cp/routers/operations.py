"""Protected endpoints for durable Kubernetes service-operation intent."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response, status
from sqlmodel import Session

from rudder_cp.config import Settings, get_settings
from rudder_cp.db import get_session
from rudder_cp.models import OperationKind, User
from rudder_cp.routers.auth import CurrentUser
from rudder_cp.schemas.common import InvalidRequestError, error_responses, translate_errors
from rudder_cp.schemas.operations import (
    AutoscalingRequest,
    BackupRequest,
    CronJobRequest,
    ObservabilityRequest,
    OneOffJobRequest,
    PlacementRequest,
    ReadReplicaRequest,
    ResourceRequest,
    RollbackRequest,
    RolloutRequest,
    ScaleOperationRequest,
    ServiceOperationCapabilitiesRead,
    ServiceOperationRead,
    ServiceOperationsEnvelope,
    ServiceOperationsStateRead,
    StorageResizeRequest,
)
from rudder_cp.services import operation_capabilities
from rudder_cp.services import operations as operation_ops

router = APIRouter(tags=["service-operations"])
SessionDep = Annotated[Session, Depends(get_session)]
IdempotencyKey = Annotated[
    str,
    Header(alias="Idempotency-Key", min_length=1, max_length=256),
]


def _dump(payload: object) -> dict[str, object]:
    # Pydantic's JSON mode makes UUIDs and tuples safe to persist in JSON.
    return payload.model_dump(mode="json")  # type: ignore[union-attr]


def _state_read(state: object) -> ServiceOperationsStateRead:
    return ServiceOperationsStateRead.model_validate(state)


def _require_supported(
    session: Session,
    *,
    service_id: UUID,
    user: User,
    settings: Settings,
    kind: OperationKind,
    data_operation: bool = False,
) -> None:
    """Refuse a request that the active runtime would never reconcile.

    Accepting it would leave a ``pending`` audit row forever. UI capability
    flags come from the same ``operation_capabilities`` module, so the API
    and the dashboard cannot disagree. For ordinary kinds only the runtime
    boundary is checked here; service-kind and allowlist validation keep
    their existing messages in ``services.operations``. Data operations also
    need the operator and backup target, checked in full.
    """
    with translate_errors():
        service = operation_ops.get_service(session, service_id, owner_id=user.id)
    if data_operation:
        reason = operation_capabilities.operation_support(session, service, settings)[kind].reason
    else:
        reason = operation_capabilities.reconcile_blocker(session, service, settings, kind)
    if reason is not None:
        raise InvalidRequestError(
            reason,
            details={
                "service_id": str(service_id),
                "kind": kind.value,
                "runtime": settings.runtime,
            },
        )


_DATA_INTENT_KINDS = {
    "backups": OperationKind.BACKUP,
    "read_replicas": OperationKind.READ_REPLICA,
    "storage": OperationKind.STORAGE,
    "restore": OperationKind.RESTORE,
}


def _version_from_if_match(value: str) -> int:
    try:
        version = int(value.strip().strip('"'))
    except ValueError as exc:
        from rudder_cp.schemas.common import InvalidRequestError

        raise InvalidRequestError("If-Match must contain an operations state version") from exc
    if version < 0:
        from rudder_cp.schemas.common import InvalidRequestError

        raise InvalidRequestError("If-Match must contain a non-negative state version")
    return version


async def _submit(
    session: Session,
    *,
    service_id: UUID,
    kind: OperationKind,
    payload: object,
    idempotency_key: str,
    database_only: bool = False,
    user: User,
    settings: Settings,
) -> ServiceOperationRead:
    _require_supported(
        session,
        service_id=service_id,
        user=user,
        settings=settings,
        kind=kind,
        data_operation=database_only,
    )
    with translate_errors():
        operation = operation_ops.create_operation(
            session,
            service_id=service_id,
            kind=kind,
            requested=_dump(payload),
            idempotency_key=idempotency_key,
            database_only=database_only,
            owner_id=user.id,
        )
    return ServiceOperationRead.model_validate(operation)


@router.get(
    "/services/{service_id}/operations",
    response_model=ServiceOperationsEnvelope | list[ServiceOperationRead],
    responses=error_responses(404, 422),
    operation_id="list_service_operations",
)
async def list_service_operations(
    service_id: UUID,
    session: SessionDep,
    user: CurrentUser,
    response: Response,
    format: Literal["envelope", "list"] = "list",
    settings: Annotated[Settings, Depends(get_settings)] = None,
) -> ServiceOperationsEnvelope | list[ServiceOperationRead]:
    with translate_errors():
        rows = operation_ops.list_operations(session, service_id, owner_id=user.id)
        state = operation_ops.get_operations_state(session, service_id, owner_id=user.id)
    history = [ServiceOperationRead.model_validate(row) for row in rows]
    response.headers["ETag"] = f'"{state.version}"'
    if format == "list":
        return history
    capabilities = operation_ops.get_managed_capabilities(
        session, service_id, owner_id=user.id
    )
    active = settings or get_settings()
    service = operation_ops.get_service(session, service_id, owner_id=user.id)
    support = operation_capabilities.operation_support(session, service, active)
    # One flag per dashboard control, each with the reason it is off. Every
    # flag is derived from the same table the request endpoints enforce, so a
    # control is never offered for a request that would be refused or would
    # stay pending forever.
    flags = {
        "operations": support[OperationKind.CONFIGURE],
        "rollback": support[OperationKind.ROLLBACK],
        "jobs": support[OperationKind.JOB],
        "backup": support[OperationKind.BACKUP],
        "restore": support[OperationKind.RESTORE],
        "read_replicas": support[OperationKind.READ_REPLICA],
        "storage_expansion": support[OperationKind.STORAGE],
    }
    return ServiceOperationsEnvelope(
        **_state_read(state).model_dump(),
        capabilities=ServiceOperationCapabilitiesRead(
            database_engine=capabilities.database_engine if capabilities else None,
            data_role=capabilities.data_role if capabilities else None,
            operations_available=flags["operations"].available,
            rollback_available=flags["rollback"].available,
            job_commands_available=flags["jobs"].available,
            storage_expansion_available=flags["storage_expansion"].available,
            # Restore is always false: a safe physical recovery needs a new
            # recovery cluster and an explicit cutover, not an in-place
            # overwrite of a live primary.
            backup_restore_available=False,
            backup_available=flags["backup"].available,
            restore_available=False,
            read_replicas_available=flags["read_replicas"].available,
            unavailable_reasons={
                name: flag.reason
                for name, flag in flags.items()
                if not flag.available and flag.reason is not None
            },
        ),
        history=history,
    )


@router.patch(
    "/services/{service_id}/operations",
    response_model=ServiceOperationsStateRead,
    responses=error_responses(404, 409, 422),
    operation_id="update_service_operations",
)
async def update_service_operations(
    service_id: UUID,
    payload: dict[str, Any],
    if_match: Annotated[str, Header(alias="If-Match", min_length=1)],
    session: SessionDep,
    user: CurrentUser,
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationsStateRead:
    _require_supported(
        session, service_id=service_id, user=user, settings=settings, kind=OperationKind.CONFIGURE
    )
    for field, kind in _DATA_INTENT_KINDS.items():
        if field in payload:
            _require_supported(
                session,
                service_id=service_id,
                user=user,
                settings=settings,
                kind=kind,
                data_operation=True,
            )
    with translate_errors():
        state = operation_ops.update_operations_intent(
            session,
            service_id=service_id,
            owner_id=user.id,
            changes=payload,
            expected_version=_version_from_if_match(if_match),
        )
    response.headers["ETag"] = f'"{state.version}"'
    return _state_read(state)


@router.post(
    "/services/{service_id}/operations/scale",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_scale(
    service_id: UUID,
    payload: ScaleOperationRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    _require_supported(
        session, service_id=service_id, user=user, settings=settings, kind=OperationKind.SCALE
    )
    with translate_errors():
        service = operation_ops.get_service(session, service_id, owner_id=user.id)
        requested = operation_ops.normalize_scale_request(session, service, payload)
        operation = operation_ops.create_operation(
            session,
            service_id=service_id,
            kind=OperationKind.SCALE,
            requested=requested,
            idempotency_key=idempotency_key,
            owner_id=user.id,
        )
    return ServiceOperationRead.model_validate(operation)


@router.post(
    "/services/{service_id}/operations/resources",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_resources(
    service_id: UUID,
    payload: ResourceRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.RESOURCES,
        payload=payload,
        idempotency_key=idempotency_key,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/autoscaling",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_autoscaling(
    service_id: UUID,
    payload: AutoscalingRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.AUTOSCALING,
        payload=payload,
        idempotency_key=idempotency_key,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/placement",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_placement(
    service_id: UUID,
    payload: PlacementRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.PLACEMENT,
        payload=payload,
        idempotency_key=idempotency_key,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/rollout",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_rollout(
    service_id: UUID,
    payload: RolloutRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.ROLLOUT,
        payload=payload,
        idempotency_key=idempotency_key,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/rollback",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_rollback(
    service_id: UUID,
    payload: RollbackRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    """Record rollback intent only; the immutable deployment switch is a later reconciler action."""
    _require_supported(
        session, service_id=service_id, user=user, settings=settings, kind=OperationKind.ROLLBACK
    )
    with translate_errors():
        service = operation_ops.get_service(session, service_id, owner_id=user.id)
        requested = operation_ops.normalize_rollback_request(
            session, service=service, deployment_id=payload.deployment_id
        )
        operation = operation_ops.create_operation(
            session,
            service_id=service_id,
            kind=OperationKind.ROLLBACK,
            requested=requested,
            idempotency_key=idempotency_key,
            owner_id=user.id,
        )
    return ServiceOperationRead.model_validate(operation)


@router.post(
    "/services/{service_id}/operations/backups",
    include_in_schema=False,
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
@router.post(
    "/services/{service_id}/operations/data/backups",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_backup(
    service_id: UUID,
    payload: BackupRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.BACKUP,
        payload=payload,
        idempotency_key=idempotency_key,
        database_only=True,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/restores",
    include_in_schema=False,
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
@router.post(
    "/services/{service_id}/operations/data/restore",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_restore(
    service_id: UUID,
    session: SessionDep,
    user: CurrentUser,
) -> ServiceOperationRead:
    """Refuse every restore request with the reason.

    Backups can be configured and verified (see the Kind restore drill), but
    Rudder has no recovery-cluster cutover, so a request is always refused
    rather than overwriting a live primary.

    The body (``RestoreRequest``) and ``Idempotency-Key`` are deliberately not
    parameters here: validating them first would answer a malformed request
    with a generic validation error instead of this explanation. Authentication
    and service ownership are still enforced before the refusal.
    """
    with translate_errors():
        operation_ops.get_service(session, service_id, owner_id=user.id)
    raise InvalidRequestError(
        "Restore is not available: Rudder takes PostgreSQL backups but has no "
        "recovery-cluster cutover yet. Recover a backup into a new CloudNativePG "
        "cluster with the operator procedure in docs/phases/phase-3.md "
        "(Database restore drill)."
    )


@router.post(
    "/services/{service_id}/operations/read-replicas",
    include_in_schema=False,
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
@router.post(
    "/services/{service_id}/operations/data/read-replicas",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_read_replica(
    service_id: UUID,
    payload: ReadReplicaRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.READ_REPLICA,
        payload=payload,
        idempotency_key=idempotency_key,
        database_only=True,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/storage",
    include_in_schema=False,
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
@router.post(
    "/services/{service_id}/operations/data/storage",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_storage(
    service_id: UUID,
    payload: StorageResizeRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.STORAGE,
        payload=payload,
        idempotency_key=idempotency_key,
        database_only=True,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/schedules",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_schedule(
    service_id: UUID,
    payload: CronJobRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.SCHEDULE,
        payload=payload,
        idempotency_key=idempotency_key,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/jobs",
    include_in_schema=False,
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
@router.post(
    "/services/{service_id}/operations/jobs/run",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_job(
    service_id: UUID,
    payload: OneOffJobRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.JOB,
        payload=payload,
        idempotency_key=idempotency_key,
        user=user,
        settings=settings,
    )


@router.post(
    "/services/{service_id}/operations/observability",
    status_code=202,
    response_model=ServiceOperationRead,
    responses=error_responses(404, 409, 422),
)
async def request_observability(
    service_id: UUID,
    payload: ObservabilityRequest,
    idempotency_key: IdempotencyKey,
    session: SessionDep,
    user: CurrentUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ServiceOperationRead:
    return await _submit(
        session,
        service_id=service_id,
        kind=OperationKind.OBSERVABILITY,
        payload=payload,
        idempotency_key=idempotency_key,
        user=user,
        settings=settings,
    )


@router.delete(
    "/services/{service_id}/operations/schedules/{operation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=error_responses(404),
)
async def delete_schedule(
    service_id: UUID,
    operation_id: UUID,
    session: SessionDep,
    user: CurrentUser,
) -> None:
    with translate_errors():
        operation_ops.delete_schedule(
            session,
            service_id=service_id,
            operation_id=operation_id,
            owner_id=user.id,
        )

"""API endpoints for node management.
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlmodel import Session

from rudder_cp.config import Settings, get_settings
from rudder_cp.db import get_session
from rudder_cp.routers.auth import CurrentUser
from rudder_cp.schemas.nodes import (
    HeartbeatRequest,
    InstanceRead,
    NodeRead,
    NodeReadWithInstances,
    NodeRegistrationRequest,
)
from rudder_cp.services import nodes as node_service

router = APIRouter(prefix="/nodes", tags=["nodes"])
SessionDep = Annotated[Session, Depends(get_session)]

# One message for every rejection, so a caller cannot tell a wrong secret from
# an unset one. It names the setting, never a value.
INVALID_AGENT_SECRET_DETAIL = (
    "Invalid agent secret: X-Rudder-Agent-Secret does not match the control "
    "plane's RUDDER_AGENT_SHARED_SECRET. Set the same value on the control plane "
    "and every node agent."
)

# Returned for a heartbeat from a hostname with no node record, for example
# after the control-plane database was reset. Current agents re-register on it;
# older agents log it and keep heartbeating.
UNKNOWN_NODE_DETAIL = (
    "Unknown node {hostname!r}: it is not registered with this control plane, "
    "for example because the control-plane database was reset. The node agent "
    "must register again with POST /nodes/register; current agents do this "
    "automatically."
)


async def verify_agent_secret(x_rudder_agent_secret: str = Header(...)) -> None:
    """Dependency to verify the agent's shared secret.

    Constant-time comparison, so response timing does not reveal how much of a
    guessed secret was correct. Bytes rather than ``str`` because
    ``compare_digest`` raises on non-ASCII text, and a header is attacker input.

    An empty configured secret would accept an empty header. Public deployments
    already refuse to boot with one (``verify_deployment_secrets``); this check
    repeats the rule at the request boundary in case that guard is bypassed.
    Local Compose is deliberately exempt: ``.env.example`` ships the value blank
    and the local agent sends the same blank value.
    """
    settings = get_settings()
    configured = settings.agent_shared_secret
    if not configured.strip() and settings.is_public_deployment:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_AGENT_SECRET_DETAIL,
        )
    if not hmac.compare_digest(x_rudder_agent_secret.encode("utf-8"), configured.encode("utf-8")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_AGENT_SECRET_DETAIL,
        )


@router.post("/register", status_code=status.HTTP_204_NO_CONTENT)
async def register_node(
    request: NodeRegistrationRequest,
    db: SessionDep,
    _token: None = Depends(verify_agent_secret),
) -> None:
    """Endpoint for node agents to register themselves with the control plane."""
    node_service.register_node(
        db,
        request.hostname,
        ip_address=request.ip_address,
        cpu_total=request.cpu_total,
        memory_total_mb=request.memory_total_mb,
    )


@router.post("/heartbeat", status_code=status.HTTP_204_NO_CONTENT)
async def process_heartbeat(
    request: HeartbeatRequest,
    db: SessionDep,
    _token: None = Depends(verify_agent_secret),
) -> None:
    """Endpoint for node agents to send heartbeats.

    A heartbeat from a hostname that has no node record answers 404 instead of
    being dropped, so the agent knows to register again.
    """
    try:
        node_service.process_heartbeat(db, request.hostname, request.containers)
    except node_service.UnknownNodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=UNKNOWN_NODE_DETAIL.format(hostname=exc.hostname),
        ) from exc


@router.get("", response_model=list[NodeReadWithInstances])
async def list_nodes(
    db: SessionDep,
    _: CurrentUser,
    settings: Annotated[Settings | None, Depends(get_settings)] = None,
) -> list[NodeReadWithInstances]:
    """List every node with computed liveness and its current instances.

    ``status`` is the stored value. ``effective_status`` never reports a node
    healthy once its heartbeat is older than ``stale_after_seconds``, and the
    instance list and counts exclude rows that are no longer current (see
    ``services.nodes.fleet_view``).
    """
    active = settings or get_settings()
    return [
        NodeReadWithInstances(
            # Validate through the base model so the response-only fields are
            # supplied exactly once below.
            **NodeRead.model_validate(view.node, from_attributes=True).model_dump(),
            effective_status=view.effective_status,
            role=view.role,
            heartbeat_age_seconds=view.heartbeat_age_seconds,
            stale_after_seconds=view.stale_after_seconds,
            instances=[
                InstanceRead.model_validate(instance, from_attributes=True)
                for instance in view.current_instances
            ],
            current_instance_count=len(view.current_instances),
            healthy_instance_count=view.healthy_instance_count,
            historical_instance_count=view.historical_instance_count,
        )
        for view in node_service.fleet_view(
            db,
            runtime=active.runtime,
            stale_after_seconds=active.node_heartbeat_stale_seconds,
        )
    ]

"""Schemas for the node management API.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class NodeRegistrationRequest(BaseModel):
    hostname: str
    ip_address: str = Field(min_length=1, max_length=45)
    cpu_total: float = Field(gt=0)
    memory_total_mb: int = Field(gt=0)


class InstanceStatus(StrEnum):
    """Instance.status vocabulary from PRD "Data Model"."""

    STARTING = "starting"
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    UNREACHABLE = "unreachable"
    DRAINING = "draining"
    STOPPED = "stopped"


class ContainerState(BaseModel):
    """Observed actual state of one container, sent by the agent."""

    id: str
    name: str
    status: InstanceStatus
    docker_status: str = Field(description="Raw Docker State.Status, unmapped")
    docker_health: str | None = Field(
        default=None, description="Raw Docker State.Health.Status when a HEALTHCHECK exists"
    )
    exit_code: int | None = None
    started_at: str | None = None
    ip_address: str | None = Field(default=None, description="IP on the attached docker network")
    image: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)


class HeartbeatRequest(BaseModel):
    hostname: str
    containers: list[ContainerState]


# Schemas for API responses
class InstanceRead(BaseModel):
    id: uuid.UUID
    deployment_id: uuid.UUID
    node_id: uuid.UUID
    container_id: str | None
    status: InstanceStatus
    created_at: datetime
    started_at: datetime | None
    stopped_at: datetime | None


class NodeStatusRead(StrEnum):
    HEALTHY = "healthy"
    UNREACHABLE = "unreachable"
    DRAINING = "draining"


class NodeRead(BaseModel):
    id: uuid.UUID
    hostname: str
    ip_address: str
    status: NodeStatusRead
    cpu_total: float
    memory_total_mb: int
    cpu_allocated: float
    memory_allocated_mb: int
    last_heartbeat_at: datetime | None
    created_at: datetime
    reported_state: dict | None


class EffectiveNodeStatusRead(StrEnum):
    """Computed liveness. ``stale`` means the stored status says healthy but
    no heartbeat arrived within ``stale_after_seconds``."""

    HEALTHY = "healthy"
    STALE = "stale"
    UNREACHABLE = "unreachable"
    DRAINING = "draining"


class NodeRoleRead(StrEnum):
    """What the node is for under the active runtime.

    ``workload_host``: a Docker agent that runs workloads (Docker runtime).
    ``local_agent``: a Docker agent registered while the Kubernetes runtime is
    active. Workloads run as Pods the cluster schedules, not on this agent; on
    Kind its row also anchors Instance accounting for those Pods.
    ``accounting_only``: a virtual row for a managed cluster (GKE, EKS, AKS)
    that exists only to satisfy Instance accounting.
    """

    WORKLOAD_HOST = "workload_host"
    LOCAL_AGENT = "local_agent"
    ACCOUNTING_ONLY = "accounting_only"


class NodeReadWithInstances(NodeRead):
    # ``status`` above is the stored value; these fields are computed on read.
    effective_status: EffectiveNodeStatusRead
    role: NodeRoleRead
    heartbeat_age_seconds: int | None = None
    stale_after_seconds: int
    # Only current instances: a non-terminal status on a live or deploying
    # release (and, under Kubernetes, one from a GitHub-imported graph).
    instances: list[InstanceRead] = []
    current_instance_count: int = 0
    healthy_instance_count: int = 0
    # Rows that are kept for history but are not running anything now.
    historical_instance_count: int = 0

"""Service layer for node management.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlmodel import Session, select

from rudder_cp.models import Deployment, GitHubImport, Instance, Node, Service
from rudder_cp.models.base import DeploymentStatus, InstanceStatus, NodeStatus
from rudder_cp.schemas.nodes import ContainerState
from rudder_cp.services.kubernetes_releases import kubernetes_release_owner_ids


class UnknownNodeError(Exception):
    """A heartbeat named a hostname this control plane has no record of."""

    def __init__(self, hostname: str) -> None:
        super().__init__(hostname)
        self.hostname = hostname


def register_node(
    db: Session,
    hostname: str,
    *,
    ip_address: str,
    cpu_total: float,
    memory_total_mb: int,
) -> Node:
    """Register a node, creating or updating it as necessary."""
    node = db.exec(select(Node).where(Node.hostname == hostname)).first()
    if not node:
        node = Node(hostname=hostname, ip_address=ip_address)

    # Capacity belongs to the agent, not a local default. Refresh it on every
    # registration so a restarted or resized node can accept placements again.
    node.cpu_total = cpu_total
    node.memory_total_mb = memory_total_mb
    node.ip_address = ip_address
    node.status = NodeStatus.HEALTHY
    db.add(node)
    db.commit()
    db.refresh(node)

    return node


def process_heartbeat(db: Session, hostname: str, container_states: list[ContainerState]) -> None:
    """Process a heartbeat from a node.

    Raises :class:`UnknownNodeError` when the hostname never registered (or was
    lost, for example after a control-plane database reset). A heartbeat carries
    no capacity, so it cannot create the node itself; the caller answers 404 and
    the agent re-registers.
    """
    node = db.exec(select(Node).where(Node.hostname == hostname)).first()
    if not node:
        raise UnknownNodeError(hostname)

    node.last_heartbeat_at = datetime.now(UTC)
    node.status = NodeStatus.HEALTHY
    node.heartbeat_generation += 1
    node.reported_state = {
        "containers": [container.model_dump(mode="json") for container in container_states]
    }
    db.add(node)
    db.commit()

    # Reconcile container states. Docker's API sends full 64-character IDs;
    # Compose's `ps` output commonly records 12-character IDs. Match either
    # unambiguous representation so a healthy Compose release does not remain
    # stuck as unreachable after a heartbeat.
    instances = db.exec(select(Instance).where(Instance.node_id == node.id)).all()
    # This is a simplified version. A full reconciler would be more complex.
    for container_state in container_states:
        instance = next(
            (
                candidate
                for candidate in instances
                if candidate.container_id
                and _same_container_id(candidate.container_id, container_state.id)
            ),
            None,
        )
        if instance:
            # Docker has no HEALTHCHECK for many perfectly valid application
            # images.  The deployment path independently promoted this
            # instance after its HTTP/TCP probe succeeded, so a subsequent
            # heartbeat reporting Docker's generic ``starting`` must not
            # regress the user-visible state back from healthy.
            if container_state.status == "starting":
                deployment = db.get(Deployment, instance.deployment_id)
                if deployment is not None and deployment.status is DeploymentStatus.LIVE:
                    instance.status = InstanceStatus.HEALTHY
                elif instance.status is InstanceStatus.HEALTHY:
                    continue
                else:
                    instance.status = container_state.status
            else:
                instance.status = container_state.status
            db.add(instance)

    _recalculate_allocated_capacity(db, node)
    db.commit()


def _same_container_id(left: str, right: str) -> bool:
    """Full Docker IDs and Compose's 12-character IDs identify one container."""
    return left == right or (
        len(left) >= 12
        and len(right) >= 12
        and (left.startswith(right) or right.startswith(left))
    )


def _recalculate_allocated_capacity(db: Session, node: Node) -> None:
    """Make reservations converge to the active release instances on a node.

    Reservations are normally incremented/decremented during deployment and
    drain. A control-plane restart during either step must not leave a node
    permanently full. The next heartbeat repairs that accounting from the
    release instances the node actually reports as active.
    """
    active_instances = db.exec(
        select(Instance)
        .join(Deployment, Deployment.id == Instance.deployment_id)  # type: ignore[arg-type]
        .where(
            Instance.node_id == node.id,
            Instance.status.in_(  # type: ignore[attr-defined]
                [InstanceStatus.HEALTHY, InstanceStatus.STARTING]
            ),
            Deployment.status.in_(  # type: ignore[attr-defined]
                [DeploymentStatus.LIVE, DeploymentStatus.DEPLOYING]
            ),
        )
    ).all()
    active_deployment_ids = {instance.deployment_id for instance in active_instances}
    cpu = 0.0
    memory_mb = 0
    for deployment_id in active_deployment_ids:
        deployment = db.get(Deployment, deployment_id)
        if deployment is None:
            continue
        service = db.get(Service, deployment.service_id)
        if service is None:
            continue
        cpu += service.cpu_limit
        memory_mb += service.memory_limit_mb
    node.cpu_allocated = cpu
    node.memory_allocated_mb = memory_mb
    db.add(node)


NodeRole = Literal["workload_host", "local_agent", "accounting_only"]
EffectiveNodeStatus = Literal["healthy", "stale", "unreachable", "draining"]

# An instance is *current* only while it can still be serving: a non-terminal
# status on a release that is live or being deployed. Rows of superseded or
# failed releases, and stopped or unreachable rows, are history.
_CURRENT_INSTANCE_STATUSES = frozenset(
    {
        InstanceStatus.STARTING,
        InstanceStatus.HEALTHY,
        InstanceStatus.UNHEALTHY,
        InstanceStatus.DRAINING,
    }
)
_CURRENT_DEPLOYMENT_STATUSES = frozenset({DeploymentStatus.LIVE, DeploymentStatus.DEPLOYING})


@dataclass(frozen=True)
class NodeView:
    """A node as the fleet API reports it: stored row plus computed truth.

    Nothing here is written back. ``effective_status`` and the instance counts
    are derived on every read from the heartbeat age, the active runtime, and
    deployment state, so stale rows never need a destructive migration.
    """

    node: Node
    role: NodeRole
    effective_status: EffectiveNodeStatus
    heartbeat_age_seconds: int | None
    stale_after_seconds: int
    current_instances: list[Instance]
    healthy_instance_count: int
    historical_instance_count: int


def _as_utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes for timezone-aware columns.
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _node_role(node: Node, runtime: str) -> NodeRole:
    if isinstance(node.reported_state, dict) and node.reported_state.get("accounting_only") is True:
        return "accounting_only"
    # Under the Kubernetes runtime, workloads run as Pods scheduled by the
    # cluster. A registered Docker agent is only the local host agent; on Kind
    # its row also anchors Instance accounting for those Pods.
    return "local_agent" if runtime == "kubernetes" else "workload_host"


def _effective_status(
    node: Node, *, role: NodeRole, age_seconds: int | None, stale_after_seconds: int
) -> EffectiveNodeStatus:
    if node.status is not NodeStatus.HEALTHY:
        return node.status.value  # type: ignore[return-value]
    if role == "accounting_only":
        # A virtual accounting row never heartbeats; Kubernetes owns liveness.
        return "healthy"
    if age_seconds is None or age_seconds > stale_after_seconds:
        return "stale"
    return "healthy"


def fleet_view(
    db: Session,
    *,
    runtime: str,
    stale_after_seconds: int,
    now: datetime | None = None,
) -> list[NodeView]:
    """Every node with computed liveness and only its current instances.

    Definitions (also documented in docs/architecture.md, "Fleet status"):

    * ``stale``: the stored status is healthy but the last heartbeat is older
      than ``stale_after_seconds`` or never arrived. A stale node is never
      reported healthy.
    * current instance: status starting, healthy, unhealthy or draining, on a
      live or deploying release. Under the Kubernetes runtime the row must
      also be a Kubernetes release: the release of a GitHub-imported graph, or
      of a directly created (standalone) service, recorded with its member
      name. Docker-era rows left on an agent (no member name) are history.
    * healthy instance count: current instances reporting healthy. On a Docker
      workload host that is not effectively healthy it is 0, because nothing
      has confirmed those containers since the heartbeats stopped.
    """
    current_time = now or datetime.now(UTC)
    nodes = db.exec(select(Node).order_by(Node.hostname)).all()
    rows = db.exec(
        select(Instance, Deployment).join(
            Deployment, Deployment.id == Instance.deployment_id  # type: ignore[arg-type]
        )
    ).all()
    kubernetes_owners: set[UUID] = (
        kubernetes_release_owner_ids(db) if runtime == "kubernetes" else set()
    )
    imported_owners: set[UUID] = (
        set(db.exec(select(GitHubImport.app_service_id)).all())
        if runtime == "kubernetes"
        else set()
    )

    by_node: dict[UUID, list[tuple[Instance, Deployment]]] = {}
    for instance, deployment in rows:
        by_node.setdefault(instance.node_id, []).append((instance, deployment))

    views: list[NodeView] = []
    for node in nodes:
        role = _node_role(node, runtime)
        age = (
            max(0, int((current_time - _as_utc(node.last_heartbeat_at)).total_seconds()))
            if node.last_heartbeat_at is not None
            else None
        )
        effective = _effective_status(
            node, role=role, age_seconds=age, stale_after_seconds=stale_after_seconds
        )
        current: list[Instance] = []
        historical = 0
        for instance, deployment in by_node.get(node.id, []):
            is_current = (
                instance.status in _CURRENT_INSTANCE_STATUSES
                and deployment.status in _CURRENT_DEPLOYMENT_STATUSES
                and (
                    runtime != "kubernetes"
                    or deployment.service_id in imported_owners
                    or (
                        deployment.service_id in kubernetes_owners
                        # A standalone Kubernetes release records its member
                        # name; a Docker-era container row of the same
                        # service has none.
                        and instance.compose_service is not None
                    )
                )
            )
            if is_current:
                current.append(instance)
            else:
                historical += 1
        healthy = sum(1 for instance in current if instance.status is InstanceStatus.HEALTHY)
        if role == "workload_host" and effective != "healthy":
            healthy = 0
        views.append(
            NodeView(
                node=node,
                role=role,
                effective_status=effective,
                heartbeat_age_seconds=age,
                stale_after_seconds=stale_after_seconds,
                current_instances=current,
                healthy_instance_count=healthy,
                historical_instance_count=historical,
            )
        )
    return views


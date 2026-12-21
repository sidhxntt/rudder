"""Instance state reconciliation.

The control plane owns desired state; the node owns actual state. Without
something closing the gap, a container that dies leaves the database claiming
`healthy` forever and Traefik routing to a corpse — which is exactly what
happens if you `docker kill` a container.

This is deliberately NOT the Phase 2 reconciler. It does not reschedule, it does
not make placement decisions, and it never starts anything. It observes and
records, and re-renders routing when what it observed changed.

There are two observers, one per kind of instance:

* Docker containers are inspected through the node agent that runs them
  (:func:`reconcile_instances`).
* Kubernetes Pods are observed through the cluster API, read-only
  (:func:`reconcile_kubernetes_instances`). A Pod UID is never sent to a
  Docker agent.

Two rules from the PRD's "where you are likely to be wrong":

  idempotent  — running it twice in a row changes nothing the second time
  no thrash   — it writes only on an actual status change, and re-renders
                routing only when a write happened
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from kubernetes_asyncio.client import ApiException
from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Instance,
    InstanceStatus,
    Node,
    Service,
)
from rudder_cp.runtime.models import KubernetesRelease, dns_label
from rudder_cp.runtime.targets import load_kubernetes_client
from rudder_cp.services import traefik
from rudder_cp.services.agent_client import AgentClient, AgentError
from rudder_cp.services.kubernetes_namespace import environment_namespace
from rudder_cp.services.kubernetes_releases import (
    kubernetes_release_owner_ids,
    member_name,
)

log = logging.getLogger("rudder_cp.monitor")

# Instances the deploy path is actively working on are off limits — it owns
# their lifecycle until the deployment reaches a terminal status. Touching a
# `starting` instance mid-deploy would race the health poll.
_OBSERVED_STATUSES = (InstanceStatus.HEALTHY, InstanceStatus.UNHEALTHY)

_AGENT_TO_INSTANCE = {
    "healthy": InstanceStatus.HEALTHY,
    "starting": InstanceStatus.HEALTHY,
    "unhealthy": InstanceStatus.UNHEALTHY,
    "draining": InstanceStatus.DRAINING,
    "stopped": InstanceStatus.STOPPED,
}

# Kubernetes rows the cluster observer checks. ``stopped`` and ``unreachable``
# are included so a row the pre-Phase-3 Docker monitor wrongly stopped is
# restored, but only on evidence that its Pods are Ready, never blindly.
_KUBERNETES_OBSERVED_STATUSES = (
    InstanceStatus.HEALTHY,
    InstanceStatus.UNHEALTHY,
    InstanceStatus.STOPPED,
    InstanceStatus.UNREACHABLE,
)

# Instances of a release that is no longer live (superseded, failed, or an old
# row from before releases were stopped). Such a release is history: its rows
# are settled to ``stopped`` unless its own Pods are seen running, so a row
# recorded ``healthy`` months ago does not stay ``healthy`` forever.
_KUBERNETES_RETIRED_RELEASE_STATUSES = (
    DeploymentStatus.SUPERSEDED,
    DeploymentStatus.FAILED,
)
# Rows of a retired release that a cluster observation may only ever move to
# ``stopped``: a draining row belongs to a release that is being stopped right
# now, and a starting row to one whose start was abandoned. Seeing their Pods
# is not a reason to call them healthy.
_KUBERNETES_SETTLE_ONLY_STATUSES = (InstanceStatus.DRAINING, InstanceStatus.STARTING)

KubernetesClientLoader = Callable[[Settings], Awaitable[Any]]


async def reconcile_instances(
    session: Session,
    agent: AgentClient,
    settings: Settings,
    *,
    load_kubernetes: KubernetesClientLoader | None = None,
) -> int:
    """Compare recorded instance state against what runs. Returns changes made.

    Docker-owned rows are inspected through their node agent. Under
    ``RUDDER_RUNTIME=kubernetes`` the Kubernetes releases are then observed
    through the cluster API by :func:`reconcile_kubernetes_instances`.
    """
    instances = _live_instances(session, settings)
    changed = 0

    for instance in instances:
        if instance.container_id is None:
            continue
        node = session.get(Node, instance.node_id)
        if node is None:
            log.warning(
                "could not inspect %s: owning node %s is missing",
                instance.id,
                instance.node_id,
            )
            continue
        observed = await _observe(agent.for_node(node.ip_address), instance.container_id)
        if observed is None or observed is instance.status:
            continue
        log.info(
            "instance %s: %s -> %s (observed on node)",
            instance.id,
            instance.status.value,
            observed.value,
        )
        instance.status = observed
        if observed is InstanceStatus.STOPPED:
            instance.stopped_at = datetime.now(UTC)
        session.add(instance)
        changed += 1

    if changed:
        session.commit()
        # Routing is derived from healthy instances, so a status change that is
        # not followed by a re-render leaves Traefik pointing at the old set.
        await traefik.render_all(session, settings)

    if settings.runtime == "kubernetes":
        # Kubernetes routing is the Ingress, not Traefik files: nothing to
        # re-render for these rows.
        changed += await reconcile_kubernetes_instances(
            session, settings, load_client=load_kubernetes
        )
    return changed


async def reconcile_kubernetes_instances(
    session: Session,
    settings: Settings,
    *,
    load_client: KubernetesClientLoader | None = None,
) -> int:
    """Record what the cluster actually runs for every Kubernetes release.

    Runs on every worker tick. The Docker agent cannot observe Pods, so
    Kubernetes rows are checked here, through the cluster API, read-only.
    For each instance of a live Kubernetes release:

    * the environment namespace is gone                   -> ``stopped``
    * a Pod of the member exists (by recorded Pod UID, or by the release's
      ``rudder.workload`` / ``cnpg.io/cluster`` label after Kubernetes
      replaced it)    -> ``healthy`` if one is Ready, otherwise ``unhealthy``
    * no Pod, but the member's Deployment, StatefulSet or CloudNativePG
      Cluster exists  -> ``healthy`` when intentionally scaled to zero,
      otherwise ``unhealthy``
    * no Pod and no workload                              -> ``stopped``

    Instances of a release that is no longer live (``superseded`` or
    ``failed``) and not yet ``stopped`` are settled too, because a superseded
    release is scaled to zero and kept only as a rollback target:

    * a Pod carrying the release's own ``rudder.workload`` name exists
      -> ``healthy`` if one is Ready, otherwise ``unhealthy`` (a release that is
      being restored, or one that was never stopped)
    * anything else -> ``stopped``. A retained release has zero replicas, and
      stateful members (StatefulSets, CloudNativePG clusters) belong to the
      live release, so neither is evidence that this old release runs.

    A ``draining`` or ``starting`` row of such a release is only ever moved to
    ``stopped``. Only ``status`` changes on these history rows; ``stopped_at``
    and every other field are left as recorded.

    Rows are only updated, never deleted, so the release history survives.
    A cluster that cannot be reached, or a listing that fails, is uncertainty
    rather than evidence: those rows are left exactly as recorded.
    Returns the number of rows changed.
    """
    if settings.runtime != "kubernetes":
        return 0
    rows = _kubernetes_rows(session)
    if not rows:
        return 0
    loader = load_client or load_kubernetes_client
    try:
        api = await loader(settings)
    except Exception as exc:  # noqa: BLE001 - any client setup failure is uncertainty
        log.warning("could not observe Kubernetes instances: %s", exc)
        return 0

    changed = 0
    snapshots: dict[str, _NamespaceSnapshot | None] = {}
    try:
        for instance, deployment, service in rows:
            namespace = dns_label(environment_namespace(settings, service.environment_id))
            if namespace not in snapshots:
                try:
                    snapshots[namespace] = await _snapshot(api, namespace)
                except _Uncertain as exc:
                    log.warning("could not observe namespace %s: %s", namespace, exc)
                    snapshots[namespace] = None
            snapshot = snapshots[namespace]
            if snapshot is None:
                continue
            member = instance.compose_service or member_name(session, service)
            live = deployment.status is DeploymentStatus.LIVE
            if live:
                observed = snapshot.observe(
                    member=member,
                    release_id=str(deployment.id),
                    pod_uid=instance.container_id,
                )
                replacement = snapshot.replacement_pod_uid(
                    member=member,
                    release_id=str(deployment.id),
                    pod_uid=instance.container_id,
                )
                if replacement is not None:
                    # The recorded Pod is gone (rollback restart, eviction,
                    # reschedule) but the release's own workload runs a ready
                    # Pod. Runtime logs and metrics resolve Pods by this UID,
                    # so without re-pointing they read nothing for the live
                    # release and the collector warns on every tick.
                    log.info(
                        "instance %s (%s/%s): recorded pod %s is gone; now %s",
                        instance.id,
                        namespace,
                        member,
                        instance.container_id,
                        replacement,
                    )
                    instance.container_id = replacement
                    session.add(instance)
                    changed += 1
            else:
                observed = snapshot.observe_retired(member=member, release_id=str(deployment.id))
                if (
                    instance.status in _KUBERNETES_SETTLE_ONLY_STATUSES
                    and observed is not InstanceStatus.STOPPED
                ):
                    continue
            if observed is instance.status:
                continue
            log.info(
                "instance %s (%s/%s, %s release): %s -> %s (observed in Kubernetes)",
                instance.id,
                namespace,
                member,
                deployment.status.value,
                instance.status.value,
                observed.value,
            )
            instance.status = observed
            if live:
                if observed is InstanceStatus.STOPPED:
                    instance.stopped_at = datetime.now(UTC)
                elif observed is InstanceStatus.HEALTHY:
                    instance.stopped_at = None
            session.add(instance)
            changed += 1
        if changed:
            session.commit()
    finally:
        try:
            await api.close()
        except Exception as exc:  # noqa: BLE001 - closing must not fail a tick
            log.warning("could not close Kubernetes monitor client: %s", exc)
    return changed


class _Uncertain(Exception):
    """The cluster could not answer; the recorded state is left alone."""


def _kubernetes_rows(session: Session) -> list[tuple[Instance, Deployment, Service]]:
    """Live-release rows, then not-yet-stopped rows of retired releases.

    Releases in flight (``queued``, ``building``, ``deploying``) are owned by
    the deploy path and never read here.
    """
    owners = kubernetes_release_owner_ids(session)
    if not owners:
        return []
    rows = (
        select(Instance, Deployment, Service)
        .join(Deployment, Deployment.id == Instance.deployment_id)  # type: ignore[arg-type]
        .join(Service, Service.id == Deployment.service_id)  # type: ignore[arg-type]
    )
    live = session.exec(
        rows.where(
            Deployment.status == DeploymentStatus.LIVE,
            Deployment.service_id.in_(owners),  # type: ignore[attr-defined]
            Instance.status.in_(_KUBERNETES_OBSERVED_STATUSES),  # type: ignore[attr-defined]
        )
    ).all()
    retired = session.exec(
        rows.where(
            Deployment.status.in_(_KUBERNETES_RETIRED_RELEASE_STATUSES),  # type: ignore[attr-defined]
            Deployment.service_id.in_(owners),  # type: ignore[attr-defined]
            Instance.status != InstanceStatus.STOPPED,
        )
    ).all()
    return [*live, *retired]


@dataclass(frozen=True)
class _NamespaceSnapshot:
    """One read of a namespace: its Pods and workload controllers."""

    exists: bool
    pods: tuple[Any, ...] = ()
    # Deployment/StatefulSet name -> desired replicas.
    workloads: dict[str, int] = field(default_factory=dict)
    postgres_clusters: frozenset[str] = frozenset()

    def observe(self, *, member: str, release_id: str, pod_uid: str | None) -> InstanceStatus:
        if not self.exists:
            return InstanceStatus.STOPPED
        member_label = dns_label(member)
        # Stateless members carry a release-qualified name; stateful members
        # (and CloudNativePG clusters) keep the bare member name.
        release = KubernetesRelease(namespace="", release_id=release_id, services=())
        names = {release.resource_name(member), member_label}
        pods = [
            pod
            for pod in self.pods
            if getattr(getattr(pod, "metadata", None), "deletion_timestamp", None) is None
            and (
                (pod_uid is not None and _pod_uid(pod) == pod_uid)
                or _pod_labels(pod).get("rudder.workload") in names
                or _pod_labels(pod).get("cnpg.io/cluster") == member_label
            )
        ]
        if pods:
            return (
                InstanceStatus.HEALTHY
                if any(_pod_ready(pod) for pod in pods)
                else InstanceStatus.UNHEALTHY
            )
        desired = [self.workloads[name] for name in names if name in self.workloads]
        if desired:
            # A scale-to-zero workload is ready without a Pod, exactly as the
            # deploy path recorded it; a workload that wants Pods has none.
            return InstanceStatus.HEALTHY if max(desired) == 0 else InstanceStatus.UNHEALTHY
        if member_label in self.postgres_clusters:
            return InstanceStatus.UNHEALTHY
        return InstanceStatus.STOPPED

    def replacement_pod_uid(
        self, *, member: str, release_id: str, pod_uid: str | None
    ) -> str | None:
        """A ready Pod of this live member to record when ``pod_uid`` is gone.

        ``None`` while the recorded Pod still exists (even if not ready: the
        status already says so) or when the member has no ready Pod. Only the
        member's own workload (release-qualified or stateful name) or its
        CloudNativePG cluster counts; a CloudNativePG primary is preferred.
        """
        if not self.exists:
            return None
        if pod_uid is not None and any(
            _pod_uid(pod) == pod_uid
            and getattr(getattr(pod, "metadata", None), "deletion_timestamp", None) is None
            for pod in self.pods
        ):
            return None
        member_label = dns_label(member)
        release = KubernetesRelease(namespace="", release_id=release_id, services=())
        names = {release.resource_name(member), member_label}
        candidates = [
            pod
            for pod in self.pods
            if getattr(getattr(pod, "metadata", None), "deletion_timestamp", None) is None
            and _pod_ready(pod)
            and isinstance(_pod_uid(pod), str)
            and (
                _pod_labels(pod).get("rudder.workload") in names
                or _pod_labels(pod).get("cnpg.io/cluster") == member_label
            )
        ]
        if not candidates:
            return None
        primaries = [
            pod
            for pod in candidates
            if _pod_labels(pod).get("cnpg.io/instanceRole") == "primary"
            or _pod_labels(pod).get("role") == "primary"
        ]
        return _pod_uid((primaries or candidates)[0])

    def observe_retired(self, *, member: str, release_id: str) -> InstanceStatus:
        """What a release that is no longer live runs: only its own Pods count.

        A recorded Pod UID, a bare member name, a scaled-to-zero workload or a
        CloudNativePG cluster all describe objects the live release shares or
        that are intentionally idle, so none of them keeps a history row
        ``healthy``. Only Pods of the release-qualified workload do.
        """
        if not self.exists:
            return InstanceStatus.STOPPED
        release = KubernetesRelease(namespace="", release_id=release_id, services=())
        own = release.resource_name(member)
        pods = [
            pod
            for pod in self.pods
            if getattr(getattr(pod, "metadata", None), "deletion_timestamp", None) is None
            and _pod_labels(pod).get("rudder.workload") == own
        ]
        if not pods:
            return InstanceStatus.STOPPED
        if any(_pod_ready(pod) for pod in pods):
            return InstanceStatus.HEALTHY
        return InstanceStatus.UNHEALTHY


async def _snapshot(api: Any, namespace: str) -> _NamespaceSnapshot:
    try:
        if not await api.namespace_exists(namespace):
            return _NamespaceSnapshot(exists=False)
        pods = await api.core.list_namespaced_pod(namespace)
        deployments = await api.apps.list_namespaced_deployment(namespace)
        stateful_sets = await api.apps.list_namespaced_stateful_set(namespace)
    except Exception as exc:  # noqa: BLE001 - an unanswered read is uncertainty
        raise _Uncertain(str(exc)) from exc
    workloads: dict[str, int] = {}
    for item in [
        *(getattr(deployments, "items", None) or []),
        *(getattr(stateful_sets, "items", None) or []),
    ]:
        name = getattr(getattr(item, "metadata", None), "name", None)
        if not isinstance(name, str):
            continue
        replicas = getattr(getattr(item, "spec", None), "replicas", None)
        workloads[name] = replicas if isinstance(replicas, int) else 1
    return _NamespaceSnapshot(
        exists=True,
        pods=tuple(getattr(pods, "items", None) or []),
        workloads=workloads,
        postgres_clusters=await _postgres_clusters(api, namespace),
    )


async def _postgres_clusters(api: Any, namespace: str) -> frozenset[str]:
    try:
        clusters = await api.custom.list_namespaced_custom_object(
            group="postgresql.cnpg.io",
            version="v1",
            namespace=namespace,
            plural="clusters",
        )
    except ApiException as exc:
        if exc.status == 404:
            # CloudNativePG is not installed, so no member can be a cluster.
            return frozenset()
        raise _Uncertain(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - an unanswered read is uncertainty
        raise _Uncertain(str(exc)) from exc
    items = clusters.get("items", []) if isinstance(clusters, dict) else []
    return frozenset(
        item["metadata"]["name"]
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("metadata"), dict)
        and isinstance(item["metadata"].get("name"), str)
    )


def _pod_uid(pod: Any) -> str | None:
    return getattr(getattr(pod, "metadata", None), "uid", None)


def _pod_labels(pod: Any) -> dict[str, str]:
    labels = getattr(getattr(pod, "metadata", None), "labels", None)
    return labels if isinstance(labels, dict) else {}


def _pod_ready(pod: Any) -> bool:
    conditions = getattr(getattr(pod, "status", None), "conditions", None) or []
    return any(
        getattr(condition, "type", None) == "Ready"
        and getattr(condition, "status", None) == "True"
        for condition in conditions
    )


def _live_instances(session: Session, settings: Settings) -> list[Instance]:
    """Return Docker-owned instances that are safe to inspect through an agent.

    A Phase 3 imported release stores Kubernetes pod IDs in ``Instance`` so
    the existing deployment and history projections stay useful.  They are
    not Docker container IDs, though.  Asking a node agent to inspect one
    returns ``container_not_found`` and used to turn a ready Kubernetes
    release into a false failed state two seconds after promotion.
    """
    statement = (
        select(Instance)
        .join(Deployment, Deployment.id == Instance.deployment_id)  # type: ignore[arg-type]
        .where(
            Deployment.status == DeploymentStatus.LIVE,
            Instance.status.in_(_OBSERVED_STATUSES),  # type: ignore[attr-defined]
        )
    )
    if settings.runtime == "kubernetes":
        # Every Kubernetes release (imported graph or standalone service)
        # stores Pod IDs, never Docker container IDs.
        kubernetes_release_owners = kubernetes_release_owner_ids(session)
        statement = statement.where(Deployment.service_id.not_in(kubernetes_release_owners))
    return list(session.exec(statement).all())


async def _observe(agent: AgentClient, container_id: str) -> InstanceStatus | None:
    """Ask the node what it sees. Returns None when the answer is unusable.

    An unreachable agent is not evidence that a container died. Recording
    `stopped` because the network hiccuped would take a healthy service out of
    rotation, so uncertainty means "leave it alone".
    """
    try:
        state = await agent.inspect(container_id)
    except AgentError as exc:
        message = str(exc)
        if "container_not_found" in message or "404" in message:
            # The container is genuinely gone. That is an observation, not a
            # transport failure.
            return InstanceStatus.STOPPED
        log.warning("could not inspect %s: %s", container_id, exc)
        return None
    return _AGENT_TO_INSTANCE.get(state.status)

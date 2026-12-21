"""Superseded Kubernetes releases: stopped rollback targets, bounded history.

A Kubernetes release is immutable: every deployment of a stateless member runs
under a release-qualified name (``api-1a2b3c4d``), so the previous release can
keep serving until the candidate is ready. Once the candidate is live the old
release has no traffic left, but its Pods would still hold CPU, memory and Pod
quota in the environment namespace. Left running, every release adds Pods
until the namespace ResourceQuota refuses the next one.

So, on the Kubernetes runtime:

* **Drain.** The stable Ingress has only just been pointed at the new
  release, and the ingress controller applies that change asynchronously
  (ingress-nginx reloads about a second later; a cloud load balancer can take
  longer). Until it has, requests still reach the replaced release. So the
  replaced releases keep running for ``RUDDER_DRAIN_SECONDS`` (default 10,
  the same D10 window the Docker runtime waits before stopping the old
  container) before they are stopped; stopping them at once turned every
  deploy and rollback into a few seconds of 502s.
* **Stop.** After the drain window, every superseded release of the
  same service is scaled to zero and its CronJobs are suspended
  (:meth:`AsyncKubernetesApi.scale_release`). Its objects stay, so it remains
  a rollback target. Its Instance rows become ``stopped``.
* **Restart on rollback.** Restoring a stopped release scales it back to the
  replica count it was stopped at and waits for readiness *before* the stable
  route moves (``services.rollbacks``). The release it replaced is then
  stopped in turn.
* **Prune.** Only ``RUDDER_KUBERNETES_RELEASE_RETENTION`` (default 5) stopped
  releases are kept per service, most recently live first. Older ones are
  deleted (``delete_release``), their deployment-pinned domain is removed and
  the Deployment row records ``pruned_at``; a pruned release can no longer be
  restored, only redeployed from its commit. A release that a user's own
  domain is pinned to is never pruned.

Stateful members (StatefulSets and CloudNativePG clusters) are shared by every
release and are never stopped or pruned here. Members of an imported graph and
standalone services follow the same rules, on every Kubernetes provider.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    DomainTargetType,
    Instance,
    InstanceStatus,
    Service,
)
from rudder_cp.runtime.models import KubernetesRelease
from rudder_cp.services.kubernetes_releases import is_private_data_service

log = logging.getLogger("rudder_cp.release_retention")

# The drain wait; a seam so tests can record it instead of sleeping.
_sleep = asyncio.sleep

ProgressCallback = Callable[[str], Awaitable[None]]


class ReleaseScaler(Protocol):
    async def scale_release(self, namespace: str, release_id: str, *, running: bool) -> int: ...

    async def delete_release(self, namespace: str, release_id: str) -> None: ...


def platform_deployment_hostname_prefix(deployment_id: UUID) -> str:
    """The prefix of the ``d-<id>`` host ``domains.create_deployment_domain`` gives."""
    return f"d-{deployment_id.hex[:12]}."


def remove_private_data_pinned_domains(session: Session) -> list[str]:
    """Delete the platform ``d-<id>`` host of every private data service release.

    A private data service (``services.kubernetes_releases.is_private_data_service``:
    a ``database`` kind, or a data ``compose_role`` such as Postgres, Redis or
    MySQL templates) is never routed, so since #174 its releases get no
    deployment-pinned domain on any runtime. Releases promoted before that
    still carry one, which only answers 404. This removes exactly those rows:

    * only domains pinned to a deployment (``target_type=deployment``) whose
      hostname is that deployment's own platform host, ``d-<12 hex>.`` — a
      user-created domain, even one pinned to the same release, is never
      touched;
    * only when the deployment's service is a private data service.

    Idempotent: a second call finds nothing. Commits only when it deleted a
    row. Returns the deleted hostnames.
    """
    rows = session.exec(
        select(Domain, Deployment, Service)
        .join(Deployment, Deployment.id == Domain.deployment_id)  # type: ignore[arg-type]
        .join(Service, Service.id == Deployment.service_id)  # type: ignore[arg-type]
        .where(
            Domain.target_type == DomainTargetType.DEPLOYMENT,
            Domain.is_system.is_(False),  # type: ignore[attr-defined]
        )
    ).all()
    removed: list[str] = []
    for domain, deployment, service in rows:
        if not domain.hostname.startswith(platform_deployment_hostname_prefix(deployment.id)):
            continue
        if not is_private_data_service(service):
            continue
        log.info(
            "removing pinned domain %s of private data service %s (release %s)",
            domain.hostname,
            service.name,
            deployment.id,
        )
        session.delete(domain)
        removed.append(domain.hostname)
    if removed:
        session.commit()
    return removed


def stopped_release_targets(session: Session, service_id: UUID) -> list[Deployment]:
    """Superseded, successfully released, not yet pruned; most recently live first."""
    rows = session.exec(
        select(Deployment).where(
            Deployment.service_id == service_id,
            Deployment.status == DeploymentStatus.SUPERSEDED,
            Deployment.pruned_at.is_(None),  # type: ignore[union-attr]
        )
    ).all()
    released = [
        deployment
        for deployment in rows
        if session.exec(
            select(Instance.id).where(Instance.deployment_id == deployment.id)
        ).first()
        is not None
    ]
    return sorted(released, key=_recency, reverse=True)


async def retire_superseded_releases(
    session: Session,
    api: ReleaseScaler,
    *,
    service_id: UUID,
    namespace: str,
    settings: Settings,
    on_progress: ProgressCallback | None = None,
) -> None:
    """Stop every superseded release of ``service_id`` and prune beyond retention.

    Never raises: the release that just went live must not fail because an
    old one could not be stopped. A failure is logged and retried by the next
    release or rollback, which recomputes the same set.
    """
    try:
        targets = stopped_release_targets(session, service_id)
        keep = settings.kubernetes_release_retention
        drain = settings.drain_seconds
        if drain > 0 and any(
            _has_running_instances(session, deployment.id) for deployment in targets
        ):
            # The release that was serving the stable route a moment ago is
            # among these; let the ingress controller move traffic first.
            await _progress(
                on_progress,
                f"kubernetes: draining replaced releases for {drain}s "
                "before stopping them\n",
            )
            await _sleep(drain)
        for index, deployment in enumerate(targets):
            release_id = str(deployment.id)
            if index >= keep and not _user_domain_pinned(session, deployment.id):
                await api.delete_release(namespace, release_id)
                _mark_pruned(session, deployment)
                session.commit()
                await _progress(
                    on_progress,
                    f"kubernetes: pruned superseded release {release_id[:8]} "
                    f"(keeping {keep} stopped releases)\n",
                )
                continue
            if not _has_running_instances(session, deployment.id):
                continue
            await api.scale_release(namespace, release_id, running=False)
            mark_release_stopped(session, deployment.id)
            session.commit()
            await _progress(
                on_progress,
                f"kubernetes: stopped superseded release {release_id[:8]}; "
                "it is kept as a rollback target\n",
            )
    except Exception as exc:  # noqa: BLE001 - best effort by design
        session.rollback()
        log.warning("could not retire superseded releases of %s: %s", service_id, exc)
        await _progress(
            on_progress,
            f"kubernetes: could not stop superseded releases yet ({exc}); "
            "the next release retries\n",
        )


def mark_release_stopped(session: Session, deployment_id: UUID) -> None:
    now = datetime.now(UTC)
    for instance in session.exec(
        select(Instance).where(
            Instance.deployment_id == deployment_id,
            Instance.status != InstanceStatus.STOPPED,
        )
    ).all():
        instance.status = InstanceStatus.STOPPED
        instance.stopped_at = now
        session.add(instance)


def record_restarted_pods(
    session: Session, deployment_id: UUID, pod_uids: Mapping[str, str]
) -> None:
    """Point a restarted release's Instance rows at its new Pods.

    Scaling a stopped release back up creates new Pods. Each Instance keeps
    the Pod UID it recorded at deploy time, and runtime logs and metrics
    resolve Pods by that UID, so without this they read nothing for a
    restored release. ``pod_uids`` maps the release-qualified workload name
    (``rudder.workload``) to a ready Pod's UID; members without an entry
    (stateful members, which are never stopped) keep theirs.
    """
    if not pod_uids:
        return
    release = KubernetesRelease(namespace="", release_id=str(deployment_id), services=())
    for instance in session.exec(
        select(Instance).where(Instance.deployment_id == deployment_id)
    ).all():
        if not instance.compose_service:
            continue
        uid = pod_uids.get(release.resource_name(instance.compose_service))
        if uid and uid != instance.container_id:
            instance.container_id = uid
            session.add(instance)


def mark_release_running(session: Session, deployment_id: UUID) -> None:
    for instance in session.exec(
        select(Instance).where(Instance.deployment_id == deployment_id)
    ).all():
        instance.status = InstanceStatus.HEALTHY
        instance.stopped_at = None
        session.add(instance)


def _mark_pruned(session: Session, deployment: Deployment) -> None:
    deployment.pruned_at = datetime.now(UTC)
    session.add(deployment)
    mark_release_stopped(session, deployment.id)
    prefix = platform_deployment_hostname_prefix(deployment.id)
    for domain in session.exec(
        select(Domain).where(Domain.deployment_id == deployment.id)
    ).all():
        if domain.hostname.startswith(prefix):
            session.delete(domain)


def _user_domain_pinned(session: Session, deployment_id: UUID) -> bool:
    prefix = platform_deployment_hostname_prefix(deployment_id)
    return any(
        not domain.hostname.startswith(prefix)
        for domain in session.exec(
            select(Domain).where(
                Domain.deployment_id == deployment_id,
                Domain.target_type == DomainTargetType.DEPLOYMENT,
            )
        ).all()
    )


def _has_running_instances(session: Session, deployment_id: UUID) -> bool:
    return (
        session.exec(
            select(Instance.id).where(
                Instance.deployment_id == deployment_id,
                Instance.status != InstanceStatus.STOPPED,
            )
        ).first()
        is not None
    )


def _recency(deployment: Deployment) -> tuple[datetime, datetime]:
    def aware(value: datetime | None) -> datetime:
        if value is None:
            return datetime.min.replace(tzinfo=UTC)
        # SQLite hands back naive datetimes; Postgres does not.
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    return aware(deployment.became_live_at), aware(deployment.created_at)


async def _progress(on_progress: ProgressCallback | None, text: str) -> None:
    if on_progress is not None:
        await on_progress(text)

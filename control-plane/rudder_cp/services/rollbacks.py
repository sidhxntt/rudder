"""Shared immutable deployment restore primitive.

Both the dashboard deployment endpoint and the operations worker use this
function.  Keeping it here prevents the two paths from drifting into one path
that rebuilds source and another that changes traffic safely.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    Environment,
    GitHubImportService,
    Instance,
    InstanceStatus,
    Service,
    Volume,
)
from rudder_cp.runtime.kubernetes import PublicRouteSpec, ServiceSpec
from rudder_cp.runtime.models import KubernetesRelease, dns_label
from rudder_cp.runtime.targets import (
    cloud_provider,
    load_kubernetes_client,
    runtime_settings_from,
)
from rudder_cp.services import traefik
from rudder_cp.services.kubernetes_namespace import environment_namespace
from rudder_cp.services.kubernetes_releases import (
    DATA_ROLES,
    is_standalone,
    standalone_is_public,
)
from rudder_cp.services.release_retention import (
    mark_release_running,
    record_restarted_pods,
    retire_superseded_releases,
)

log = logging.getLogger("rudder_cp.rollbacks")


async def restore_immutable_deployment(
    session: Session, *, deployment_id: UUID, settings: Settings
) -> Deployment:
    """Promote an existing healthy immutable release; never build or restart it."""
    source = session.get(Deployment, deployment_id)
    if source is None:
        raise HTTPException(status_code=404, detail="No such deployment")
    if source.status not in {DeploymentStatus.LIVE, DeploymentStatus.SUPERSEDED}:
        raise HTTPException(status_code=422, detail="Only successful deployments can be restored")
    kubernetes = settings.runtime == "kubernetes"
    if source.pruned_at is not None:
        raise HTTPException(
            status_code=422,
            detail=(
                "This release was pruned by release retention "
                f"(RUDDER_KUBERNETES_RELEASE_RETENTION={settings.kubernetes_release_retention}) "
                "and can no longer be restored. Redeploy its commit instead."
            ),
        )
    # On Kubernetes a superseded release is stopped (scaled to zero) but kept;
    # restoring restarts it and waits for readiness before traffic moves.
    restorable = (
        [InstanceStatus.HEALTHY, InstanceStatus.STOPPED]
        if kubernetes
        else [InstanceStatus.HEALTHY]
    )
    healthy_target = session.exec(
        select(Instance).where(
            Instance.deployment_id == source.id,
            Instance.status.in_(restorable),  # type: ignore[attr-defined]
        )
    ).first()
    if healthy_target is None:
        raise HTTPException(status_code=422, detail="Immutable restore target is not healthy")
    current = session.exec(
        select(Deployment).where(
            Deployment.service_id == source.service_id,
            Deployment.status == DeploymentStatus.LIVE,
            Deployment.id != source.id,
        )
    ).all()
    # For Kubernetes, switch the stable Ingress before committing the
    # dashboard's live pointer. If the API call fails, the caller can record a
    # failed rollback operation without a false "live" deployment row.
    if kubernetes:
        provider = cloud_provider(settings)
        if provider.requires_immutable_digest:
            provider.validate_image_reference(source.image_tag or "")
        await _restore_kubernetes_public_route(session, source=source, settings=settings)
        mark_release_running(session, source.id)
    for deployment in current:
        deployment.status = DeploymentStatus.SUPERSEDED
        session.add(deployment)
    source.status = DeploymentStatus.LIVE
    source.error_message = None
    source.became_live_at = datetime.now(UTC)
    session.add(source)
    session.commit()
    if kubernetes:
        # The release that was live is now a stopped rollback target too.
        await _retire_after_restore(session, source=source, settings=settings)
    # This is the public-route promotion checkpoint. The target was verified
    # healthy before we moved the live pointer; restoring can neither build
    # source nor recreate a workload. Kubernetes traffic was moved above so
    # its external API failure cannot commit a misleading live pointer.
    if settings.runtime != "kubernetes":
        await traefik.render_all(session, settings)
    session.refresh(source)
    return source


async def _restore_kubernetes_public_route(
    session: Session, *, source: Deployment, settings: Settings
) -> None:
    """Point the stable Ingress back at a healthy immutable Kubernetes release.

    Kubernetes candidates deliberately keep their immutable objects after a
    later release becomes live, stopped at zero replicas
    (``services.release_retention``). A rollback first restarts the restored
    release at the scale it was stopped at and waits until every one of its
    Deployments is available, then replaces only the stable, per-service
    Ingress backend (and, for a standalone stateless service, its stable
    private name). It never invokes the build system or creates a new
    Deployment row.
    """
    service = session.get(Service, source.service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="Rollback service no longer exists")
    mapping = session.exec(
        select(GitHubImportService).where(GitHubImportService.service_id == service.id)
    ).first()
    standalone = mapping is None and is_standalone(session, service)
    if mapping is not None:
        member = mapping.compose_service
        public = mapping.is_public
        stateful = mapping.role in DATA_ROLES
    elif standalone:
        member = service.name
        public = standalone_is_public(service)
        stateful = (
            session.exec(select(Volume.id).where(Volume.service_id == service.id)).first()
            is not None
        )
    else:
        return
    if stateful:
        # A stateful member keeps one stable workload across releases; there
        # is no release-qualified backend to move traffic to.
        return
    environment = session.get(Environment, service.environment_id)
    if environment is None:
        raise HTTPException(status_code=404, detail="Rollback environment no longer exists")
    namespace = dns_label(environment_namespace(settings, environment.id))
    await _restart_release(session, namespace, source=source, settings=settings)
    workload_name = KubernetesRelease(
        namespace=namespace, release_id=str(source.id), services=()
    ).resource_name(member)
    labels = {
        "app.kubernetes.io/managed-by": "rudder",
        "rudder.service": dns_label(member),
        "rudder.release": dns_label(str(source.id)),
        "rudder.workload": workload_name,
    }
    alias: ServiceSpec | None = None
    if standalone and service.container_port > 0:
        alias = ServiceSpec(
            name=dns_label(member),
            workload_name=workload_name,
            port=service.container_port,
            labels={**labels, "rudder.alias": dns_label(member)},
        )
    route: PublicRouteSpec | None = None
    if public:
        # Private workers and data services have no public traffic pointer to
        # move. Their immutable release metadata is still restored above.
        if service.container_port <= 0:
            raise HTTPException(
                status_code=422, detail="Public rollback service has no container port"
            )
        domain = session.exec(
            select(Domain)
            .where(Domain.service_id == service.id)
            .order_by(Domain.is_system.desc(), Domain.created_at)
        ).first()
        if domain is None:
            raise HTTPException(status_code=422, detail="Public rollback service has no domain")
        issuer = runtime_settings_from(settings).certificate_issuer
        route = PublicRouteSpec(
            name=dns_label(f"route-{member}"),
            host=domain.hostname,
            backend_service_name=workload_name,
            backend_port=service.container_port,
            labels={**labels, "rudder.route": dns_label(member)},
            tls_secret_name=(
                dns_label(f"route-{member}-tls")
                if issuer
                else None
            ),
            certificate_issuer=issuer or None,
        )
    if alias is None and route is None:
        # Private workers and data services have no traffic pointer to move;
        # restarting the release above is the whole restore.
        return
    api = await load_kubernetes_client(settings)
    try:
        if alias is not None:
            await api.apply_service(namespace, alias)
        if route is not None:
            await api.promote_public_service(namespace, route)
    finally:
        await api.close()


async def _restart_release(
    session: Session, namespace: str, *, source: Deployment, settings: Settings
) -> None:
    """Scale a stopped release back up and wait until it is ready.

    Traffic must never move to a release that is not serving, so a restart
    that times out fails the rollback and leaves the live release in place.
    The restart creates new Pods; the release's Instance rows are pointed at
    them so runtime logs and metrics follow the restored release.
    """
    runtime_settings = runtime_settings_from(settings)
    api = await load_kubernetes_client(settings)
    try:
        found = await api.scale_release(namespace, str(source.id), running=True)
        if found == 0:
            raise HTTPException(
                status_code=422,
                detail=(
                    "The release's Kubernetes objects no longer exist, so it cannot be "
                    "restored. Redeploy its commit instead."
                ),
            )
        try:
            pod_uids = await api.wait_release_ready(
                namespace,
                str(source.id),
                timeout_seconds=runtime_settings.readiness_timeout_seconds,
                poll_seconds=runtime_settings.readiness_poll_seconds,
            )
        except RuntimeError:
            # Do not leave a half-started release consuming quota.
            with suppress(Exception):
                await api.scale_release(namespace, str(source.id), running=False)
            raise
        record_restarted_pods(session, source.id, pod_uids or {})
    finally:
        await api.close()


async def _retire_after_restore(
    session: Session, *, source: Deployment, settings: Settings
) -> None:
    service = session.get(Service, source.service_id)
    if service is None:
        return
    namespace = dns_label(environment_namespace(settings, service.environment_id))
    try:
        api = await load_kubernetes_client(settings)
    except Exception as exc:  # noqa: BLE001 - the restore itself succeeded
        log.warning("could not stop releases replaced by restore %s: %s", source.id, exc)
        return
    try:
        await retire_superseded_releases(
            session, api, service_id=service.id, namespace=namespace, settings=settings
        )
    finally:
        with suppress(Exception):
            await api.close()

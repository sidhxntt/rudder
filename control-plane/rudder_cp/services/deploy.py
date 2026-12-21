"""build -> run -> healthcheck -> route.

This module is where the failure modes the PRD warns about actually live, so
each one is named at the point it is handled rather than in a comment at the top:

  - two deploys racing            -> the D11 advisory lock and supersede pass
  - health check racing the shift -> the liveness re-check before routing
  - a container dying mid-drain   -> drain failures never fail a live deploy

The invariant that matters: a failed deploy is a no-op from the user's
perspective. The previously live container keeps serving through every failure
path below.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from uuid import UUID

import yaml
from kubernetes_asyncio.client import ApiException
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.logs.store import BuildLogStore
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    Environment,
    GitHubImport,
    GitHubImportService,
    Instance,
    InstanceStatus,
    Node,
    NodeStatus,
    Service,
    ServiceManagedCapabilities,
    ServiceOperationsState,
    Volume,
)
from rudder_cp.runtime.kubernetes import (
    AsyncKubernetesApi,
    KubernetesRuntime,
    PublicRouteSpec,
    ServiceSpec,
)
from rudder_cp.runtime.models import ComposeService as KubernetesComposeService
from rudder_cp.runtime.models import KubernetesRelease, dns_label
from rudder_cp.runtime.targets import (
    backup_identity_broker_from,
    cloud_provider,
    load_kubernetes_client,
    runtime_settings_from,
)
from rudder_cp.schemas.common import RudderError
from rudder_cp.services import domains, scheduler, traefik, variables
from rudder_cp.services.agent_client import AgentClient, AgentError
from rudder_cp.services.builder import BuildFailed, BuildRequest, build_image
from rudder_cp.services.compose import (
    IMPORT_FALLBACK_CONTAINER_PORT,
    image_repository,
    well_known_image_port,
)
from rudder_cp.services.github_app import GitHubAppClient, GitHubAppError
from rudder_cp.services.health import is_still_alive, wait_until_healthy
from rudder_cp.services.kubernetes_namespace import environment_namespace
from rudder_cp.services.kubernetes_releases import (
    DATA_ROLES,
    is_catalog_template,
    is_private_data_service,
    kubernetes_release_refusal,
    standalone_is_public,
)
from rudder_cp.services.locks import service_deploy_lock
from rudder_cp.services.operation_reconciler import (
    mark_runtime_operations_failed,
    mark_runtime_operations_progressing,
    reconcile_runtime_operations,
)
from rudder_cp.services.pr_notifications import enqueue_ready_notification
from rudder_cp.services.release_retention import retire_superseded_releases

log = logging.getLogger("rudder_cp.deploy")

# Injected so tests can drive the whole path without BuildKit or a git remote.
Builder = Callable[[BuildRequest, BuildLogStore, Settings], Awaitable[object]]

@dataclass(frozen=True)
class DeployOutcome:
    deployment_id: UUID
    status: DeploymentStatus
    detail: str | None = None


async def run_deployment(
    deployment_id: UUID,
    *,
    session: Session,
    engine: Engine,
    agent: AgentClient,
    store: BuildLogStore,
    settings: Settings,
    builder: Builder = build_image,
) -> DeployOutcome:
    """Take one queued Deployment all the way to live, or fail it cleanly."""
    deployment = session.get(Deployment, deployment_id)
    if deployment is None:
        raise ValueError(f"No such deployment: {deployment_id}")
    recovering = deployment.status in {
        DeploymentStatus.BUILDING,
        DeploymentStatus.DEPLOYING,
    }
    if deployment.status is not DeploymentStatus.QUEUED and not recovering:
        # The worker polls, so a terminal row can be seen again.
        return DeployOutcome(deployment_id, deployment.status, "not queued")

    service = session.get(Service, deployment.service_id)
    if service is None:
        return _fail(session, deployment, "The service was deleted before the deploy started.")

    async with service_deploy_lock(engine, service.id) as acquired:
        if not acquired:
            # Another deploy for this service holds the lock. Leave this one
            # queued; the worker will pick it up again once that one finishes.
            return DeployOutcome(deployment_id, DeploymentStatus.QUEUED, "service busy")
        if recovering:
            # A deploy worker can be interrupted after the image or Compose
            # project exists but before the database receives its final state.
            # Preserve its existing log and continue the same immutable release
            # rather than leaving a forever-open SSE stream in the UI.
            if store.exists(deployment.id):
                await store.append(
                    deployment.id,
                    "resuming interrupted deployment from its existing artifact\n",
                )
            else:
                await _open_deployment_log(store, deployment, service)
        else:
            await _open_deployment_log(store, deployment, service)
        outcome = await _deploy_locked(
            deployment,
            service,
            session=session,
            agent=agent,
            store=store,
            settings=settings,
            builder=builder,
            recovering=recovering,
        )
        await _close_deployment_log(store, outcome)
        return outcome


async def _deploy_locked(
    deployment: Deployment,
    service: Service,
    *,
    session: Session,
    agent: AgentClient,
    store: BuildLogStore,
    settings: Settings,
    builder: Builder,
    recovering: bool = False,
) -> DeployOutcome:
    # Checked before the build so a release that cannot run never consumes
    # BuildKit time. This also covers webhook pushes, PR environments,
    # rollbacks, and recovery, which queue deployments without the API check.
    refusal = kubernetes_release_refusal(session, service, settings)
    if refusal is not None:
        return _fail(session, deployment, refusal.message)

    # ---------------------------------------------------------------- build
    deployment.status = DeploymentStatus.BUILDING
    session.add(deployment)
    session.commit()

    managed_image = service.build_config.get("managed_image")
    rollback_image = deployment.image_tag
    git_token: str | None = None
    if not isinstance(managed_image, str) and not isinstance(rollback_image, str):
        imported = session.exec(
            select(GitHubImport).where(GitHubImport.app_service_id == service.id)
        ).first()
        if imported is not None:
            try:
                git_token = await GitHubAppClient(settings).installation_token(
                    imported.installation_id
                )
            except GitHubAppError as exc:
                return _fail(
                    session,
                    deployment,
                    f"Could not authorize the GitHub App installation. {exc}",
                )

    request = BuildRequest(
        deployment_id=deployment.id,
        service_id=service.id,
        source_repo=service.source_repo or "",
        source_branch=service.source_branch,
        commit_sha=deployment.commit_sha,
        dockerfile_path=service.dockerfile_path,
        container_port=service.container_port,
        start_command=service.start_command,
        git_token=git_token,
        build_env=service.build_config.get("build_env"),
    )
    if isinstance(rollback_image, str):
        # A rollback row is intentionally queued with its image already set.
        # Recovery gets the same efficient, safe path: the image was already
        # pushed before the control-plane interruption, so rebuilding it would
        # create a needless second candidate.
        await store.append(
            deployment.id,
            (
                f"resuming with immutable image {rollback_image}\n"
                if recovering
                else f"reusing immutable image {rollback_image} for rollback\n"
            ),
        )
        result = type(
            "RollbackImage", (), {"image_tag": rollback_image, "commit_sha": deployment.commit_sha}
        )()
    elif isinstance(managed_image, str):
        result = type("ManagedImage", (), {"image_tag": managed_image, "commit_sha": None})()
    else:
        try:
            result = await builder(request, store, settings)
        except BuildFailed as exc:
            return _fail(session, deployment, str(exc))

    deployment.image_tag = getattr(result, "image_tag", None)
    deployment.commit_sha = getattr(result, "commit_sha", deployment.commit_sha)
    provider = cloud_provider(settings)
    # A catalog template runs its reviewed tag exactly as the same add-on does
    # inside an imported graph; every user-supplied or built image must be an
    # immutable reference where the provider requires one.
    if provider.requires_immutable_digest and not is_catalog_template(session, service):
        if not isinstance(deployment.image_tag, str):
            return _fail(
                session,
                deployment,
                f"{provider.display_name} release has no immutable image artifact.",
            )
        try:
            provider.validate_image_reference(deployment.image_tag)
        except ValueError as exc:
            return _fail(session, deployment, str(exc))

    imported = session.exec(
        select(GitHubImport).where(GitHubImport.app_service_id == service.id)
    ).first()
    if imported is not None:
        if settings.runtime == "kubernetes":
            return await _deploy_imported_kubernetes(
                deployment,
                service,
                imported,
                session=session,
                store=store,
                settings=settings,
            )
        return await _deploy_imported_compose(
            deployment,
            service,
            imported,
            session=session,
            agent=agent,
            store=store,
            settings=settings,
            recovering=recovering,
        )
    if settings.runtime == "kubernetes":
        # Never fall through to the Docker node-agent path below: on the
        # Kubernetes runtime a directly created service is a one-member
        # release in its environment namespace.
        return await _deploy_standalone_kubernetes(
            deployment,
            service,
            session=session,
            store=store,
            settings=settings,
        )

    # ------------------------------------------------------------- deploying
    # Supersede here, not at queue time: an older build that is still running
    # keeps its container alive until this one is actually ready to replace it.
    deployment.status = DeploymentStatus.DEPLOYING
    session.add(deployment)
    _supersede_older(session, deployment)
    session.commit()
    placement_intents: list[Instance] = []
    try:
        env = await variables.resolve_service_env(session, service.id)
        # Persist capacity and Instance intents in one transaction before
        # remote Docker I/O.  replica_count is desired state: every requested
        # replica receives a reservation and durable intent, rather than one
        # container being started regardless of the Service setting.
        placement_intents = list(
            session.exec(
                select(Instance).where(
                    Instance.deployment_id == deployment.id,
                    Instance.status == InstanceStatus.STARTING,
                )
            ).all()
        )
        if len(placement_intents) > service.replica_count:
            raise ValueError("Deployment has more pending replicas than the service desires.")
        for placement_intent in placement_intents:
            if session.get(Node, placement_intent.node_id) is None:
                raise ValueError("The reserved deployment node no longer exists.")

        # Reserve capacity while the scheduler's row locks are held, then
        # commit before making remote agent calls. Holding a database
        # transaction open across Docker/image-pull I/O blocks the selected
        # node's heartbeat and can make a healthy node look unavailable.
        while len(placement_intents) < service.replica_count:
            node = scheduler.select_node_for_service(session, service)
            # A named Docker volume is host-local. Pin every unassigned
            # declaration before the remote create call so every later replica
            # and deployment is forced back to this node; losing the node is
            # safer than silently starting empty storage elsewhere.
            for volume in session.exec(select(Volume).where(Volume.service_id == service.id)).all():
                if volume.node_id is None:
                    volume.node_id = node.id
                    session.add(volume)
            node.cpu_allocated += service.cpu_limit
            node.memory_allocated_mb += service.memory_limit_mb
            placement_intent = Instance(
                deployment_id=deployment.id,
                node_id=node.id,
                status=InstanceStatus.STARTING,
                started_at=datetime.now(UTC),
            )
            session.add(node)
            session.add(placement_intent)
            placement_intents.append(placement_intent)
        session.commit()
    except Exception as exc:
        # The reservations above are deliberately committed together. If
        # scheduling a later replica fails, rollback the whole transaction so
        # the failed candidate cannot leak capacity for earlier replicas.
        session.rollback()
        deployment = session.get(Deployment, deployment.id) or deployment
        # Reference resolution errors are written for the user to read.
        return _fail(session, deployment, str(exc))

    volumes = {
        f"rudder-volume-{volume.id}": {"bind": volume.mount_path, "mode": "rw"}
        for volume in session.exec(select(Volume).where(Volume.service_id == service.id)).all()
    }
    for replica_index, instance in enumerate(placement_intents, start=1):
        node = session.get(Node, instance.node_id)
        if node is None:
            await _discard_replicas(agent, session, placement_intents, service)
            return _fail(session, deployment, "The reserved deployment node no longer exists.")
        node_agent = agent.for_node(node.ip_address)
        if instance.container_id is None:
            suffix = "" if service.replica_count == 1 else f"-r{replica_index}"
            container_name = f"rudder-{service.name}-{str(deployment.id)[:8]}{suffix}"
            try:
                state = await node_agent.create_container(
                    image=deployment.image_tag or "",
                    name=container_name,
                    env=env,
                    container_port=service.container_port,
                    cpu_limit=service.cpu_limit,
                    memory_limit_mb=service.memory_limit_mb,
                    network=settings.docker_network,
                    labels={
                        "rudder.service": str(service.id),
                        "rudder.deployment": str(deployment.id),
                    },
                    network_aliases=[service.name] if isinstance(managed_image, str) else [],
                    volumes=volumes,
                    command=(
                        service.build_config.get("command")
                        if isinstance(managed_image, str)
                        else None
                    ),
                )
            except AgentError as exc:
                await _discard_replicas(agent, session, placement_intents, service)
                return _fail(session, deployment, f"Could not start the container. {exc}")
            instance.container_id = state.id
            session.add(instance)
            session.commit()

    # ------------------------------------------------------------- health
    for instance in placement_intents:
        node = session.get(Node, instance.node_id)
        if node is None:
            await _discard_replicas(agent, session, placement_intents, service)
            return _fail(
                session,
                deployment,
                "The selected Rudder node is no longer available for health checks.",
            )
        node_agent = agent.for_node(node.ip_address)
        if instance.container_id is None:
            await _discard_replicas(agent, session, placement_intents, service)
            return _fail(
                session,
                deployment,
                "A replica was created without a container identifier.",
            )
        outcome = await wait_until_healthy(
            node_agent,
            instance.container_id,
            path=service.health_check_path,
            port=service.health_check_port or service.container_port,
            settings=settings,
            protocol="tcp" if isinstance(managed_image, str) else "http",
        )
        if not outcome.healthy:
            await _discard_replicas(agent, session, placement_intents, service)
            return _fail(session, deployment, outcome.reason or "Health check failed.")

        # The container answered 200 at some point in the last few seconds.
        # Check every replica again at the moment traffic is shifted.
        if not await is_still_alive(node_agent, instance.container_id):
            await _discard_replicas(agent, session, placement_intents, service)
            return _fail(
                session,
                deployment,
                "A replica passed its health check and then stopped before "
                "traffic could be shifted to it.",
            )

    # A permanent deployment URL is part of a successful release contract.
    # Create it before the one promotion commit so a routing artifact failure
    # cannot leave a live deployment without its immutable URL.
    # A private data service (database, cache, ...) is never routed, so it
    # gets no pinned URL that would only answer 404.
    if not is_private_data_service(service):
        try:
            await domains.create_deployment_domain(session, deployment=deployment)
        except RudderError as exc:
            await _discard_replicas(agent, session, placement_intents, service)
            return _fail(
                session, deployment, f"Could not create permanent deployment URL. {exc}"
            )

    # ------------------------------------------------------------- shift
    for instance in placement_intents:
        instance.status = InstanceStatus.HEALTHY
        node = session.get(Node, instance.node_id)
        if node is not None:
            instance.missing_after_heartbeat_generation = node.heartbeat_generation + 1
        session.add(instance)
    deployment.status = DeploymentStatus.LIVE
    deployment.became_live_at = datetime.now(UTC)
    session.add(deployment)
    _supersede_previously_live(session, deployment)
    session.commit()

    # A successful release stays running as an immutable restore target. A
    # rollback changes the live pointer and Traefik configuration instead of
    # rebuilding or restarting that historical release.
    # Domains resolve through the live Deployment, so routing is regenerated
    # after the status flip, never before it.
    await traefik.render_all(session, settings)
    enqueue_ready_notification(session, deployment=deployment, service=service, settings=settings)

    return DeployOutcome(deployment.id, DeploymentStatus.LIVE)


def _release_node_capacity(session: Session, node_id: UUID, service: Service) -> None:
    """Undo a reservation made before an unsuccessful container start.

    Reservations are committed before network I/O so heartbeats remain
    independent of long pulls.  Every failure before the deployment becomes
    live must therefore return that capacity deterministically.
    """
    node = session.get(Node, node_id)
    if node is None:
        return
    node.cpu_allocated = max(0.0, node.cpu_allocated - service.cpu_limit)
    node.memory_allocated_mb = max(0, node.memory_allocated_mb - service.memory_limit_mb)
    session.add(node)
    session.commit()


async def _discard_replicas(
    agent: AgentClient,
    session: Session,
    instances: list[Instance],
    service: Service,
) -> None:
    """Stop a failed candidate and return each replica's reservation exactly once."""
    for instance in instances:
        if instance.status is InstanceStatus.STOPPED:
            continue
        await _discard(agent, session, instance, drain_seconds=0)
        _release_node_capacity(session, instance.node_id, service)


async def _deploy_imported_compose(
    deployment: Deployment,
    service: Service,
    imported: GitHubImport,
    *,
    session: Session,
    agent: AgentClient,
    store: BuildLogStore,
    settings: Settings,
    recovering: bool = False,
) -> DeployOutcome:
    """Start an imported application as an isolated candidate Compose project.

    Every candidate has its own Compose namespace.  This lets the old release
    continue serving until the new app container is healthy and Traefik is
    shifted; a failed candidate is simply brought down without changing routes.
    """
    deployment.status = DeploymentStatus.DEPLOYING
    session.add(deployment)
    _supersede_older(session, deployment)
    session.commit()
    try:
        env = await variables.resolve_service_env(session, service.id)
        manifest = await _compose_runtime_manifest(
            session,
            imported=imported,
            app_service=service,
            image=deployment.image_tag or "",
            app_env=env,
            docker_network=settings.docker_network,
        )
    except (ValueError, yaml.YAMLError) as exc:
        return _fail(session, deployment, f"Could not prepare the Compose release. {exc}")

    project_name = _compose_release_name(imported, deployment)

    # A restart can happen after ``compose up`` succeeds but before the
    # control plane creates Instance rows.  Do not reject that real candidate
    # merely because its node has not sent its first post-restart heartbeat
    # yet.  First find the already-running project on every registered agent;
    # only a brand-new release needs a fresh scheduling decision.
    node: Node | None = None
    node_agent: AgentClient | None = None
    states = []
    # ``select_node_for_service`` locks its chosen Node row.  That lock must
    # only cover placement + reservation, never the Docker/Compose request:
    # an agent heartbeat updates the same Node and otherwise waits behind a
    # potentially slow image pull.  Apart from making a healthy node appear
    # unreachable, that can strand the deployment in ``deploying``.
    capacity_reserved = False
    if recovering:
        for candidate in session.exec(select(Node).order_by(Node.hostname)).all():
            candidate_agent = agent.for_node(candidate.ip_address)
            try:
                candidate_states = await candidate_agent.compose_ps(project_name=project_name)
            except AgentError:
                continue
            if candidate_states:
                node = candidate
                node_agent = candidate_agent
                states = candidate_states
                await _append_release_log(
                    store,
                    deployment.id,
                    f"found existing Compose candidate on {candidate.hostname}; resuming release\n",
                )
                break

    if node is None or node_agent is None:
        try:
            # Placement is a precondition for creating a candidate stack.
            # Starting Compose first can orphan live containers when capacity
            # is unavailable.
            node = scheduler.select_node_for_service(session, service)
        except ValueError as exc:
            return _fail(session, deployment, str(exc))
        node_agent = agent.for_node(node.ip_address)
        try:
            # Persist the reservation before contacting the remote agent.  It
            # closes the scheduler transaction and prevents a second release
            # from overbooking this node while Compose is starting.
            node.cpu_allocated += service.cpu_limit
            node.memory_allocated_mb += service.memory_limit_mb
            session.add(node)
            session.commit()
            capacity_reserved = True
            compose_result = await node_agent.compose_up(
                project_name=project_name,
                manifest=manifest,
            )
            # Logging must never hold a real release hostage. In particular, a
            # browser can have several stale SSE readers attached during local
            # development; if a filesystem executor stalls, continue the
            # Compose lifecycle and surface a warning in the control-plane log
            # instead.
            await _append_release_log(store, deployment.id, compose_result.log)
            states = await node_agent.compose_ps(project_name=project_name)
        except AgentError as exc:
            if capacity_reserved:
                _release_node_capacity(session, node.id, service)
            return _fail(session, deployment, f"Could not start the Compose project. {exc}")

    compose_service = service.build_config.get("compose_service", "app")
    if not isinstance(compose_service, str):
        await _compose_down_safely(node_agent, project_name)
        if capacity_reserved:
            _release_node_capacity(session, node.id, service)
        return _fail(session, deployment, "The imported application has no Compose service name.")
    state_by_service = {state.service: state for state in states if state.container_id}
    app_state = state_by_service.get(compose_service)
    if app_state is None:
        await _compose_down_safely(node_agent, project_name)
        if capacity_reserved:
            _release_node_capacity(session, node.id, service)
        return _fail(
            session,
            deployment,
            f"Compose did not report a running container for {compose_service!r}.",
        )

    graph = session.exec(
        select(GitHubImportService).where(GitHubImportService.github_import_id == imported.id)
    )
    mappings = graph.all()
    missing = sorted(
        mapping.compose_service
        for mapping in mappings
        if mapping.compose_service not in state_by_service
    )
    if missing:
        await _compose_down_safely(node_agent, project_name)
        if capacity_reserved:
            _release_node_capacity(session, node.id, service)
        return _fail(
            session,
            deployment,
            "Compose did not report running containers for " + ", ".join(missing) + ".",
        )
    managed_compose_services = (
        {mapping.compose_service for mapping in mappings} if mappings else {compose_service}
    )
    instances_by_service = {
        compose_name: Instance(
            deployment_id=deployment.id,
            node_id=node.id,
            container_id=state_by_service[compose_name].container_id,
            compose_service=compose_name,
            status=InstanceStatus.STARTING,
            started_at=datetime.now(UTC),
        )
        for compose_name in managed_compose_services
    }
    for instance in instances_by_service.values():
        session.add(instance)

    # Recovery may have found a candidate started by a process that exited
    # before reserving capacity. Fresh candidates were reserved above, before
    # the remote call, so never charge them twice.
    if not capacity_reserved:
        node.cpu_allocated += service.cpu_limit
        node.memory_allocated_mb += service.memory_limit_mb
        session.add(node)

    session.commit()

    outcome = await wait_until_healthy(
        node_agent,
        app_state.container_id,
        path=service.health_check_path,
        port=service.health_check_port or service.container_port,
        settings=settings,
    )
    if not outcome.healthy:
        for instance in instances_by_service.values():
            await _discard(agent, session, instance, drain_seconds=0)
        await _compose_down_safely(node_agent, project_name)
        # Compose candidates reserve the main service's capacity immediately
        # before health checks. A rejected candidate must release that single
        # reservation; otherwise repeated failed imports eventually make an
        # otherwise idle node look full.
        _release_node_capacity(session, node.id, service)
        return _fail(
            session, deployment, outcome.reason or "Compose application health check failed."
        )
    stopped = [
        compose_name
        for compose_name, state in state_by_service.items()
        if compose_name in instances_by_service
        and not await is_still_alive(node_agent, state.container_id)
    ]
    if stopped:
        for instance in instances_by_service.values():
            await _discard(agent, session, instance, drain_seconds=0)
        await _compose_down_safely(node_agent, project_name)
        _release_node_capacity(session, node.id, service)
        return _fail(
            session,
            deployment,
            "Compose services stopped before traffic could be shifted: " + ", ".join(stopped) + ".",
        )

    # A deployment URL is an immutable part of a successful promotion.  Add
    # it to the same transaction as the LIVE transition so a failed hostname
    # reservation never leaves a candidate serving without its rollback URL.
    try:
        await domains.create_deployment_domain(session, deployment=deployment)
    except RudderError as exc:
        for instance in instances_by_service.values():
            await _discard(agent, session, instance, drain_seconds=0)
        await _compose_down_safely(node_agent, project_name)
        _release_node_capacity(session, node.id, service)
        return _fail(session, deployment, f"Could not create the permanent deployment URL. {exc}")

    for mapping in mappings:
        mapping.container_id = state_by_service[mapping.compose_service].container_id
        session.add(mapping)
    for instance in instances_by_service.values():
        instance.status = InstanceStatus.HEALTHY
        instance.missing_after_heartbeat_generation = node.heartbeat_generation + 1
        session.add(instance)
    deployment.status = DeploymentStatus.LIVE
    deployment.became_live_at = datetime.now(UTC)
    session.add(deployment)
    _supersede_previously_live(session, deployment)
    # Keep each Compose candidate alive as an immutable rollback target.
    session.commit()
    await traefik.render_all(session, settings)
    enqueue_ready_notification(session, deployment=deployment, service=service, settings=settings)
    return DeployOutcome(deployment.id, DeploymentStatus.LIVE)


@dataclass(frozen=True)
class _ReleaseMember:
    """One Rudder service inside a Kubernetes release.

    ``name`` is the member's Kubernetes name: the Compose service name for an
    imported graph, the Rudder service name for a standalone service.
    """

    service_id: UUID
    name: str
    stateful: bool
    mapping: GitHubImportService | None = None


MemberBuilder = Callable[
    [Domain | None], Awaitable[list[tuple[_ReleaseMember, KubernetesComposeService]]]
]


async def _deploy_imported_kubernetes(
    deployment: Deployment,
    service: Service,
    imported: GitHubImport,
    *,
    session: Session,
    store: BuildLogStore,
    settings: Settings,
) -> DeployOutcome:
    """Release an imported Compose graph through the Kubernetes runtime."""
    app_mapping = session.exec(
        select(GitHubImportService).where(
            GitHubImportService.github_import_id == imported.id,
            GitHubImportService.service_id == service.id,
        )
    ).first()
    return await _release_on_kubernetes(
        deployment,
        service,
        project_id=imported.project_id,
        build_members=imported_members_builder(
            deployment, service, imported, session=session, settings=settings
        ),
        # Only a publicly routed application gets a deployment-pinned URL; a
        # private graph has no Ingress the pinned host could resolve through.
        routes_permanent_url=app_mapping is not None and app_mapping.is_public,
        session=session,
        store=store,
        settings=settings,
    )


def imported_members_builder(
    deployment: Deployment,
    service: Service,
    imported: GitHubImport,
    *,
    session: Session,
    settings: Settings,
) -> MemberBuilder:
    """Describe every member of an imported graph for ``deployment``'s image.

    Used by a release and by the in-place data-operation path
    (``services.data_operations``), so both render a member identically.
    """

    async def build_members(
        permanent_domain: Domain | None,
    ) -> list[tuple[_ReleaseMember, KubernetesComposeService]]:
        app_env = await variables.resolve_service_env(session, service.id)
        manifest = await _compose_runtime_manifest(
            session,
            imported=imported,
            app_service=service,
            image=deployment.image_tag or "",
            app_env=app_env,
            docker_network=settings.docker_network,
        )
        document = yaml.safe_load(manifest)
        if not isinstance(document, dict) or not isinstance(document.get("services"), dict):
            raise ValueError("stored manifest has no services mapping")
        services_document = document["services"]
        mappings = session.exec(
            select(GitHubImportService).where(GitHubImportService.github_import_id == imported.id)
        ).all()
        if not mappings:
            raise ValueError("the imported application has no service graph")
        members: list[tuple[_ReleaseMember, KubernetesComposeService]] = []
        for mapping in mappings:
            raw = services_document.get(mapping.compose_service)
            member_service = session.get(Service, mapping.service_id)
            if not isinstance(raw, dict) or member_service is None:
                raise ValueError(f"stored manifest is missing {mapping.compose_service!r}")
            image = raw.get("image")
            if not isinstance(image, str) or not image:
                raise ValueError(f"Kubernetes release has no image for {mapping.compose_service!r}")
            command = _compose_command(raw.get("command"))
            volume = session.exec(
                select(Volume).where(Volume.service_id == member_service.id)
            ).first()
            port = _kubernetes_member_port(
                raw,
                image=image,
                recorded_port=member_service.container_port,
                routed=mapping.is_public or mapping.service_id == service.id,
            )
            member_environment = _merge_compose_environment(
                raw.get("environment"),
                await variables.resolve_service_env(session, member_service.id),
            )
            public_domain = None
            if mapping.is_public:
                public_domain = _public_domain(session, member_service.id)
            stateful = mapping.role in _KUBERNETES_STATEFUL_ROLES
            volume_mount_path = (
                _kubernetes_data_mount_path(
                    mapping.compose_service,
                    raw,
                    image=image,
                    recorded_mount_path=volume.mount_path if volume is not None else None,
                )
                if stateful
                else (volume.mount_path if volume is not None else None)
            )
            members.append(
                (
                    _ReleaseMember(
                        service_id=mapping.service_id,
                        name=mapping.compose_service,
                        stateful=stateful,
                        mapping=mapping,
                    ),
                    KubernetesComposeService(
                        name=mapping.compose_service,
                        image=image,
                        port=port,
                        command=command,
                        environment=member_environment,
                        public=mapping.is_public,
                        public_host=public_domain.hostname if public_domain is not None else None,
                        permanent_public_host=(
                            permanent_domain.hostname
                            if permanent_domain is not None
                            and mapping.service_id == service.id
                            and mapping.is_public
                            else None
                        ),
                        stateful=stateful,
                        volume_mount_path=volume_mount_path,
                        managed_database_engine=_managed_database_engine(
                            session, member_service.id
                        ),
                        operations=_desired_operations(session, member_service.id),
                    ),
                )
            )
        return members

    return build_members


async def _deploy_standalone_kubernetes(
    deployment: Deployment,
    service: Service,
    *,
    session: Session,
    store: BuildLogStore,
    settings: Settings,
) -> DeployOutcome:
    """Release a directly created service as a one-member Kubernetes release.

    The member is described with the same model an imported graph uses, so it
    gets the same namespace, quota, NetworkPolicy, readiness gate, Ingress
    promotion, CloudNativePG mapping and operation reconciliation. Its name is
    the Rudder service name: a template stays reachable as ``postgres`` or
    ``redis`` (a stateful member's Service is named after it), and a stateless
    member also gets a stable private Service under its plain name, moved to
    the candidate only after readiness.
    """
    environment = session.get(Environment, service.environment_id)
    if environment is None:
        return _fail(session, deployment, "The service's environment no longer exists.")
    return await _release_on_kubernetes(
        deployment,
        service,
        project_id=environment.project_id,
        build_members=standalone_members_builder(deployment, service, session=session),
        # A private data service (database, cache, ...) or a portless worker
        # has no Ingress, so it never gets a deployment-pinned URL either.
        routes_permanent_url=standalone_is_public(service),
        session=session,
        store=store,
        settings=settings,
    )


def standalone_members_builder(
    deployment: Deployment, service: Service, *, session: Session
) -> MemberBuilder:
    """Describe a standalone service as a one-member release of ``deployment``."""

    async def build_members(
        permanent_domain: Domain | None,
    ) -> list[tuple[_ReleaseMember, KubernetesComposeService]]:
        image = deployment.image_tag
        if not isinstance(image, str) or not image:
            raise ValueError(f"Kubernetes release has no image for {service.name!r}")
        managed_image = service.build_config.get("managed_image")
        volume = session.exec(select(Volume).where(Volume.service_id == service.id)).first()
        managed_database_engine = _managed_database_engine(session, service.id)
        # A volume is what makes a standalone member stateful: it becomes a
        # StatefulSet with a PersistentVolumeClaim under its plain name. A
        # catalog PostgreSQL primary is a CloudNativePG Cluster, also under its
        # plain name, whose operator owns the storage.
        stateful = volume is not None or managed_database_engine is not None
        public = standalone_is_public(service)
        port = service.container_port if service.container_port > 0 else None
        public_domain = _public_domain(session, service.id) if public else None
        return [
            (
                _ReleaseMember(service_id=service.id, name=service.name, stateful=stateful),
                KubernetesComposeService(
                    name=service.name,
                    image=image,
                    port=port,
                    command=(
                        _compose_command(service.build_config.get("command"))
                        if isinstance(managed_image, str)
                        else None
                    ),
                    environment=await variables.resolve_service_env(session, service.id),
                    public=public,
                    public_host=public_domain.hostname if public_domain is not None else None,
                    permanent_public_host=(
                        permanent_domain.hostname
                        if public and permanent_domain is not None
                        else None
                    ),
                    stateful=stateful,
                    volume_mount_path=volume.mount_path if volume is not None else None,
                    managed_database_engine=managed_database_engine,
                    operations=_standalone_operations(session, service),
                    stable_alias=not stateful,
                ),
            )
        ]

    return build_members


def _public_domain(session: Session, service_id: UUID) -> Domain | None:
    return session.exec(
        select(Domain)
        .where(Domain.service_id == service_id)
        .order_by(Domain.is_system.desc(), Domain.created_at)
    ).first()


def _managed_database_engine(session: Session, service_id: UUID) -> str | None:
    """Only a catalog-authored PostgreSQL primary becomes a CloudNativePG Cluster."""
    capability = session.exec(
        select(ServiceManagedCapabilities).where(
            ServiceManagedCapabilities.service_id == service_id
        )
    ).first()
    return (
        "postgres"
        if capability is not None
        and capability.source == "catalog"
        and capability.database_engine == "postgres"
        and capability.data_role == "primary"
        else None
    )


def _desired_operations(session: Session, service_id: UUID) -> dict[str, object]:
    operations_state = session.exec(
        select(ServiceOperationsState).where(ServiceOperationsState.service_id == service_id)
    ).first()
    return dict(operations_state.desired) if operations_state is not None else {}


def _standalone_operations(session: Session, service: Service) -> dict[str, object]:
    """Desired operations, with the service's own replica count as the default.

    A standalone service's ``replica_count`` is its scale on the Docker
    runtime. Keep that meaning on Kubernetes until an operation sets an
    explicit replica count or an autoscaler.
    """
    operations = _desired_operations(session, service.id)
    if (
        "replicas" not in operations
        and "autoscaling" not in operations
        and service.replica_count > 1
    ):
        operations["replicas"] = service.replica_count
    return operations


async def _release_on_kubernetes(
    deployment: Deployment,
    service: Service,
    *,
    project_id: UUID,
    build_members: MemberBuilder,
    routes_permanent_url: bool,
    session: Session,
    store: BuildLogStore,
    settings: Settings,
) -> DeployOutcome:
    """Apply a release, wait for readiness, persist LIVE, then promote traffic.

    Shared by imported graphs and standalone services. Kubernetes owns pod
    placement and readiness. The ``Instance`` schema still requires a node
    reference, so a managed cluster uses an accounting-only virtual node;
    neither it nor any legacy Rudder agent schedules individual pods.

    ``routes_permanent_url`` is False for a release with no public route (a
    private database, cache or worker): it gets no deployment-pinned domain,
    because nothing would route that hostname.

    After promotion, superseded releases of the same service are stopped
    (scaled to zero) and those beyond the retention count are pruned; see
    :func:`services.release_retention.retire_superseded_releases`.
    """
    deployment.status = DeploymentStatus.DEPLOYING
    session.add(deployment)
    _supersede_older(session, deployment)
    session.commit()
    # Keep the prior live pointer before the candidate is committed.  Route
    # promotion is an external side effect and can fail after that commit; in
    # that case this is the exact immutable release the stable Ingress must
    # be put back on.
    previous_live = session.exec(
        select(Deployment).where(
            Deployment.service_id == service.id,
            Deployment.id != deployment.id,
            Deployment.status == DeploymentStatus.LIVE,
        )
    ).first()
    anchor_node = _kubernetes_accounting_anchor(session, settings)
    if anchor_node is None:
        return _fail(
            session,
            deployment,
            "No healthy Rudder node is available to account for this Kubernetes release.",
        )
    api: AsyncKubernetesApi | None = None
    runtime: KubernetesRuntime | None = None
    members: list[_ReleaseMember] = []
    new_stateful: list[str] = []
    namespace = ""
    permanent_domain: Domain | None = None
    try:
        # Reserve the immutable hostname before Kubernetes can update the
        # stable route.  The host is then rendered as its own release-scoped
        # Ingress below, rather than merely being a database artifact.
        if routes_permanent_url:
            permanent_domain = await domains.create_deployment_domain(
                session, deployment=deployment
            )
        built = await build_members(permanent_domain)
        members = [member for member, _ in built]
        # Stateful members this release creates for the first time. They are
        # shared across releases, so candidate cleanup never selects them;
        # failure compensation removes them explicitly below.
        new_stateful = _new_stateful_members(session, service.id, built)
        namespace = dns_label(environment_namespace(settings, service.environment_id))
        runtime_settings = runtime_settings_from(settings)
        api = await load_kubernetes_client(settings)
        runtime = KubernetesRuntime(
            api,
            runtime_settings,
            backup_identity_broker=backup_identity_broker_from(settings),
        )
        mark_runtime_operations_progressing(
            session, service_ids=[member.service_id for member in members]
        )
        await _append_release_log(
            store,
            deployment.id,
            f"applying Kubernetes release in namespace {namespace}\n",
        )
        result = await runtime.apply(
            KubernetesRelease(
                namespace=namespace,
                release_id=str(deployment.id),
                services=tuple(spec for _, spec in built),
            ),
            project_id=str(project_id),
            environment_id=str(service.environment_id),
            on_progress=lambda text: _append_release_log(store, deployment.id, text),
            # A Kubernetes Ingress is the user-visible commit.  Do not shift
            # it while the database can still reject the LIVE transition.
            promote_public_routes=False,
        )
    except (ApiException, OSError, ValueError, yaml.YAMLError, RuntimeError, RudderError) as exc:
        if api is not None and namespace:
            try:
                await api.delete_release(namespace, str(deployment.id))
                await _append_release_log(
                    store,
                    deployment.id,
                    "kubernetes: removed candidate after promotion failed\n",
                )
            except (ApiException, OSError) as cleanup_exc:
                log.warning(
                    "could not remove failed Kubernetes candidate %s: %s",
                    deployment.id,
                    cleanup_exc,
                )
            await _remove_new_stateful_members(
                api, namespace, new_stateful, store=store, deployment_id=deployment.id
            )
        if permanent_domain is not None:
            session.delete(permanent_domain)
        if members:
            mark_runtime_operations_failed(
                session,
                service_ids=[member.service_id for member in members],
                reason=f"Kubernetes release failed before readiness: {exc}",
            )
        if api is not None:
            # The async Kubernetes client owns a network session. A deployment
            # failure must not leak it and eventually starve later releases.
            with suppress(Exception):
                await api.close()
        return _fail(session, deployment, f"Could not apply Kubernetes release. {exc}")

    for member in members:
        pod_id = result.pod_ids[member.name]
        if member.mapping is not None:
            member.mapping.container_id = pod_id
            session.add(member.mapping)
        session.add(
            Instance(
                deployment_id=deployment.id,
                node_id=anchor_node.id,
                container_id=pod_id,
                compose_service=member.name,
                status=InstanceStatus.HEALTHY,
                started_at=datetime.now(UTC),
            )
        )
        reconcile_runtime_operations(
            session,
            service_id=member.service_id,
            runtime_observed=result.operation_observed.get(member.name, {}),
        )
    deployment.status = DeploymentStatus.LIVE
    deployment.became_live_at = datetime.now(UTC)
    session.add(deployment)
    _supersede_previously_live(session, deployment)
    try:
        session.commit()
    except Exception as exc:
        # The candidate is ready but no public Ingress has been touched yet.
        # Roll back the database transaction and remove only this immutable
        # release, leaving the previous live route and deployment intact.
        session.rollback()
        if api is not None and namespace:
            with suppress(ApiException, OSError):
                await api.delete_release(namespace, str(deployment.id))
            await _remove_new_stateful_members(
                api, namespace, new_stateful, store=store, deployment_id=deployment.id
            )
        if permanent_domain is not None:
            persisted_domain = session.get(Domain, permanent_domain.id)
            if persisted_domain is not None:
                session.delete(persisted_domain)
        if members:
            mark_runtime_operations_failed(
                session,
                service_ids=[member.service_id for member in members],
                reason=f"Kubernetes release state could not be persisted: {exc}",
            )
        if api is not None:
            with suppress(Exception):
                await api.close()
        deployment = session.get(Deployment, deployment.id) or deployment
        return _fail(
            session,
            deployment,
            f"Could not persist Kubernetes release before routing traffic. {exc}",
        )
    try:
        assert runtime is not None
        # Private names first: once the public route moves, the candidate can
        # already reach its siblings by their stable names.
        await runtime.promote_stable_services(
            namespace,
            result.stable_services,
            on_progress=lambda text: _append_release_log(store, deployment.id, text),
        )
        await runtime.promote_public_routes(
            namespace,
            result.public_routes,
            on_progress=lambda text: _append_release_log(store, deployment.id, text),
        )
    except Exception as exc:
        # A route update can fail after one stable Ingress has already been
        # replaced. Restore every previous stable route and private name
        # before deleting the candidate-labelled resources; otherwise an
        # ingress failure would leave the database and traffic pointing at
        # different releases.
        restore_error: Exception | None = None
        previous_services = _previous_kubernetes_stable_services(
            result.stable_services, previous_live=previous_live, namespace=namespace
        )
        previous_routes = _previous_kubernetes_public_routes(
            result.public_routes,
            previous_live=previous_live,
            namespace=namespace,
            members=members,
        )
        try:
            if previous_services:
                await runtime.promote_stable_services(namespace, previous_services)
            if previous_routes:
                await runtime.promote_public_routes(
                    namespace,
                    previous_routes,
                    on_progress=lambda text: _append_release_log(store, deployment.id, text),
                )
        except Exception as rollback_exc:
            restore_error = rollback_exc
        if restore_error is None:
            try:
                assert api is not None
                await api.delete_release(namespace, str(deployment.id))
            except Exception as cleanup_exc:
                restore_error = cleanup_exc
            else:
                await _remove_new_stateful_members(
                    api, namespace, new_stateful, store=store, deployment_id=deployment.id
                )

        if restore_error is None:
            # Revert the durable pointer only after Kubernetes is back on the
            # former release.  This is deliberately idempotent: a retry sees
            # the old stable routes and a failed candidate with no resources.
            candidate = session.get(Deployment, deployment.id) or deployment
            if previous_live is not None:
                previous = session.get(Deployment, previous_live.id)
                if previous is not None:
                    previous.status = DeploymentStatus.LIVE
                    session.add(previous)
            for instance in session.exec(
                select(Instance).where(Instance.deployment_id == candidate.id)
            ).all():
                instance.status = InstanceStatus.STOPPED
                instance.stopped_at = datetime.now(UTC)
                session.add(instance)
            candidate.status = DeploymentStatus.FAILED
            candidate.error_message = f"Could not promote Kubernetes public routes. {exc}"
            session.add(candidate)
            if permanent_domain is not None:
                persisted_domain = session.get(Domain, permanent_domain.id)
                if persisted_domain is not None:
                    session.delete(persisted_domain)
            if members:
                mark_runtime_operations_failed(
                    session,
                    service_ids=[member.service_id for member in members],
                    reason=f"Kubernetes public-route promotion failed: {exc}",
                )
            session.commit()
            await _append_release_log(
                store,
                deployment.id,
                "kubernetes: restored prior public routes after promotion failure\n",
            )
            return DeployOutcome(candidate.id, DeploymentStatus.FAILED, candidate.error_message)

        # We cannot safely claim either release is live while the restoration
        # itself is uncertain. Keep the persisted candidate pointer intact so
        # the reconciler can retry from the known externally-visible state.
        raise RuntimeError(
            f"Could not promote Kubernetes public routes: {exc}; "
            f"rollback was not completed: {restore_error}"
        ) from exc
    else:
        # The new release serves all traffic. Stop the releases it replaced
        # and prune the ones beyond retention. Best effort: a failure here is
        # logged and never fails the release that just went live.
        assert api is not None
        await retire_superseded_releases(
            session,
            api,
            service_id=service.id,
            namespace=namespace,
            settings=settings,
            on_progress=lambda text: _append_release_log(store, deployment.id, text),
        )
    finally:
        if api is not None:
            with suppress(Exception):
                await api.close()
    await _append_release_log(
        store,
        deployment.id,
        "Kubernetes release is ready; public routes were promoted after readiness.\n",
    )
    enqueue_ready_notification(session, deployment=deployment, service=service, settings=settings)
    return DeployOutcome(deployment.id, DeploymentStatus.LIVE)


# --------------------------------------------------------------------- helpers


def _new_stateful_members(
    session: Session,
    owner_id: UUID,
    built: list[tuple[_ReleaseMember, KubernetesComposeService]],
) -> list[str]:
    """StatefulSet members no successful release of ``owner_id`` has run yet.

    A stateful member's StatefulSet is shared by every release, so it exists
    before this candidate only if an earlier release went live with it (every
    live release records one ``Instance`` per member). A CloudNativePG member
    is excluded: its operator owns the Cluster's storage, so failure
    compensation never deletes it.
    """
    released = set(
        session.exec(
            select(Instance.compose_service)
            .join(Deployment, Deployment.id == Instance.deployment_id)  # type: ignore[arg-type]
            .where(
                Deployment.service_id == owner_id,
                Deployment.status.in_(  # type: ignore[attr-defined]
                    [DeploymentStatus.LIVE, DeploymentStatus.SUPERSEDED]
                ),
            )
        ).all()
    )
    return [
        member.name
        for member, spec in built
        if member.stateful
        and spec.managed_database_engine is None
        and member.name not in released
    ]


async def _remove_new_stateful_members(
    api: AsyncKubernetesApi,
    namespace: str,
    names: list[str],
    *,
    store: BuildLogStore,
    deployment_id: UUID,
) -> None:
    """Failure compensation for StatefulSets the failed release created.

    ``delete_release`` selects only release-labelled objects, so a never-ready
    StatefulSet created by a failed first release would otherwise keep
    restarting in the namespace. Its PersistentVolumeClaim is retained, as
    for every failed candidate.
    """
    for name in names:
        try:
            await api.delete_stateful_member(namespace, name)
        except Exception as exc:  # noqa: BLE001 - compensation is best effort
            log.warning("could not remove new stateful member %s: %s", name, exc)
            continue
        await _append_release_log(
            store,
            deployment_id,
            f"kubernetes: removed {name}, which this failed release created "
            "(its data volume claim is kept)\n",
        )


def _kubernetes_accounting_anchor(session: Session, settings: Settings) -> Node | None:
    """Return the existing host anchor, or a managed cluster's accounting-only
    projection.

    ``Instance.node_id`` remains required while the Docker runtime is
    supported. A managed cluster (GKE) places Pods itself, so it must not
    depend on a legacy Rudder agent row merely to satisfy that historical
    foreign key.
    """
    hostname = cloud_provider(settings).accounting_node_hostname()
    if hostname is None:
        return session.exec(
            select(Node).where(Node.status == NodeStatus.HEALTHY).order_by(Node.hostname)
        ).first()

    node = session.exec(select(Node).where(Node.hostname == hostname)).first()
    if node is not None:
        return node
    node = Node(
        hostname=hostname,
        ip_address="0.0.0.0",
        status=NodeStatus.HEALTHY,
        reported_state={"runtime": "kubernetes", "accounting_only": True},
    )
    session.add(node)
    session.commit()
    session.refresh(node)
    return node


async def _open_deployment_log(
    store: BuildLogStore, deployment: Deployment, service: Service
) -> None:
    """Every deployment gets a readable lifecycle log, including add-ons."""
    await store.open_log(deployment.id)
    managed_image = service.build_config.get("managed_image")
    if deployment.image_tag:
        await store.append(
            deployment.id,
            f"starting rollback from immutable image {deployment.image_tag}\n",
        )
    elif isinstance(managed_image, str):
        await store.append(
            deployment.id,
            f"using managed image {managed_image}; no source build is required\n"
            f"starting private service {service.name}\n",
        )
    else:
        await store.append(
            deployment.id,
            f"starting source build for {service.source_repo or service.name}\n",
        )


async def _close_deployment_log(store: BuildLogStore, outcome: DeployOutcome) -> None:
    if outcome.status is DeploymentStatus.LIVE:
        await store.append(outcome.deployment_id, "deployment is live\n")
        await store.close_log(outcome.deployment_id, "succeeded")
        return

    reason = outcome.detail or "deployment did not reach live"
    await store.append(outcome.deployment_id, f"DEPLOYMENT FAILED: {reason}\n")
    await store.close_log(outcome.deployment_id, "failed")


async def _append_release_log(store: BuildLogStore, deployment_id: UUID, text: str) -> None:
    """Append Compose output without allowing an I/O stall to freeze deployment."""
    try:
        await asyncio.wait_for(store.append(deployment_id, text), timeout=2)
    except TimeoutError:
        log.warning("timed out appending Compose output for deployment %s", deployment_id)


def _previous_kubernetes_public_routes(
    candidate_routes: tuple[PublicRouteSpec, ...],
    *,
    previous_live: Deployment | None,
    namespace: str,
    members: list[_ReleaseMember],
) -> tuple[PublicRouteSpec, ...]:
    """Rebuild stable route intents for the release that served before this one.

    Immutable deployment URLs are not part of the stable handoff: they retain
    their original release-qualified Ingress.  Only the shared ``route-*``
    resources are restored after a partial promotion failure. The restored
    route carries the previous release's label, so removing the failed
    candidate by its release label cannot delete it.
    """
    if previous_live is None:
        return ()
    by_name = {dns_label(member.name): member for member in members}
    previous_release = KubernetesRelease(
        namespace=namespace,
        release_id=str(previous_live.id),
        services=(),
    )
    restored: list[PublicRouteSpec] = []
    for route in candidate_routes:
        labels = route.labels
        route_kind = labels.get("rudder.route", "")
        if route_kind.endswith("-deployment"):
            continue
        member = by_name.get(labels.get("rudder.service", ""))
        if member is None:
            continue
        backend = (
            dns_label(member.name)
            if member.stateful
            else previous_release.resource_name(member.name)
        )
        restored.append(
            replace(
                route,
                backend_service_name=backend,
                labels=_previous_release_labels(labels, previous_live, backend, member),
            )
        )
    return tuple(restored)


def _previous_kubernetes_stable_services(
    candidate_services: tuple[ServiceSpec, ...],
    *,
    previous_live: Deployment | None,
    namespace: str,
) -> tuple[ServiceSpec, ...]:
    """Point each stable private name back at the release that served before."""
    if previous_live is None:
        return ()
    previous_release = KubernetesRelease(
        namespace=namespace, release_id=str(previous_live.id), services=()
    )
    restored: list[ServiceSpec] = []
    for spec in candidate_services:
        member_label = spec.labels.get("rudder.alias") or spec.name
        workload = previous_release.resource_name(member_label)
        restored.append(
            replace(
                spec,
                workload_name=workload,
                labels={
                    **spec.labels,
                    "rudder.release": dns_label(str(previous_live.id)),
                    "rudder.workload": workload,
                },
            )
        )
    return tuple(restored)


def _previous_release_labels(
    labels: Mapping[str, str],
    previous_live: Deployment,
    backend: str,
    member: _ReleaseMember,
) -> dict[str, str]:
    restored = dict(labels)
    restored["rudder.release"] = (
        "stateful" if member.stateful else dns_label(str(previous_live.id))
    )
    restored["rudder.workload"] = backend
    return restored


def _supersede_older(session: Session, current: Deployment) -> None:
    """Abandon in-flight Deployments that this one has overtaken. D11.

    Strictly OLDER only. Superseding every other non-terminal deployment would
    also kill deployments queued *after* this one, which means the newest push
    gets silently dropped and stale code stays live — the exact opposite of what
    the user asked for. Ordering is (created_at, id): timestamps can tie, ids
    cannot.
    """
    others = session.exec(
        select(Deployment).where(
            Deployment.service_id == current.service_id,
            Deployment.id != current.id,
            Deployment.status.in_(  # type: ignore[attr-defined]
                [
                    DeploymentStatus.QUEUED,
                    DeploymentStatus.BUILDING,
                    DeploymentStatus.DEPLOYING,
                ]
            ),
        )
    ).all()
    for deployment in others:
        if _order(deployment) < _order(current):
            deployment.status = DeploymentStatus.SUPERSEDED
            deployment.error_message = "Superseded by a newer deploy."
            session.add(deployment)


def _supersede_previously_live(session: Session, current: Deployment) -> None:
    """The version this one replaced is no longer live.

    Without this, a service accumulates several Deployments in `live` and
    anything reading "the live deployment" has to guess between them.
    """
    previous = session.exec(
        select(Deployment).where(
            Deployment.service_id == current.service_id,
            Deployment.id != current.id,
            Deployment.status == DeploymentStatus.LIVE,
        )
    ).all()
    for deployment in previous:
        deployment.status = DeploymentStatus.SUPERSEDED
        session.add(deployment)


def _order(deployment: Deployment) -> tuple[datetime, UUID]:
    created = deployment.created_at
    if created.tzinfo is None:
        # SQLite hands back naive datetimes; Postgres does not.
        created = created.replace(tzinfo=UTC)
    return created, deployment.id


async def _drain_previous(
    agent: AgentClient,
    session: Session,
    service_id: UUID,
    *,
    keep_deployment_id: UUID,
    settings: Settings,
) -> None:
    """Stop the containers the new deployment replaced. D10.

    Runs after traffic has already shifted. A failure here is logged and
    swallowed: the new version is live and serving, and turning a leaked
    container into a failed deploy would be a strictly worse outcome.
    """
    previous = session.exec(
        select(Instance)
        .join(Deployment, Deployment.id == Instance.deployment_id)  # type: ignore[arg-type]
        .where(
            Deployment.service_id == service_id,
            Deployment.id != keep_deployment_id,
            Instance.status.in_(  # type: ignore[attr-defined]
                [InstanceStatus.HEALTHY, InstanceStatus.STARTING, InstanceStatus.UNHEALTHY]
            ),
        )
    ).all()
    for instance in previous:
        instance.status = InstanceStatus.DRAINING
        session.add(instance)
    session.commit()

    for instance in previous:
        await _discard(agent, session, instance, drain_seconds=settings.drain_seconds)
        # Exactly one instance per prior deployment belongs to this service.
        # Its reservation was made when that deployment became a candidate, so
        # return it only after the old container has been drained.
        service = session.get(Service, service_id)
        if service is not None:
            _release_node_capacity(session, instance.node_id, service)


async def _discard(
    agent: AgentClient,
    session: Session,
    instance: Instance,
    *,
    drain_seconds: float,
) -> None:
    if instance.container_id:
        try:
            node = session.get(Node, instance.node_id)
            if node is None:
                raise AgentError(f"node {instance.node_id} no longer exists")
            await agent.for_node(node.ip_address).remove(
                instance.container_id, drain_seconds=drain_seconds
            )
        except AgentError as exc:
            log.warning("could not remove container %s: %s", instance.container_id, exc)
    instance.status = InstanceStatus.STOPPED
    instance.stopped_at = datetime.now(UTC)
    session.add(instance)
    session.commit()


async def _compose_runtime_manifest(
    session: Session,
    *,
    imported: GitHubImport,
    app_service: Service,
    image: str,
    app_env: dict[str, str],
    docker_network: str,
) -> str:
    """Inject the immutable image, secret env, and shared Traefik network."""
    document = yaml.safe_load(imported.compose_manifest)
    if not isinstance(document, dict) or not isinstance(document.get("services"), dict):
        raise ValueError("stored manifest has no services mapping")
    services = document["services"]
    compose_name = app_service.build_config.get("compose_service", "app")
    app = services.get(compose_name)
    if not isinstance(compose_name, str) or not isinstance(app, dict):
        raise ValueError("stored manifest does not contain the imported application service")
    app.pop("build", None)
    app["image"] = image
    app["environment"] = _merge_compose_environment(app.get("environment"), app_env)

    # Generated workers/schedulers and repository Compose services that share
    # the app build must use the one immutable image BuildKit produced for this
    # release. Compose has no checkout context at runtime, so leaving `build:`
    # here would make those private processes fail independently of the app.
    for raw_service in services.values():
        if isinstance(raw_service, dict) and "build" in raw_service:
            raw_service.pop("build", None)
            raw_service["image"] = image

    graph = session.exec(
        select(GitHubImportService).where(GitHubImportService.github_import_id == imported.id)
    ).all()
    for mapping in graph:
        if mapping.service_id == app_service.id:
            continue
        sibling = services.get(mapping.compose_service)
        service = session.get(Service, mapping.service_id)
        if isinstance(sibling, dict) and service is not None:
            sibling["environment"] = _merge_compose_environment(
                sibling.get("environment"),
                await variables.resolve_service_env(session, service.id),
            )

    document["networks"] = {
        "rudder": {"external": True, "name": docker_network},
    }
    for raw_service in services.values():
        if not isinstance(raw_service, dict):
            continue
        raw_service["networks"] = ["default", "rudder"]
    return yaml.safe_dump(document, sort_keys=False)


def _compose_command(value: object) -> tuple[str, ...] | None:
    if isinstance(value, str):
        # Kubernetes ``command`` does not run a shell implicitly. Keep the
        # Compose string semantics rather than splitting quoted arguments.
        return ("/bin/sh", "-c", value)
    if isinstance(value, list) and all(isinstance(item, (str, int, float)) for item in value):
        return tuple(str(item) for item in value)
    return None


def _merge_compose_environment(
    raw_environment: object, overrides: dict[str, str]
) -> dict[str, str]:
    """Keep reviewed Compose defaults while Rudder variables take precedence.

    A repository's Compose manifest is part of the approved release contract.
    Replacing its ``environment`` block with an empty Rudder-variable mapping
    silently breaks common images such as Postgres.  Rudder-managed variables
    remain authoritative so secrets and references can still override defaults.
    """
    environment: dict[str, str] = {}
    if isinstance(raw_environment, dict):
        environment = {
            str(key): str(value)
            for key, value in raw_environment.items()
            if isinstance(key, str) and value is not None
        }
    elif isinstance(raw_environment, list):
        for item in raw_environment:
            if not isinstance(item, str) or "=" not in item:
                continue
            key, value = item.split("=", 1)
            if key:
                environment[key] = value
    environment.update(overrides)
    return environment


_KUBERNETES_STATEFUL_ROLES = DATA_ROLES
# Data directories of official images whose Compose service may declare no
# volume at all.  Keyed by image repository without registry, ``library/`` or
# tag, so ``docker.io/library/postgres:16`` and ``postgres:16-alpine`` match
# but a differently laid out image (``bitnami/postgresql``) does not.
_WELL_KNOWN_DATA_DIRECTORIES = {
    "postgres": "/var/lib/postgresql/data",
    "redis": "/data",
    "valkey/valkey": "/data",
    "mysql": "/var/lib/mysql",
    "mariadb": "/var/lib/mysql",
    "mongo": "/data/db",
}


def _kubernetes_data_mount_path(
    compose_service: str,
    raw_service: dict[object, object],
    *,
    image: str,
    recorded_mount_path: str | None,
) -> str:
    """Return where a stateful Compose member's PersistentVolumeClaim mounts.

    Kubernetes renders a stateful member as a StatefulSet with one PVC, so it
    needs a data directory.  In order of authority: the ``Volume`` row Rudder
    recorded (catalog add-ons), the target of the first named volume the
    reviewed Compose service declares, then the documented data directory of a
    recognised official image.  Anything else is refused with an actionable
    message instead of starting a database whose data would not persist.
    """
    if recorded_mount_path:
        return recorded_mount_path
    named = _compose_named_volume_target(raw_service.get("volumes"))
    if named is not None:
        return named
    well_known = _WELL_KNOWN_DATA_DIRECTORIES.get(image_repository(image))
    if well_known is not None:
        return well_known
    raise ValueError(
        f"Stateful service {compose_service} ({image}) has no data directory to keep on a "
        f"persistent volume. Declare a named volume for its data in the Compose file, for "
        f"example `volumes: [{compose_service}-data:/path/to/its/data]`, then deploy again."
    )


def _compose_named_volume_target(volumes: object) -> str | None:
    """Return the container path of the first named volume, if any.

    Compose validation already refuses host bind mounts, so a short entry is
    ``name:/path[:mode]`` and a long entry is ``{type: volume, source, target}``.
    """
    if not isinstance(volumes, list):
        return None
    for entry in volumes:
        source: object = None
        target: object = None
        if isinstance(entry, str):
            parts = entry.split(":")
            if len(parts) >= 2:
                source, target = parts[0], parts[1]
        elif isinstance(entry, dict) and entry.get("type", "volume") == "volume":
            source, target = entry.get("source"), entry.get("target")
        if (
            isinstance(source, str)
            and source
            and not source.startswith(("/", ".", "~"))
            and isinstance(target, str)
            and target.startswith("/")
        ):
            return target
    return None


def _kubernetes_member_port(
    raw_service: dict[object, object],
    *,
    image: str,
    recorded_port: int,
    routed: bool,
) -> int | None:
    """Return the port a Compose member's Kubernetes Service and probe use.

    Import records the Compose-declared port (first ``expose`` entry, which
    includes the container side of published ``ports``) or, failing that, the
    recognised image's port in ``Service.container_port``.  That column is
    non-null, so a child with neither got ``IMPORT_FALLBACK_CONTAINER_PORT``
    (8080), which cannot be told apart from a user who later typed 8080 in the
    service settings.  The precedence is therefore:

    0. ``Service.container_port`` 0 (or less) means the member listens on
       nothing (a worker): the Compose-declared port if there is one, else no
       port at all, so no Kubernetes Service and no readiness probe.  A
       Service on port 0 is invalid and the API server refuses the release.
    1. ``Service.container_port`` when it is anything but 8080: the Compose
       port import recorded, the image's port, or a port the user deliberately
       chose in the service settings.  The route owner keeps its routed port.
    2. 8080 when the Compose service declares any port: import recorded the
       declared port, so 8080 is either that port or the user's choice.
    3. Otherwise 8080 is possibly the import fallback: the documented port of
       a recognised official image (``postgres`` 5432, ``redis`` 6379, ...).
       This repairs imports made before the planner recorded image ports,
       where a bare ``image: postgres:16`` got a Service and a readiness probe
       on 8080 and never became ready.
    4. A routed member (public, or the route owner) keeps 8080 because its
       Ingress needs a backend port.  Any other member has genuinely no
       listening port: no Kubernetes Service and no readiness probe, rather
       than a probe on a port nothing listens on.

    A user who really runs a recognised image on 8080 declares
    ``expose: ["8080"]`` in the Compose file.  The Docker Compose runtime does
    not use this; it runs the reviewed Compose file as written.
    """
    if recorded_port <= 0:
        return _compose_exposed_port(raw_service)
    if recorded_port != IMPORT_FALLBACK_CONTAINER_PORT:
        return recorded_port
    if _compose_exposed_port(raw_service) is not None:
        return recorded_port
    well_known = well_known_image_port(image)
    if well_known is not None:
        return well_known
    return recorded_port if routed else None


def _compose_exposed_port(raw_service: dict[object, object]) -> int | None:
    """Return the first ``expose`` port of a stored, normalised Compose service.

    Import folds the container side of published ``ports`` into ``expose``
    (``parse_repository_compose``), so this covers both declarations.
    """
    expose = raw_service.get("expose")
    values = [expose] if isinstance(expose, (str, int)) else expose
    if not isinstance(values, list) or not values:
        return None
    try:
        port = int(str(values[0]).split("/", 1)[0])
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _compose_release_name(imported: GitHubImport, deployment: Deployment) -> str:
    return f"{imported.compose_project_name}-{str(deployment.id)[:8]}"


async def _compose_down_safely(agent: AgentClient, project_name: str) -> None:
    try:
        await agent.compose_down(project_name=project_name)
    except AgentError as exc:
        log.warning("could not remove Compose project %s: %s", project_name, exc)


async def _down_previous_compose_releases(
    agent: AgentClient,
    session: Session,
    imported: GitHubImport,
    *,
    keep_deployment_id: UUID,
) -> None:
    previous = session.exec(
        select(Deployment).where(
            Deployment.service_id == imported.app_service_id,
            Deployment.id != keep_deployment_id,
            Deployment.status == DeploymentStatus.SUPERSEDED,
        )
    ).all()
    for deployment in previous:
        instance = session.exec(
            select(Instance).where(Instance.deployment_id == deployment.id)
        ).first()
        if instance is None:
            continue
        node = session.get(Node, instance.node_id)
        if node is not None:
            await _compose_down_safely(
                agent.for_node(node.ip_address), _compose_release_name(imported, deployment)
            )


def _fail(session: Session, deployment: Deployment, reason: str) -> DeployOutcome:
    deployment.status = DeploymentStatus.FAILED
    deployment.error_message = reason
    session.add(deployment)
    session.commit()
    return DeployOutcome(deployment.id, DeploymentStatus.FAILED, reason)

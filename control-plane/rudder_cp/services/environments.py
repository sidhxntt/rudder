"""Domain logic for environments.

Kubernetes namespaces and NetworkPolicies are the environment-isolation
boundary.  The previous WireGuard CIDR allocator was removed in Phase 4.

Takes ``Session`` as an argument. Never imports FastAPI.
"""

import asyncio
import copy
import logging
import uuid

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    DomainTargetType,
    Environment,
    GitHubImport,
    GitHubImportService,
    Project,
    Service,
    ServiceManagedCapabilities,
    Variable,
    Volume,
)
from rudder_cp.runtime.targets import backup_identity_broker_from, load_kubernetes_client
from rudder_cp.schemas.common import (
    ConflictError,
    NotFoundError,
    RudderError,
)
from rudder_cp.schemas.environment import (
    EnvironmentClone,
    EnvironmentCreate,
    EnvironmentReplace,
    EnvironmentUpdate,
)
from rudder_cp.services import domains, pr_notifications, services, traefik
from rudder_cp.services.agent_client import AgentClient
from rudder_cp.services.github_app import GitHubAppClient, GitHubAppError
from rudder_cp.services.kubernetes_namespace import environment_namespace

ENVIRONMENT_NAME_TAKEN = "environment_name_taken"
FORK_IGNORED_DETAIL = "ignored: pull request from a fork"
LIMIT_IGNORED_DETAIL = "ignored: PR environment limit reached"
NO_TRACKING_PROJECT_DETAIL = "ignored: no production service tracks the pull request's base branch"
FORK_PR_COMMENT = (
    "Rudder did not create a preview environment for this pull request because "
    "it comes from a fork. A preview environment is a copy of production, "
    "including its variables, so Rudder only builds pull requests opened from a "
    "branch of this repository. To get a preview, push the branch to this "
    "repository and open the pull request from there."
)

log = logging.getLogger(__name__)

# The broker client's own HTTP timeout is 10 s, and the AKS broker retries a
# throttled or conflicting FIC write for up to ~7 s; this caps the whole call.
BACKUP_IDENTITY_UNBIND_TIMEOUT_SECONDS = 15.0


class KubernetesNamespaceTeardownError(RudderError):
    """Kubernetes teardown did not complete, so catalog state is retryable."""

    status_code = 503

    def __init__(self, *, namespace: str, reason: str) -> None:
        super().__init__(
            "Kubernetes namespace teardown did not complete. Retry the delete request.",
            code="kubernetes_namespace_teardown_failed",
            details={"namespace": namespace, "reason": reason, "retryable": True},
        )


async def list_environments(session: Session, project_id: uuid.UUID) -> list[Environment]:
    project = _require_project(session, project_id)
    rows = session.exec(
        select(Environment)
        .where(Environment.project_id == project.id)
        .order_by(Environment.name)
    ).all()
    return list(rows)


async def get_environment(session: Session, environment_id: uuid.UUID) -> Environment:
    return _require_environment(session, environment_id)


async def create_environment(
    session: Session, project_id: uuid.UUID, payload: EnvironmentCreate
) -> Environment:
    project = _require_project(session, project_id)
    environment = await create_environment_row(session, project=project, payload=payload)
    session.commit()
    session.refresh(environment)
    return environment


async def create_environment_row(
    session: Session, *, project: Project, payload: EnvironmentCreate
) -> Environment:
    """Insert an environment. Does not commit.

    Split out so project creation can make a project and its ``production``
    environment in one transaction.
    """
    environment = Environment(
        project_id=project.id,
        name=payload.name,
        is_production=payload.is_production,
    )
    session.add(environment)
    _flush_or_conflict(session, project_id=project.id, name=environment.name)
    return environment


async def clone_environment(
    session: Session, source_environment_id: uuid.UUID, payload: EnvironmentClone
) -> Environment:
    """Copy a service graph into a fresh environment in one database transaction.

    Runtime history and user-owned domains are intentionally absent, and a
    system domain is created only for a service that has one in the source,
    so private databases and Compose children stay unrouted.  Volumes
    retain their declaration but never their node affinity or data; Kubernetes
    therefore provisions new PVCs on the first deploy.
    """
    source = _require_environment(session, source_environment_id)
    project = _require_project(session, source.project_id)
    target = Environment(
        project_id=project.id,
        name=payload.name,
        is_production=False,
        github_pr_number=payload.github_pr_number,
    )
    try:
        session.add(target)
        _flush_or_conflict(session, project_id=project.id, name=target.name)
        copied: dict[uuid.UUID, Service] = {}
        source_services = list(
            session.exec(select(Service).where(Service.environment_id == source.id)).all()
        )
        # Only services that are publicly routed in the source get a system
        # domain in the clone. Private Compose children and managed databases
        # (postgres, redis) never had one, and giving them one in a PR
        # environment would advertise a URL that nothing routes.
        routed_service_ids = set(
            session.exec(
                select(Domain.service_id).where(
                    Domain.environment_id == source.id,
                    Domain.is_system.is_(True),  # type: ignore[attr-defined]
                    Domain.target_type == DomainTargetType.SERVICE,
                    Domain.service_id.is_not(None),  # type: ignore[union-attr]
                )
            ).all()
        )
        for original in source_services:
            data = {
                column.name: getattr(original, column.name)
                for column in Service.__table__.columns
                if column.name not in {"id", "environment_id", "created_at"}
            }
            # JSON columns are mutable Python objects.  A cloned service must
            # never share a build_config dict with the source identity map.
            data["build_config"] = copy.deepcopy(data["build_config"])
            if payload.source_branch is not None and data["source_repo"]:
                data["source_branch"] = payload.source_branch
            copied_service = Service(environment_id=target.id, **data)
            session.add(copied_service)
            session.flush()
            copied[original.id] = copied_service
            if original.id in routed_service_ids:
                await domains.create_system_domain(
                    session, environment=target, service=copied_service
                )

        for original_id, copied_service in copied.items():
            source_variables = session.exec(
                select(Variable).where(Variable.service_id == original_id)
            ).all()
            for variable in source_variables:
                session.add(
                    Variable(
                        service_id=copied_service.id,
                        key=variable.key,
                        value_encrypted=variable.value_encrypted,
                        is_reference=variable.is_reference,
                    )
                )
            for capability in session.exec(
                select(ServiceManagedCapabilities).where(
                    ServiceManagedCapabilities.service_id == original_id
                )
            ).all():
                session.add(
                    ServiceManagedCapabilities(
                        service_id=copied_service.id,
                        database_engine=capability.database_engine,
                        data_role=capability.data_role,
                        allowed_job_commands=copy.deepcopy(capability.allowed_job_commands),
                        source=capability.source,
                    )
                )
            source_volumes = session.exec(
                select(Volume).where(Volume.service_id == original_id)
            ).all()
            for volume in source_volumes:
                session.add(
                    Volume(
                        service_id=copied_service.id,
                        mount_path=volume.mount_path,
                        size_mb=volume.size_mb,
                        node_id=None,
                    )
                )

        # Imported Compose releases need their graph mapping rewired as well.
        # Without this, a clone of an imported project has all the visible
        # services but cannot form a Kubernetes/Compose release at deploy time.
        source_imports = list(
            session.exec(
                select(GitHubImport).where(GitHubImport.app_service_id.in_(list(copied)))  # type: ignore[attr-defined]
            ).all()
        )
        for source_import in source_imports:
            mappings = list(
                session.exec(
                    select(GitHubImportService).where(
                        GitHubImportService.github_import_id == source_import.id
                    )
                ).all()
            )
            if any(mapping.service_id not in copied for mapping in mappings):
                continue
            cloned_import = GitHubImport(
                installation_id=source_import.installation_id,
                repository=source_import.repository,
                branch=payload.source_branch or source_import.branch,
                compose_source=source_import.compose_source,
                compose_manifest=source_import.compose_manifest,
                # The historical project-level name is intentionally not
                # reusable: concurrent production and PR Compose releases
                # must never share a Docker project namespace.
                compose_project_name=f"rudder-{target.id.hex[:16]}",
                project_id=target.project_id,
                app_service_id=copied[source_import.app_service_id].id,
                postgres_service_id=(
                    copied[source_import.postgres_service_id].id
                    if source_import.postgres_service_id else None
                ),
                redis_service_id=(
                    copied[source_import.redis_service_id].id
                    if source_import.redis_service_id else None
                ),
            )
            session.add(cloned_import)
            session.flush()
            for mapping in mappings:
                cloned_service = copied[mapping.service_id]
                managed_by = cloned_service.build_config.get("managed_by_service_id")
                if isinstance(managed_by, str):
                    try:
                        owner = copied[uuid.UUID(managed_by)]
                    except (KeyError, ValueError):
                        owner = None
                    if owner is not None:
                        cloned_service.build_config["managed_by_service_id"] = str(owner.id)
                        session.add(cloned_service)
                session.add(
                    GitHubImportService(
                        github_import_id=cloned_import.id,
                        service_id=cloned_service.id,
                        compose_service=mapping.compose_service,
                        role=mapping.role,
                        is_public=mapping.is_public,
                    )
                )
        session.commit()
        session.refresh(target)
        return target
    except Exception:
        session.rollback()
        raise


async def update_environment(
    session: Session, environment_id: uuid.UUID, payload: EnvironmentUpdate
) -> Environment:
    environment = _require_environment(session, environment_id)
    data = payload.model_dump(exclude_unset=True)
    return await _apply_environment_write(session, environment=environment, data=data)


async def replace_environment(
    session: Session, environment_id: uuid.UUID, payload: EnvironmentReplace
) -> Environment:
    """PUT. All writable environment fields are replaced."""
    environment = _require_environment(session, environment_id)
    return await _apply_environment_write(
        session, environment=environment, data=payload.model_dump()
    )


async def delete_environment(
    session: Session, environment_id: uuid.UUID, *, agent: AgentClient, settings: Settings
) -> None:
    """Delete an environment and everything inside it. See ``purge_environment``."""
    environment = _require_environment(session, environment_id)
    service_ids = list(
        session.exec(select(Service.id).where(Service.environment_id == environment.id)).all()
    )
    if settings.runtime != "kubernetes":
        await services.remove_runtime_containers(
            session, service_ids=service_ids, agent=agent, settings=settings
        )
    await remove_environment_namespace(environment, settings)
    await purge_environment(session, environment)
    session.commit()
    await traefik.render_all(session, settings)


async def remove_environment_namespace(environment: Environment, settings: Settings) -> None:
    """Delete the Kubernetes isolation boundary before forgetting its DB row."""
    if settings.runtime != "kubernetes":
        return
    namespace = environment_namespace(settings, environment.id)
    api = None
    failure: Exception | None = None
    try:
        # One monotonic deadline bounds client setup, delete, every poll, and
        # client close. A stuck API call cannot delay DB cleanup indefinitely.
        async with asyncio.timeout(settings.kubernetes_namespace_deletion_timeout_seconds):
            try:
                api = await load_kubernetes_client(settings)
                await api.delete_namespace(namespace)
                while await api.namespace_exists(namespace):  # noqa: ASYNC110 - intentional polling.
                    await asyncio.sleep(settings.kubernetes_namespace_deletion_poll_seconds)
            finally:
                if api is not None:
                    await api.close()
    except Exception as exc:
        failure = exc
    if failure is not None:
        raise KubernetesNamespaceTeardownError(
            namespace=namespace, reason=str(failure)
        ) from failure
    await unbind_backup_identity(namespace, settings)


async def unbind_backup_identity(namespace: str, settings: Settings) -> None:
    """Ask the backup identity broker to forget a deleted namespace.

    Runs only after the namespace is confirmed gone. A teardown that fails or
    times out leaves the environment in place for a retry, and its database
    must keep archiving WAL meanwhile, so its binding has to survive; that
    is also the moment the AKS broker's reclaim considers a FIC stale.

    Best effort, and never blocks deletion: a failure is logged and the
    caller goes on to purge the catalog rows. The backstops are the AKS
    broker's reclaim of stale FICs at the 20-per-identity cap and the EKS
    broker's duplicate checks. GKE has no reclaim: a leftover member grants
    nothing to a live workload, because the namespace name embeds the
    environment ID and is never reused, but it stays in the backup service
    account's IAM policy until removed by hand. Kind, and any target whose
    backups are not identity-ready, has no broker: nothing is called.
    """

    try:
        binder = backup_identity_broker_from(settings)
        if binder is None:
            return
        async with asyncio.timeout(BACKUP_IDENTITY_UNBIND_TIMEOUT_SECONDS):
            removed = await binder.remove_cnpg_bindings(namespace=namespace)
    except Exception:
        log.warning(
            "could not unbind the backup identity of deleted namespace %s; "
            "continuing environment deletion",
            namespace,
            exc_info=True,
        )
        return
    log.info("unbound %d backup identity binding(s) of namespace %s", removed, namespace)


async def purge_environment(session: Session, environment: Environment) -> None:
    """Delete one environment's rows. Does not commit — the caller owns the txn."""
    service_ids = list(
        session.exec(select(Service.id).where(Service.environment_id == environment.id)).all()
    )
    # Compose-import rows point at the app/database/redis services.  Remove
    # them first so FK constraints cannot leave a PR environment half-deleted.
    imports = list(session.exec(
        select(GitHubImport).where(
            (GitHubImport.app_service_id.in_(service_ids))  # type: ignore[attr-defined]
            | (GitHubImport.postgres_service_id.in_(service_ids))  # type: ignore[attr-defined]
            | (GitHubImport.redis_service_id.in_(service_ids))  # type: ignore[attr-defined]
        )
    ).all())
    for mapping in session.exec(
        select(GitHubImportService).where(
            GitHubImportService.github_import_id.in_([item.id for item in imports])
        )
    ).all() if imports else []:
        session.delete(mapping)
    # These FKs are database-enforced without an ORM relationship, so flush
    # mapping deletes before deleting their parent imports.
    session.flush()
    for imported in imports:
        session.delete(imported)
    session.flush()
    await services.purge_services_in_environment(session, environment)
    # Sweep any domain that outlived its target — user domains attached to the
    # environment rather than to a service that was in it.
    await domains.delete_domains_for_environment(session, environment_id=environment.id)
    session.delete(environment)
    session.flush()


async def handle_pull_request(
    session: Session,
    *,
    payload: dict[str, object],
    agent: AgentClient,
    settings: Settings,
    github: GitHubAppClient,
) -> dict[str, object]:
    """Reconcile an at-least-once GitHub pull_request delivery.

    The PR number is the durable idempotency key.  Open/reopen/synchronize
    creates (or updates) the one matching environment; close/merge removes it.

    Only pull requests whose head branch lives in the base repository get an
    environment.  A fork's head commit is code from outside the project, and a
    PR environment is a clone of production *including its variables*, so a
    fork PR is acknowledged and ignored rather than built.

    A new environment is created only in projects whose production service
    tracks the PR's base branch (``pull_request.base.ref``); see
    :func:`_pull_request_source_services`.
    """
    action = str(payload.get("action", ""))
    pull_request = payload.get("pull_request")
    repository = payload.get("repository")
    if not isinstance(pull_request, dict) or not isinstance(repository, dict):
        return {"environments": [], "detail": "ignored malformed pull_request event"}
    number = payload.get("number")
    repo = repository.get("full_name")
    if not isinstance(number, int) or not isinstance(repo, str):
        return {"environments": [], "detail": "ignored pull_request without repository or number"}

    from_fork = not _is_same_repository_pull_request(pull_request, repository)

    if action in {"closed"}:
        # Teardown runs for forks too: an environment created for a fork PR
        # before fork PRs were refused must still be removed on close.  When
        # none exists, closing a fork PR is a no-op reported as ignored.
        removed: list[str] = []
        candidates = list(
            session.exec(select(Environment).where(Environment.github_pr_number == number)).all()
        )
        for environment in candidates:
            services_in_environment = session.exec(
                select(Service).where(
                    Service.environment_id == environment.id, Service.source_repo == repo
                )
            ).first()
            if services_in_environment is None:
                continue
            await delete_environment(session, environment.id, agent=agent, settings=settings)
            removed.append(str(environment.id))
        if removed:
            return {"environments": removed, "detail": "destroyed"}
        return {
            "environments": [],
            "detail": FORK_IGNORED_DETAIL if from_fork else "already absent",
        }

    if action not in {"opened", "reopened", "synchronize"}:
        return {"environments": [], "detail": f"ignored action: {action}"}
    if from_fork:
        # Checked before any row is read or written: nothing is cloned, no
        # production variable is copied, and no deployment is queued.
        if action in {"opened", "reopened"}:
            await _comment_fork_pull_request_ignored(
                session, repo=repo, number=number, github=github
            )
        log.info("pull_request %s#%s is from a fork; no PR environment", repo, number)
        return {"environments": [], "detail": FORK_IGNORED_DETAIL}
    head = pull_request.get("head")
    if not isinstance(head, dict) or not isinstance(head.get("ref"), str):
        return {"environments": [], "detail": "ignored pull_request without a head branch"}
    branch = str(head["ref"])
    sha = str(head.get("sha") or "") or None
    base = pull_request.get("base")
    base_ref = base.get("ref") if isinstance(base, dict) else None

    source_services = _pull_request_source_services(
        session,
        repo=repo,
        base_ref=base_ref if isinstance(base_ref, str) and base_ref else None,
        number=number,
    )
    if not source_services:
        # Acknowledged, not an error: GitHub must not retry it.
        log.info(
            "pull_request %s#%s into %s: no project's production tracks that branch",
            repo,
            number,
            base_ref,
        )
        return {"environments": [], "detail": NO_TRACKING_PROJECT_DETAIL}
    created: list[str] = []
    updated: list[str] = []
    limited: set[uuid.UUID] = set()
    for source_service in source_services:
        source = _require_environment(session, source_service.environment_id)
        if source.project_id in limited:
            # Another production service of the same project and repository
            # already hit the cap in this delivery; comment once, not per service.
            continue
        existing = session.exec(
            select(Environment).where(
                Environment.project_id == source.project_id,
                Environment.github_pr_number == number,
            )
        ).first()
        if existing is None:
            active = session.exec(
                select(Environment).where(
                    Environment.project_id == source.project_id,
                    Environment.github_pr_number.is_not(None),
                )
            ).all()
            if len(active) >= settings.github_pr_environment_limit:
                # Still enforced: nothing is cloned.  But this is a state of
                # the project, not a bad request, so the delivery succeeds
                # (GitHub would otherwise retry it) and the PR author is told
                # why there is no preview.
                limited.add(source.project_id)
                log.warning(
                    "pull_request %s#%s: project %s is at its PR environment limit (%s)",
                    repo,
                    number,
                    source.project_id,
                    settings.github_pr_environment_limit,
                )
                if action in {"opened", "reopened"}:
                    await _comment_pr_environment_limit_reached(
                        session,
                        project_id=source.project_id,
                        repo=repo,
                        number=number,
                        limit=settings.github_pr_environment_limit,
                        github=github,
                    )
                continue
            existing = await clone_environment(
                session,
                source.id,
                EnvironmentClone(
                    name=_pr_environment_name(source.project_id, number),
                    source_branch=branch,
                    github_pr_number=number,
                ),
            )
            created.append(str(existing.id))
        else:
            updated.append(str(existing.id))

        # Queue only release owners. Compose children deploy as part of their
        # imported app's single release, not as independent containers.
        targets = list(
            session.exec(
                select(Service).where(
                    Service.environment_id == existing.id,
                    Service.source_repo == repo,
                )
            ).all()
        )
        queued_any = False
        for target in targets:
            if isinstance(target.build_config.get("managed_by_service_id"), str):
                continue
            duplicate = (
                sha
                and session.exec(
                    select(Deployment.id).where(
                        Deployment.service_id == target.id, Deployment.commit_sha == sha
                    )
                ).first()
            )
            if duplicate is None:
                session.add(
                    Deployment(service_id=target.id, commit_sha=sha, status=DeploymentStatus.QUEUED)
                )
                queued_any = True
        session.commit()
        if not queued_any:
            # A redelivery of a commit that is already queued or live: the PR
            # comment already says so, and rewriting it to "queued" could hide
            # a "ready" status that is still true.
            continue

        # A Compose import can carry databases alongside its public app.  The
        # PR comment must point to the imported app, never whichever system
        # hostname happens to sort first (for example, postgres).
        hostname: str | None = None
        for target in targets:
            target_domains = await domains.list_domains_for_service(session, target.id)
            hostname = next(
                (domain.hostname for domain in target_domains if domain.is_system), None
            )
            if hostname is not None:
                break
        imported = session.exec(
            select(GitHubImport).where(
                GitHubImport.project_id == existing.project_id,
                GitHubImport.repository == repo,
            )
        ).first()
        if hostname and imported is not None:
            # Deployment runs asynchronously.  Do not present the URL as
            # ready before its health-gated release has actually gone live.
            # The rows above are already committed, so a GitHub failure is
            # logged, never turned into a failed (and retried) delivery.  The
            # one Rudder comment per project and PR is edited in place, so
            # each push updates it rather than adding another comment.
            await _try_comment(
                github,
                imported.installation_id,
                repo,
                number,
                pr_notifications.pr_environment_comment(
                    existing.project_id,
                    f"Rudder PR environment deployment queued{pr_notifications.for_commit(sha)}: "
                    f"{domains.public_url(hostname, settings)}",
                ),
                upsert=True,
            )
    if created:
        return {"environments": created, "detail": "created"}
    if limited and not updated:
        return {
            "environments": [],
            "detail": LIMIT_IGNORED_DETAIL,
            "limit": settings.github_pr_environment_limit,
        }
    return {"environments": created, "detail": "updated"}


def _pull_request_source_services(
    session: Session, *, repo: str, base_ref: str | None, number: int
) -> list[Service]:
    """Production services a pull request into ``base_ref`` previews.

    A project previews a PR only when its production service is built from the
    branch the PR merges into: a project that imported ``develop`` of the same
    repository is not asked to preview a PR into ``main``. A project that
    already has an environment for this PR number keeps it updated (redelivery,
    a push, or a PR whose base branch was changed), whatever its branch.
    """
    production = list(
        session.exec(
            select(Service)
            .join(Environment, Environment.id == Service.environment_id)  # type: ignore[arg-type]
            .where(Service.source_repo == repo, Environment.is_production.is_(True))
        ).all()
    )
    if not production:
        return []
    projects_with_environment = set(
        session.exec(
            select(Environment.project_id)
            .join(Service, Service.environment_id == Environment.id)  # type: ignore[arg-type]
            .where(Environment.github_pr_number == number, Service.source_repo == repo)
        ).all()
    )
    selected: list[Service] = []
    for service in production:
        source = session.get(Environment, service.environment_id)
        if source is None:
            continue
        if source.project_id in projects_with_environment or (
            base_ref is not None and service.source_branch == base_ref
        ):
            selected.append(service)
    return selected


def _is_same_repository_pull_request(
    pull_request: dict[object, object], repository: dict[object, object]
) -> bool:
    """True only when the PR head branch lives in the connected base repository.

    ``repository`` is the delivery's top-level repository: the base repository
    that services are matched against.  Anything that cannot be proven to be
    that same repository is treated as a fork, including a deleted fork, whose
    ``head.repo`` GitHub reports as ``null``.
    """
    head = pull_request.get("head")
    head_repo = head.get("repo") if isinstance(head, dict) else None
    if not isinstance(head_repo, dict) or not _same_repository(head_repo, repository):
        return False
    base = pull_request.get("base")
    base_repo = base.get("repo") if isinstance(base, dict) else None
    # The base is normally the delivery repository.  If GitHub ever reports a
    # different one, refuse rather than guess which repository is trusted.
    return base_repo is None or (
        isinstance(base_repo, dict) and _same_repository(base_repo, repository)
    )


def _same_repository(candidate: dict[object, object], expected: dict[object, object]) -> bool:
    name = candidate.get("full_name")
    expected_name = expected.get("full_name")
    if not isinstance(name, str) or not isinstance(expected_name, str):
        return False
    if name.casefold() != expected_name.casefold():
        return False
    # A repository id survives renames and cannot be reused, so when both
    # sides carry one it must match too.
    candidate_id = candidate.get("id")
    expected_id = expected.get("id")
    if isinstance(candidate_id, int) and isinstance(expected_id, int):
        return candidate_id == expected_id
    return True


async def _comment_fork_pull_request_ignored(
    session: Session, *, repo: str, number: int, github: GitHubAppClient
) -> None:
    """Best-effort notice on a fork PR; the webhook still succeeds without it.

    Uses the same App installation as the queued comment.  A repository with
    no import record has no installation to comment through and is skipped.
    """
    imported = session.exec(select(GitHubImport).where(GitHubImport.repository == repo)).first()
    if imported is None:
        return
    await _try_comment(github, imported.installation_id, repo, number, FORK_PR_COMMENT)


async def _comment_pr_environment_limit_reached(
    session: Session,
    *,
    project_id: uuid.UUID,
    repo: str,
    number: int,
    limit: int,
    github: GitHubAppClient,
) -> None:
    """Best-effort notice that the project's PR environment cap was hit."""
    imported = session.exec(
        select(GitHubImport).where(
            GitHubImport.project_id == project_id, GitHubImport.repository == repo
        )
    ).first()
    if imported is None:
        return
    body = (
        "Rudder did not create a preview environment for this pull request: the "
        f"project already has {limit} PR environments, the limit set by "
        "`RUDDER_GITHUB_PR_ENVIRONMENT_LIMIT`. Close or merge another pull request "
        "(or raise the limit), then push a commit or reopen this pull request."
    )
    await _try_comment(github, imported.installation_id, repo, number, body)


async def _try_comment(
    github: GitHubAppClient,
    installation_id: int,
    repo: str,
    number: int,
    body: str,
    *,
    upsert: bool = False,
) -> None:
    """Post (or, with ``upsert``, update) a PR comment, logging rather than
    failing the webhook on error."""
    try:
        if upsert:
            await github.upsert_pull_request_comment(installation_id, repo, number, body)
        else:
            await github.comment_on_pull_request(installation_id, repo, number, body)
    except GitHubAppError as exc:
        log.warning("could not comment on pull request %s#%s: %s", repo, number, exc)


def _pr_environment_name(project_id: uuid.UUID, number: int) -> str:
    """Globally hostname-safe PR environment name, stable per project/PR."""
    return f"pr-{number}-{project_id.hex[:8]}"


async def _apply_environment_write(
    session: Session, *, environment: Environment, data: dict[str, object]
) -> Environment:
    renamed = "name" in data and data["name"] != environment.name

    for field, value in data.items():
        setattr(environment, field, value)

    session.add(environment)
    _flush_or_conflict(session, project_id=environment.project_id, name=environment.name)

    if renamed:
        # Every system hostname in this environment embeds the env name.
        try:
            await services.sync_system_domains_for_environment(session, environment)
        except RudderError:
            session.rollback()
            raise

    session.commit()
    session.refresh(environment)
    return environment


def _flush_or_conflict(session: Session, *, project_id: uuid.UUID, name: str) -> None:
    """uq_environment_project_name must surface as a 409, never a 500."""
    try:
        session.flush()
    except IntegrityError as err:
        session.rollback()
        raise ConflictError(
            f"an environment named '{name}' already exists in this project",
            code=ENVIRONMENT_NAME_TAKEN,
            details={"project_id": str(project_id), "name": name},
        ) from err


def _require_project(session: Session, project_id: uuid.UUID) -> Project:
    project = session.get(Project, project_id)
    if project is None:
        raise NotFoundError(
            f"project {project_id} does not exist",
            details={"project_id": str(project_id)},
        )
    return project


def _require_environment(session: Session, environment_id: uuid.UUID) -> Environment:
    environment = session.get(Environment, environment_id)
    if environment is None:
        raise NotFoundError(
            f"environment {environment_id} does not exist",
            details={"environment_id": str(environment_id)},
        )
    return environment

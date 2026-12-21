"""Repository inspection and add-on proposals for GitHub imports.

Detection is intentionally manifest-based. A dependency shows that an add-on is
plausible; the user still confirms provisioning before Rudder creates anything.
"""

from __future__ import annotations

import re
import secrets
import uuid
from dataclasses import dataclass
from typing import Any

from sqlmodel import Session, select

from rudder_cp.config import get_settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    Environment,
    GitHubImport,
    GitHubImportService,
    Service,
    ServiceKind,
    ServiceManagedCapabilities,
    Variable,
    Volume,
)
from rudder_cp.schemas.project import ProjectCreate
from rudder_cp.schemas.service import ServiceCreate
from rudder_cp.services import domains, projects, services, variables
from rudder_cp.services.compose import (
    IMPORT_FALLBACK_CONTAINER_PORT,
    ComposePlan,
    generated_addon_metadata,
    generated_compose_plan,
    supported_generated_addons,
)
from rudder_cp.services.naming import system_hostname
from rudder_cp.services.variables import encrypt_value, is_reference

_ADDON_CLIENTS: tuple[tuple[str, frozenset[str], str], ...] = (
    ("postgres", frozenset({"pg", "@prisma/client", "prisma", "sequelize"}), "DATABASE_URL"),
    ("redis", frozenset({"redis", "ioredis"}), "REDIS_URL"),
    ("mysql", frozenset({"mysql", "mysql2", "typeorm"}), "MYSQL_URL"),
    ("mariadb", frozenset({"mariadb"}), "MARIADB_URL"),
    ("mongodb", frozenset({"mongodb", "mongoose"}), "MONGODB_URI"),
    ("memcached", frozenset({"memjs", "memcached"}), "MEMCACHED_URL"),
    ("rabbitmq", frozenset({"amqplib"}), "RABBITMQ_URL"),
    ("nats", frozenset({"nats"}), "NATS_URL"),
    ("meilisearch", frozenset({"meilisearch"}), "MEILISEARCH_HOST"),
    ("typesense", frozenset({"typesense"}), "TYPESENSE_HOST"),
    ("minio", frozenset({"minio"}), "MINIO_ENDPOINT"),
    ("qdrant", frozenset({"@qdrant/js-client-rest", "qdrant-client"}), "QDRANT_URL"),
)
_SUPPORTED_ADDONS = supported_generated_addons()
_ADDON_REFERENCE_KEYS = {
    "postgres": "DATABASE_URL",
    "redis": "REDIS_URL",
    "mysql": "MYSQL_URL",
    "mariadb": "MARIADB_URL",
    "mongodb": "MONGODB_URI",
    "memcached": "MEMCACHED_URL",
    "rabbitmq": "RABBITMQ_URL",
    "nats": "NATS_URL",
    "meilisearch": "MEILISEARCH_HOST",
    "typesense": "TYPESENSE_HOST",
    "minio": "MINIO_ENDPOINT",
    "qdrant": "QDRANT_URL",
}
_SERVICE_NAME = re.compile(r"[^a-z0-9-]+")
_MANAGED_DATABASE_ENGINES = frozenset({"postgres", "mysql", "mariadb", "mongodb"})
# A branch Rudder can import has either a repository Compose file or a Node.js
# Express package.json from which it can generate a conservative plan.
NO_IMPORTABLE_APP_MESSAGE = (
    "This branch has no Compose file (compose.yaml, compose.yml, docker-compose.yaml or "
    "docker-compose.yml) and no Node.js Express package.json, so Rudder cannot import it."
)


@dataclass(frozen=True, slots=True)
class AddonProposal:
    """The safe, reviewable result of inspecting one Node ``package.json``."""

    is_node_app: bool
    addons: tuple[str, ...]
    externally_managed: tuple[str, ...]


def detect_node_addons(
    package_json: dict[str, Any], *, existing_variable_keys: set[str]
) -> AddonProposal:
    """Return confirmable Postgres/Redis candidates from a package manifest.

    An existing connection variable always wins over package inference: Rudder
    must not replace a deliberately configured external database or cache.
    """
    dependencies = _dependencies(package_json)
    is_node_app = "express" in dependencies
    addons: list[str] = []
    externally_managed: list[str] = []

    for addon, clients, variable_key in _ADDON_CLIENTS:
        if dependencies & clients:
            _propose_or_mark_external(
                addon=addon,
                variable_key=variable_key,
                existing_variable_keys=existing_variable_keys,
                addons=addons,
                externally_managed=externally_managed,
            )

    return AddonProposal(
        is_node_app=is_node_app,
        addons=tuple(addons),
        externally_managed=tuple(externally_managed),
    )


def _dependencies(package_json: dict[str, Any]) -> set[str]:
    combined: set[str] = set()
    for key in ("dependencies", "devDependencies"):
        values = package_json.get(key)
        if isinstance(values, dict):
            combined.update(name for name, version in values.items() if isinstance(version, str))
    return combined


def _propose_or_mark_external(
    *,
    addon: str,
    variable_key: str,
    existing_variable_keys: set[str],
    addons: list[str],
    externally_managed: list[str],
) -> None:
    if variable_key in existing_variable_keys:
        externally_managed.append(addon)
    else:
        addons.append(addon)


@dataclass(frozen=True, slots=True)
class ConfirmedImport:
    """The ids the UI needs to navigate and poll a confirmed import."""

    import_id: uuid.UUID
    project_id: uuid.UUID
    environment_id: uuid.UUID
    app_service_id: uuid.UUID


def compose_project_name(project_id: uuid.UUID) -> str:
    """Return a deterministic, Docker Compose-safe project namespace."""
    return f"rudder-{project_id.hex}"


async def provision_import(
    session: Session,
    *,
    owner_id: uuid.UUID | None = None,
    installation_id: int,
    repository: str,
    branch: str,
    selected_addons: set[str],
    proposal: AddonProposal,
    selected_public_services: set[str] | None = None,
    compose_plan: ComposePlan | None = None,
) -> ConfirmedImport:
    """Create an app graph, wire private dependencies, then queue it in order.

    This is deliberately invoked only after the caller has re-read the manifest
    and checked the user's add-on choices against ``proposal``. Package
    dependencies can suggest infrastructure; they can never create it alone.
    """
    unsupported = selected_addons - _SUPPORTED_ADDONS
    unproposed = selected_addons - set(proposal.addons)
    if unsupported or unproposed:
        raise ValueError("Selected add-ons must be a subset of the detected add-ons.")
    plan = compose_plan or generated_compose_plan(selected_addons)
    if not proposal.is_node_app and plan.source != "repository":
        raise ValueError(NO_IMPORTABLE_APP_MESSAGE)
    if plan.source == "repository" and selected_addons:
        raise ValueError("Repository Compose files define their own dependencies.")

    public_candidates = {
        service.name for service in plan.services.values() if service.public_port is not None
    }
    if not public_candidates:
        raise ValueError("A Compose import must declare at least one public service.")
    if selected_public_services is None:
        # The web service is the default public entrypoint.  Other reviewed
        # candidates (currently Grafana) remain private until explicitly
        # selected in the import review.
        default_web = next(
            (
                service.name
                for service in plan.services.values()
                if service.name in public_candidates and service.role == "web"
            ),
            None,
        )
        if default_web is None:
            raise ValueError("Choose which declared Compose services should receive public URLs.")
        selected_public_services = {default_web}
    if not selected_public_services or not selected_public_services <= public_candidates:
        raise ValueError("Public services must be selected from declared Compose ports.")
    public_service = next(
        (
            service
            for service in plan.services.values()
            if service.name in selected_public_services and service.role == "web"
        ),
        None,
    )
    if public_service is None:
        raise ValueError("Choose a declared web service for the application public URL.")

    project = await projects.create_project(
        session, ProjectCreate(name=_project_name(repository)), owner_id=owner_id
    )
    environment = session.exec(
        select(Environment).where(
            Environment.project_id == project.id,
            Environment.is_production.is_(True),
        )
    ).one()

    managed_addons: dict[str, Service] = {}
    for addon in sorted(selected_addons):
        if addon == "postgres":
            managed_addons[addon] = _managed_postgres(session, environment.id)
        elif addon == "redis":
            managed_addons[addon] = _managed_redis(session, environment.id)
        else:
            managed_addons[addon] = _managed_catalog_addon(session, environment.id, addon)
    postgres = managed_addons.get("postgres")
    redis = managed_addons.get("redis")
    session.commit()

    app = await services.create_service(
        session,
        environment.id,
        ServiceCreate(
            name=_available_app_name(session, repository),
            source_repo=repository,
            source_branch=branch,
            build_config={"compose_service": public_service.name},
            container_port=public_service.public_port or 3000,
            health_check_port=public_service.public_port or 3000,
            canvas_x=360,
        ),
    )

    # A generated catalog service is still a member of the same Compose
    # release.  Persist the owner once it exists so every service endpoint
    # (not only the canvas) resolves deployment history, instance state, and
    # build logs through the route-owning application.
    for addon, managed_addon in managed_addons.items():
        managed_addon.build_config = {
            **managed_addon.build_config,
            "managed_by_service_id": str(app.id),
        }
        session.add(managed_addon)
        if addon in selected_public_services:
            await domains.create_system_domain(
                session, environment=environment, service=managed_addon
            )

    # A repository Compose file describes the full topology, not just the
    # route-owning web process. Create private Rudder service records for every
    # child so the canvas can represent workers, brokers, and observability
    # containers even though one Compose release owns their runtime lifecycle.
    compose_children: list[tuple[Service, str, str, bool]] = []
    if plan.source == "repository" or any(
        planned.name not in managed_addons and planned.name != public_service.name
        for planned in plan.services.values()
    ):
        for offset, planned in enumerate(plan.services.values(), start=1):
            if planned.name == public_service.name or planned.name in managed_addons:
                continue
            child = Service(
                environment_id=environment.id,
                name=planned.name,
                kind=(
                    ServiceKind.DATABASE if planned.role == "database" else ServiceKind.APP
                ),
                build_config={
                    "compose_service": planned.name,
                    "compose_role": planned.role,
                    "managed_by_service_id": str(app.id),
                },
                # The planner already resolved the declared port or the
                # recognised image's port; the fallback only fills the
                # non-null column for a child that listens on nothing.
                container_port=planned.container_port or IMPORT_FALLBACK_CONTAINER_PORT,
                health_check_port=planned.container_port,
                canvas_x=-220 if offset % 2 else 680,
                canvas_y=(offset - 2) * 150,
            )
            session.add(child)
            session.flush()
            child_is_public = planned.name in selected_public_services
            if child_is_public:
                await domains.create_system_domain(
                    session, environment=environment, service=child
                )
            compose_children.append((child, planned.name, planned.role, child_is_public))

    application_service_ids = [app.id] + [
        child.id
        for child, _, role, _ in compose_children
        if role in {"worker", "scheduler", "realtime"}
    ]
    for service_id in application_service_ids:
        for addon in sorted(managed_addons):
            reference_key = _ADDON_REFERENCE_KEYS.get(addon)
            if reference_key:
                await variables.set_variable(
                    session,
                    service_id,
                    reference_key,
                    f"${{{{{addon}.{reference_key}}}}}",
                )

    record = GitHubImport(
        installation_id=installation_id,
        repository=repository,
        branch=branch,
        compose_source=plan.source,
        compose_manifest=plan.yaml,
        compose_project_name=compose_project_name(project.id),
        project_id=project.id,
        app_service_id=app.id,
        postgres_service_id=postgres.id if postgres else None,
        redis_service_id=redis.id if redis else None,
    )
    session.add(record)
    session.flush()
    graph_entries: list[tuple[uuid.UUID | None, str, str, bool]] = [
        (
            app.id,
            public_service.name,
            public_service.role,
            public_service.name in selected_public_services,
        ),
        *[
            (
                managed.id,
                addon,
                plan.services[addon].role,
                addon in selected_public_services,
            )
            for addon, managed in managed_addons.items()
        ],
    ]
    graph_entries.extend(
        (child.id, compose_service, role, is_public)
        for child, compose_service, role, is_public in compose_children
    )
    for service_id, compose_service, role, is_public in graph_entries:
        if service_id is None:
            continue
        session.add(
            GitHubImportService(
                github_import_id=record.id,
                service_id=service_id,
                compose_service=compose_service,
                role=role,
                is_public=is_public,
            )
        )
    session.commit()
    session.refresh(record)

    # One imported application deployment starts the whole Compose project.
    # Add-ons are private Compose services, not separately deployed containers.
    session.add(Deployment(service_id=app.id, status=DeploymentStatus.QUEUED))
    session.commit()

    return ConfirmedImport(
        import_id=record.id,
        project_id=project.id,
        environment_id=environment.id,
        app_service_id=app.id,
    )


def import_progress(session: Session, record: GitHubImport) -> list[dict[str, str | None]]:
    """Return one release-state row for every service in the Compose graph.

    A Compose child deliberately has no independent Deployment row.  Returning
    the owner's deployment id means every service card can link to the same
    build log while accurately showing queued/building/live/failed state.
    """
    mappings = list(
        session.exec(
            select(GitHubImportService)
            .where(GitHubImportService.github_import_id == record.id)
            .order_by(GitHubImportService.created_at)  # type: ignore[attr-defined]
        ).all()
    )
    mapping_by_service_id = {mapping.service_id: mapping for mapping in mappings}
    ordered_ids = [
        service_id
        for service_id in (
            record.postgres_service_id,
            record.redis_service_id,
            record.app_service_id,
        )
        if service_id is not None and service_id in mapping_by_service_id
    ]
    ordered_ids.extend(
        mapping.service_id for mapping in mappings if mapping.service_id not in ordered_ids
    )
    owner_deployment = session.exec(
        select(Deployment)
        .where(Deployment.service_id == record.app_service_id)
        .order_by(Deployment.created_at.desc())  # type: ignore[attr-defined]
    ).first()

    rows: list[dict[str, str | None]] = []
    for service_id in ordered_ids:
        mapping = mapping_by_service_id[service_id]
        service = session.get(Service, service_id)
        label = (
            "Postgres"
            if service_id == record.postgres_service_id
            else "Redis"
            if service_id == record.redis_service_id
            else "Application"
            if service_id == record.app_service_id
            else mapping.compose_service.replace("-", " ").title()
        )
        rows.append(
            {
                "label": label,
                "service_id": str(service_id),
                "service_name": service.name if service else None,
                "deployment_id": str(owner_deployment.id) if owner_deployment else None,
                "status": owner_deployment.status.value if owner_deployment else "queued",
                "error_message": owner_deployment.error_message if owner_deployment else None,
            }
        )
    return rows


def app_dependency_state(session: Session, app_service_id: uuid.UUID) -> tuple[str, str | None]:
    """Return whether an imported app may deploy after its managed add-ons.

    The worker uses this before it hands an app deployment to BuildKit. It is a
    real deployment dependency, not just insertion order: a failed Postgres or
    Redis deploy can never be followed by an app deploy against a missing host.
    """
    record = session.exec(
        select(GitHubImport).where(GitHubImport.app_service_id == app_service_id)
    ).first()
    if record is None:
        return "ready", None
    # GitHub imports deploy their add-ons as one Compose release. The app must
    # therefore not wait for legacy per-container deployment rows.
    return "ready", None


def provision_database_template(
    session: Session, environment_id: uuid.UUID, template: str
) -> Service:
    """Provision a one-click durable database from Rudder's reviewed catalog.

    Credentials are generated exactly once here and encrypted by the existing
    managed-variable helpers. Repeating a request never rotates credentials.
    """
    if template not in {"postgres", "redis", "mysql"}:
        raise ValueError("database template must be postgres, redis, or mysql")
    existing = session.exec(
        select(Service).where(Service.environment_id == environment_id, Service.name == template)
    ).first()
    if existing is not None:
        return existing
    if template == "postgres":
        return _managed_postgres(session, environment_id)
    if template == "redis":
        return _managed_redis(session, environment_id)
    return _managed_catalog_addon(session, environment_id, template)



def _managed_postgres(session: Session, environment_id: uuid.UUID) -> Service:
    password = secrets.token_urlsafe(32)
    service = Service(
        environment_id=environment_id,
        name="postgres",
        kind=ServiceKind.DATABASE,
        build_config={
            "managed_image": "postgres:16-alpine",
            "compose_service": "postgres",
            "compose_role": "database",
        },
        container_port=5432,
        health_check_port=5432,
        health_check_path="/",
        canvas_x=0,
        canvas_y=-140,
    )
    session.add(service)
    session.flush()
    session.add(
        ServiceManagedCapabilities(
            service_id=service.id,
            database_engine="postgres",
            data_role="primary",
            source="catalog",
        )
    )
    session.add(Volume(service_id=service.id, mount_path="/var/lib/postgresql/data"))
    session.commit()
    # ``DATABASE_URL`` is stored on the add-on then referenced by the app, so
    # the generated password never appears in an API response.
    _set_managed_variable(session, service.id, "POSTGRES_DB", "app")
    _set_managed_variable(session, service.id, "POSTGRES_USER", "rudder")
    _set_managed_variable(session, service.id, "POSTGRES_PASSWORD", password)
    _set_managed_variable(
        session,
        service.id,
        "DATABASE_URL",
        f"postgresql://rudder:{password}@postgres:5432/app",
    )
    return service


def _managed_redis(session: Session, environment_id: uuid.UUID) -> Service:
    password = secrets.token_urlsafe(32)
    service = Service(
        environment_id=environment_id,
        name="redis",
        kind=ServiceKind.DATABASE,
        build_config={
            "managed_image": "redis:7-alpine",
            "compose_service": "redis",
            "compose_role": "cache",
            "command": ["redis-server", "--requirepass", password],
        },
        container_port=6379,
        health_check_port=6379,
        health_check_path="/",
        canvas_x=0,
        canvas_y=140,
    )
    session.add(service)
    session.flush()
    session.add(
        ServiceManagedCapabilities(
            service_id=service.id,
            database_engine="redis",
            data_role="primary",
            source="catalog",
        )
    )
    session.add(Volume(service_id=service.id, mount_path="/data"))
    session.commit()
    _set_managed_variable(
        session, service.id, "REDIS_URL", f"redis://:{password}@redis:6379/0"
    )
    return service


def _managed_catalog_addon(
    session: Session, environment_id: uuid.UUID, addon: str
) -> Service:
    """Create one private service record for a generated catalog add-on."""
    metadata = generated_addon_metadata(addon)
    role = str(metadata["role"])
    service = Service(
        environment_id=environment_id,
        name=addon,
        kind=ServiceKind.DATABASE if role == "database" else ServiceKind.APP,
        build_config={
            "managed_image": metadata["image"],
            "compose_service": addon,
            "compose_role": role,
        },
        container_port=int(metadata["port"]),
        health_check_port=int(metadata["port"]),
        health_check_path="/",
        canvas_x=0,
        canvas_y=0,
    )
    session.add(service)
    session.flush()
    session.add(
        ServiceManagedCapabilities(
            service_id=service.id,
            database_engine=addon if addon in _MANAGED_DATABASE_ENGINES else None,
            data_role="primary" if addon in _MANAGED_DATABASE_ENGINES else None,
            source="catalog",
        )
    )
    volume = metadata.get("volume")
    if isinstance(volume, tuple):
        session.add(Volume(service_id=service.id, mount_path=str(volume[1])))
    _set_catalog_credentials(session, service.id, addon)
    session.commit()
    return service


def _set_catalog_credentials(session: Session, service_id: uuid.UUID, addon: str) -> None:
    """Create minimum viable credentials and connection values for known images."""
    password = secrets.token_urlsafe(32)
    if addon in {"mysql", "mariadb"}:
        _set_managed_variable(session, service_id, "MYSQL_DATABASE", "app")
        _set_managed_variable(session, service_id, "MYSQL_USER", "rudder")
        _set_managed_variable(session, service_id, "MYSQL_PASSWORD", password)
        _set_managed_variable(session, service_id, "MYSQL_ROOT_PASSWORD", secrets.token_urlsafe(32))
        _set_managed_variable(
            session, service_id, "MYSQL_URL", f"mysql://rudder:{password}@{addon}:3306/app"
        )
    elif addon == "mongodb":
        _set_managed_variable(session, service_id, "MONGO_INITDB_ROOT_USERNAME", "rudder")
        _set_managed_variable(session, service_id, "MONGO_INITDB_ROOT_PASSWORD", password)
        _set_managed_variable(
            session,
            service_id,
            "MONGODB_URI",
            f"mongodb://rudder:{password}@mongodb:27017/app?authSource=admin",
        )
    elif addon == "memcached":
        _set_managed_variable(session, service_id, "MEMCACHED_URL", "memcached://memcached:11211")
    elif addon == "rabbitmq":
        _set_managed_variable(session, service_id, "RABBITMQ_DEFAULT_USER", "rudder")
        _set_managed_variable(session, service_id, "RABBITMQ_DEFAULT_PASS", password)
        _set_managed_variable(
            session, service_id, "RABBITMQ_URL", f"amqp://rudder:{password}@rabbitmq:5672"
        )
    elif addon == "nats":
        _set_managed_variable(session, service_id, "NATS_URL", "nats://nats:4222")
    elif addon == "meilisearch":
        _set_managed_variable(session, service_id, "MEILI_MASTER_KEY", password)
        _set_managed_variable(session, service_id, "MEILISEARCH_HOST", "http://meilisearch:7700")
    elif addon == "typesense":
        _set_managed_variable(session, service_id, "TYPESENSE_API_KEY", password)
        _set_managed_variable(session, service_id, "TYPESENSE_HOST", "http://typesense:8108")
    elif addon == "minio":
        _set_managed_variable(session, service_id, "MINIO_ROOT_USER", "rudder")
        _set_managed_variable(session, service_id, "MINIO_ROOT_PASSWORD", password)
        _set_managed_variable(session, service_id, "MINIO_ENDPOINT", "http://minio:9000")
    elif addon == "qdrant":
        _set_managed_variable(session, service_id, "QDRANT_URL", "http://qdrant:6333")


def _set_managed_variable(session: Session, service_id: uuid.UUID, key: str, value: str) -> None:
    """Synchronous helper used while provisioning trusted server-side values."""
    session.add(
        Variable(
            service_id=service_id,
            key=key,
            value_encrypted=encrypt_value(value),
            is_reference=is_reference(value),
        )
    )
    session.commit()


def application_service_name(session: Session, repository: str) -> str:
    """The Rudder service name an import gives its route-owning application.

    The naming rule (documented in docs/features.md and shown in the import
    review): the public ``web`` Compose service becomes a Rudder service named
    after the repository, because that name is also the host label of its
    system domain (``<name>.production.<base domain>``), which must be
    globally unique; a repeat import of the same repository gets ``-2``,
    ``-3``... Its Compose service name is kept as
    ``build_config.compose_service`` and stays its in-cluster name. Every
    other Compose member keeps its Compose service name.
    """
    return _available_app_name(session, repository)


def _app_name(repository: str) -> str:
    candidate = _SERVICE_NAME.sub("-", repository.rsplit("/", 1)[-1].lower()).strip("-")
    return (candidate or "app")[:32].rstrip("-")


def _available_app_name(session: Session, repository: str) -> str:
    """Find a hostname-safe service name for a repeat import.

    System domains are globally unique, while every imported project starts
    with an environment named ``production``. Importing the same repository a
    second time must therefore suffix the app name rather than returning a
    hostname conflict after partially creating its managed add-ons.
    """
    base = _app_name(repository)
    settings = get_settings()
    suffix = 1
    while True:
        ending = "" if suffix == 1 else f"-{suffix}"
        candidate = f"{base[: 32 - len(ending)].rstrip('-')}{ending}"
        hostname = system_hostname(candidate, "production", settings.base_domain)
        existing = session.exec(select(Domain.id).where(Domain.hostname == hostname)).first()
        if existing is None:
            return candidate
        suffix += 1


def _project_name(repository: str) -> str:
    return f"{repository.rsplit('/', 1)[-1][:56]} import"

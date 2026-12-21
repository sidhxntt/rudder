"""Which services the Kubernetes runtime releases, and under what name.

With ``RUDDER_RUNTIME=kubernetes`` every deployment is a Kubernetes release in
the environment's namespace. There are two release shapes, both rendered by
``runtime.kubernetes.KubernetesRuntime`` from the same member model
(``runtime.models.ComposeService``):

* **Imported graph.** The application of a GitHub import is released together
  with every member of its Compose graph (``GitHubImportService`` rows). A
  member's Kubernetes name is its Compose service name.
* **Standalone service.** A service created directly (``POST
  /environments/{id}/services``, ``rudder service create``, or a database
  template) is released on its own, as a one-member release, in the same
  environment namespace. Its Kubernetes name is the Rudder service name, which
  is unique in the environment. Together, an environment's standalone services
  form one implicit graph rooted in the environment: each reaches the others by
  service name (``postgres``, ``redis``, ``api``), as members of an imported
  graph do.

Nothing on the Kubernetes runtime is ever sent to a Docker node agent. The few
genuinely unsupported cases are refused with a clear reason by
:func:`kubernetes_release_refusal`, both at the deploy endpoint (422) and in the
deploy worker (failed deployment), before anything is built.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlmodel import Session, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    GitHubImport,
    GitHubImportService,
    Service,
    ServiceKind,
    ServiceManagedCapabilities,
)
from rudder_cp.runtime.models import dns_label
from rudder_cp.runtime.targets import cloud_provider

# Compose roles whose members keep data or serve only other members. They are
# never given a public route.
DATA_ROLES = frozenset({"database", "cache", "broker", "search", "storage"})


@dataclass(frozen=True)
class ReleaseRefusal:
    """Why the Kubernetes runtime will not release a service."""

    code: str
    message: str


def owning_import(session: Session, service_id: UUID) -> GitHubImport | None:
    """The GitHub import whose application this service is, if any."""
    return session.exec(
        select(GitHubImport).where(GitHubImport.app_service_id == service_id)
    ).first()


def import_mapping(session: Session, service_id: UUID) -> GitHubImportService | None:
    """The service's membership in an imported graph, if any."""
    return session.exec(
        select(GitHubImportService).where(GitHubImportService.service_id == service_id)
    ).first()


def is_standalone(session: Session, service: Service) -> bool:
    """A directly created service: neither an imported application nor a member."""
    return (
        owning_import(session, service.id) is None
        and import_mapping(session, service.id) is None
    )


def kubernetes_release_owner_ids(session: Session) -> set[UUID]:
    """Services whose deployments are Kubernetes releases on that runtime.

    That is every imported application (one release for its whole graph) and
    every standalone service (one release each). Members of an imported graph
    never own a deployment of their own.
    """
    owners = set(session.exec(select(GitHubImport.app_service_id)).all())
    members = set(session.exec(select(GitHubImportService.service_id)).all())
    standalone = set(session.exec(select(Service.id)).all()) - members - owners
    return owners | standalone


def kubernetes_operations_blocker(
    session: Session, service: Service, settings: Settings
) -> str | None:
    """None when a Kubernetes release reconciles this service's operations.

    Imported-graph members are reconciled through their application's
    release, standalone services through their own release. A standalone
    service the runtime refuses to release returns the refusal's reason.
    """
    if import_mapping(session, service.id) is not None:
        return None
    refusal = kubernetes_release_refusal(
        session, service, settings.model_copy(update={"runtime": "kubernetes"})
    )
    return refusal.message if refusal is not None else None


def member_name(session: Session, service: Service) -> str:
    """The name the service's Kubernetes objects carry in ``rudder.service``."""
    mapping = import_mapping(session, service.id)
    return mapping.compose_service if mapping is not None else service.name


def standalone_role(service: Service) -> str:
    """The Compose-style role of a standalone service.

    Database templates record theirs in ``build_config.compose_role``
    (``database``, ``cache``, ...). Anything else is an application.
    """
    role = service.build_config.get("compose_role")
    if isinstance(role, str) and role:
        return role
    return "database" if service.kind is ServiceKind.DATABASE else "web"


def is_private_data_service(service: Service) -> bool:
    """A database, cache, broker, search or storage service: never routed.

    Such a service gets no system domain when it is created, no public
    Ingress, and no deployment-pinned URL, on every runtime. Because it has no
    system domain, a PR-environment clone (``environments.clone_environment``,
    which routes only services that have one in the source) leaves it
    unrouted too.
    """
    return service.kind is ServiceKind.DATABASE or standalone_role(service) in DATA_ROLES


def standalone_is_public(service: Service) -> bool:
    """Applications with a port get their system domain as a public Ingress.

    Data services (templates, or any ``database`` kind) stay private: they are
    reachable only inside the environment namespace, by service name.
    """
    return (
        service.kind is ServiceKind.APP
        and not is_private_data_service(service)
        and service.container_port > 0
    )


def catalog_capabilities(session: Session, service: Service) -> ServiceManagedCapabilities | None:
    capabilities = session.exec(
        select(ServiceManagedCapabilities).where(
            ServiceManagedCapabilities.service_id == service.id
        )
    ).first()
    if capabilities is None or capabilities.source != "catalog":
        return None
    return capabilities


def is_catalog_template(session: Session, service: Service) -> bool:
    """A Postgres/Redis/MySQL (or other catalog) service Rudder provisioned.

    Its image is a reviewed catalog tag, run exactly as the same add-on is in
    an imported graph, so it is not subject to the provider's digest rule.
    """
    return (
        isinstance(service.build_config.get("managed_image"), str)
        and catalog_capabilities(session, service) is not None
    )


def kubernetes_release_refusal(
    session: Session, service: Service, settings: Settings
) -> ReleaseRefusal | None:
    """Return why the Kubernetes runtime cannot release ``service``, or None.

    Everything else (an imported application, or any standalone repository,
    Docker-image or template service) is released.
    """
    if settings.runtime != "kubernetes":
        return None
    if owning_import(session, service.id) is not None:
        return None
    mapping = import_mapping(session, service.id)
    if mapping is not None:
        return ReleaseRefusal(
            "kubernetes_managed_by_import",
            "This service is a member of a GitHub-imported graph and is released "
            "with its application. Deploy the imported application instead.",
        )
    name = dns_label(service.name)
    clash = session.exec(
        select(GitHubImportService.compose_service)
        .join(Service, Service.id == GitHubImportService.service_id)  # type: ignore[arg-type]
        .where(Service.environment_id == service.environment_id)
    ).all()
    if any(dns_label(compose_service) == name for compose_service in clash):
        return ReleaseRefusal(
            "kubernetes_service_name_conflict",
            f"A GitHub-imported service in this environment already uses the Kubernetes "
            f"name {name!r}. Rename this service so the two do not share a name in the "
            "environment namespace.",
        )
    managed_image = service.build_config.get("managed_image")
    provider = cloud_provider(settings)
    if (
        isinstance(managed_image, str)
        and provider.requires_immutable_digest
        and not is_catalog_template(session, service)
    ):
        try:
            provider.validate_image_reference(managed_image)
        except ValueError as exc:
            return ReleaseRefusal(
                "kubernetes_image_not_allowed",
                f"{provider.display_name} runs only immutable images from its registry. "
                f"{exc}",
            )
    return None

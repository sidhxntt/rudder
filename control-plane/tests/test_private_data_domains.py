"""Pinned ``d-`` domains of private data services created before #174 are removed."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

import rudder_cp.services.worker as worker
from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    DomainTargetType,
    Environment,
    Project,
    Service,
    ServiceKind,
    User,
)
from rudder_cp.services.release_retention import (
    platform_deployment_hostname_prefix,
    remove_private_data_pinned_domains,
)


@pytest.fixture
def engine(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'domains.db'}")
    SQLModel.metadata.create_all(engine)
    yield engine
    engine.dispose()


def _seed(engine) -> dict[str, str]:
    """An app, a Postgres template, a Redis cache role, each with one release."""
    with Session(engine) as session:
        user = User(email="domains@example.test", password_hash="x")
        session.add(user)
        session.commit()
        project = Project(name="shop", owner_id=user.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add(environment)
        session.commit()
        app = Service(environment_id=environment.id, name="web", container_port=3000)
        postgres = Service(
            environment_id=environment.id,
            name="postgres",
            kind=ServiceKind.DATABASE,
            build_config={"compose_role": "database"},
        )
        redis = Service(
            environment_id=environment.id,
            name="redis",
            build_config={"compose_role": "cache"},
        )
        session.add_all([app, postgres, redis])
        session.commit()
        hosts: dict[str, str] = {}
        for service in (app, postgres, redis):
            deployment = Deployment(service_id=service.id, status=DeploymentStatus.LIVE)
            session.add(deployment)
            session.commit()
            hostname = f"{platform_deployment_hostname_prefix(deployment.id)}localhost"
            session.add(
                Domain(
                    hostname=hostname,
                    environment_id=environment.id,
                    target_type=DomainTargetType.DEPLOYMENT,
                    deployment_id=deployment.id,
                )
            )
            hosts[service.name] = hostname
            if service is postgres:
                # A domain the user pinned to the same release is theirs.
                session.add(
                    Domain(
                        hostname="db-snapshot.example.com",
                        environment_id=environment.id,
                        target_type=DomainTargetType.DEPLOYMENT,
                        deployment_id=deployment.id,
                    )
                )
        session.add(
            Domain(
                hostname="web.production.localhost",
                environment_id=environment.id,
                target_type=DomainTargetType.SERVICE,
                service_id=app.id,
                is_system=True,
            )
        )
        session.commit()
        return hosts


def _hostnames(engine) -> set[str]:
    with Session(engine) as session:
        return set(session.exec(select(Domain.hostname)).all())


def test_only_platform_hosts_of_private_data_releases_are_removed(engine) -> None:
    hosts = _seed(engine)

    with Session(engine) as session:
        removed = remove_private_data_pinned_domains(session)

    assert sorted(removed) == sorted([hosts["postgres"], hosts["redis"]])
    assert _hostnames(engine) == {
        hosts["web"],
        "db-snapshot.example.com",
        "web.production.localhost",
    }
    # Idempotent: nothing left to remove.
    with Session(engine) as session:
        assert remove_private_data_pinned_domains(session) == []


async def test_worker_start_removes_them_and_rerenders_docker_routing(
    engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts = _seed(engine)
    renders: list[Settings] = []

    async def render_all(_session: Session, settings: Settings) -> None:
        renders.append(settings)

    monkeypatch.setattr(worker.traefik, "render_all", render_all)
    settings = Settings(secret_keys="", traefik_dynamic_dir=str(tmp_path / "dynamic"))

    assert await worker.remove_stale_private_data_domains(engine=engine, settings=settings) == 2
    assert hosts["postgres"] not in _hostnames(engine)
    assert len(renders) == 1

    # A second start changes nothing and renders nothing.
    assert await worker.remove_stale_private_data_domains(engine=engine, settings=settings) == 0
    assert len(renders) == 1


async def test_kubernetes_runtime_does_not_render_traefik(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(engine)

    async def forbidden(*_args: object) -> None:
        raise AssertionError("Kubernetes routing is the Ingress, not Traefik files")

    monkeypatch.setattr(worker.traefik, "render_all", forbidden)
    settings = Settings(secret_keys="", runtime="kubernetes")
    assert await worker.remove_stale_private_data_domains(engine=engine, settings=settings) == 2

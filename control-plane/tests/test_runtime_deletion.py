"""Runtime cleanup when a service or environment is deleted."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings, get_settings
from rudder_cp.db import get_session
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    DomainTargetType,
    Environment,
    GitHubImport,
    GitHubImportService,
    Instance,
    InstanceStatus,
    Node,
    Project,
    RuntimeMetric,
    Service,
    ServiceManagedCapabilities,
    ServiceOperation,
    ServiceOperationsState,
    User,
    Volume,
)
from rudder_cp.models.operations import OperationKind
from rudder_cp.routers import environments as environments_router
from rudder_cp.routers import services as services_router
from rudder_cp.schemas.common import RudderError, install_error_handlers
from rudder_cp.security import issue_token
from rudder_cp.services import environments, projects, services, traefik
from rudder_cp.services.agent_client import AgentError
from rudder_cp.services.services import RuntimeCleanupError


class RecordingAgent:
    def __init__(self) -> None:
        self.removed: list[str] = []

    async def remove(self, container_id: str, *, drain_seconds: float) -> None:
        assert drain_seconds == 0
        self.removed.append(container_id)


class FailingAgent:
    async def remove(self, container_id: str, *, drain_seconds: float) -> None:
        raise AgentError(f"cannot remove {container_id}")


class FailOnSecondRemovalAgent:
    def __init__(self) -> None:
        self.removed: list[str] = []

    async def remove(self, container_id: str, *, drain_seconds: float) -> None:
        if self.removed:
            raise AgentError(f"cannot remove {container_id}")
        self.removed.append(container_id)


class RecordingKubernetesApi:
    def __init__(self, *, namespace_exists: list[bool] | None = None) -> None:
        self.deleted_namespaces: list[str] = []
        self.checked_namespaces: list[str] = []
        self.namespace_exists_results = iter(namespace_exists or [False])
        self.closed = False

    async def delete_namespace(self, namespace: str) -> None:
        self.deleted_namespaces.append(namespace)

    async def namespace_exists(self, namespace: str) -> bool:
        self.checked_namespaces.append(namespace)
        return next(self.namespace_exists_results, False)

    async def close(self) -> None:
        self.closed = True


class HangingKubernetesApi(RecordingKubernetesApi):
    async def delete_namespace(self, namespace: str) -> None:
        self.deleted_namespaces.append(namespace)
        await asyncio.Event().wait()


class FailingKubernetesApi(RecordingKubernetesApi):
    async def delete_namespace(self, namespace: str) -> None:
        self.deleted_namespaces.append(namespace)
        raise RuntimeError("Kubernetes API unavailable")


class HangingCloseKubernetesApi(RecordingKubernetesApi):
    async def close(self) -> None:
        self.closed = True
        await asyncio.Event().wait()


def _route_files(settings: Settings) -> list[Path]:
    return list(Path(settings.traefik_dynamic_dir).glob("*.yml"))


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(traefik_dynamic_dir=str(tmp_path / "dynamic"))


def _live_service(session: Session, environment: Environment, node: Node, name: str) -> Service:
    service = Service(environment_id=environment.id, name=name, container_port=3000)
    session.add(service)
    session.flush()
    domain = Domain(
        hostname=f"{name}.{environment.name}.localhost",
        environment_id=environment.id,
        target_type=DomainTargetType.SERVICE,
        service_id=service.id,
        is_system=True,
    )
    deployment = Deployment(service_id=service.id, status=DeploymentStatus.LIVE)
    session.add(domain)
    session.add(deployment)
    session.flush()
    session.add(
        Instance(
            deployment_id=deployment.id,
            node_id=node.id,
            container_id=f"container-{name}",
            status=InstanceStatus.HEALTHY,
        )
    )
    session.commit()
    session.refresh(service)
    return service


async def test_deleting_a_live_service_removes_only_its_container_and_route(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        session.add(user)
        session.commit()
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        other = _live_service(session, environment, node, "other")

        await traefik.render_all(session, settings)
        route_files = await asyncio.to_thread(_route_files, settings)
        assert len(route_files) == 2

        agent = RecordingAgent()
        await services.delete_service(session, api.id, agent=agent, settings=settings)

        assert agent.removed == ["container-api"]
        assert session.get(Service, api.id) is None
        assert session.get(Service, other.id) is not None
        assert session.exec(select(Instance)).one().container_id == "container-other"
        assert len(await asyncio.to_thread(_route_files, settings)) == 1


async def test_deleting_a_service_removes_its_runtime_metrics_first(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add_all([user, project, environment, node])
        session.commit()
        api = _live_service(session, environment, node, "api")
        deployment = session.exec(
            select(Deployment).where(Deployment.service_id == api.id)
        ).one()
        instance = session.exec(
            select(Instance).where(Instance.deployment_id == deployment.id)
        ).one()
        assert instance is not None
        metric = RuntimeMetric(
            instance_id=instance.id,
            captured_at=datetime.now(UTC),
            resolution_seconds=10,
            cpu_percent=1.0,
            memory_bytes=1024,
        )
        session.add(metric)
        session.commit()

        await services.delete_service(session, api.id, agent=RecordingAgent(), settings=settings)

        assert session.get(RuntimeMetric, metric.id) is None


async def test_deleting_a_service_removes_its_volume_before_the_service(engine, settings):
    """A managed add-on must be deletable even though its volume has an FK."""
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        postgres = _live_service(session, environment, node, "postgres")
        volume = Volume(service_id=postgres.id, mount_path="/var/lib/postgresql/data")
        session.add(volume)
        session.commit()

        await services.delete_service(
            session,
            postgres.id,
            agent=RecordingAgent(),
            settings=settings,
            confirm_volume_deletion=True,
        )

        assert session.get(Service, postgres.id) is None
        assert session.get(Volume, volume.id) is None


async def test_deleting_a_service_removes_operation_history_before_the_service(
    engine, settings
):
    """Operation history has a service FK and must not block regular deletion."""
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        operation = ServiceOperation(
            service_id=api.id,
            kind=OperationKind.SCALE,
            requested={"replicas": 2},
        )
        session.add(operation)
        session.commit()

        await services.delete_service(session, api.id, agent=RecordingAgent(), settings=settings)

        assert session.get(Service, api.id) is None
        assert session.get(ServiceOperation, operation.id) is None


async def test_deleting_a_service_removes_operation_state_and_capabilities_before_the_service(
    engine, settings
):
    """Every operations child must be removed before its service parent."""
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        postgres = _live_service(session, environment, node, "postgres")
        capabilities = ServiceManagedCapabilities(
            service_id=postgres.id,
            database_engine="postgres",
            allowed_job_commands=[["pg_dump"]],
        )
        operation_state = ServiceOperationsState(
            service_id=postgres.id,
            desired={"run": {"replicas": 2}},
        )
        session.add(capabilities)
        session.add(operation_state)
        session.commit()

        await services.delete_service(
            session, postgres.id, agent=RecordingAgent(), settings=settings
        )

        assert session.get(Service, postgres.id) is None
        assert session.get(ServiceManagedCapabilities, capabilities.id) is None
        assert session.get(ServiceOperationsState, operation_state.id) is None


async def test_deleting_a_live_environment_removes_its_containers_and_routes(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        session.add(user)
        session.commit()
        project = Project(name="shop", owner_id=user.id)
        production = Environment(project_id=project.id, name="production", is_production=True)
        staging = Environment(project_id=project.id, name="staging")
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(project)
        session.add(production)
        session.add(staging)
        session.add(node)
        session.commit()
        api = _live_service(session, production, node, "api")
        staging_api = _live_service(session, staging, node, "staging-api")
        capabilities = ServiceManagedCapabilities(
            service_id=api.id,
            database_engine="postgres",
            allowed_job_commands=[["pg_dump"]],
        )
        operation_state = ServiceOperationsState(
            service_id=api.id,
            desired={"run": {"replicas": 2}},
        )
        session.add(capabilities)
        session.add(operation_state)
        session.commit()

        await traefik.render_all(session, settings)
        agent = RecordingAgent()
        await environments.delete_environment(
            session, production.id, agent=agent, settings=settings
        )

        assert agent.removed == ["container-api"]
        assert session.get(Environment, production.id) is None
        assert session.get(Service, api.id) is None
        assert session.get(ServiceManagedCapabilities, capabilities.id) is None
        assert session.get(ServiceOperationsState, operation_state.id) is None
        assert session.get(Service, staging_api.id) is not None
        assert len(await asyncio.to_thread(_route_files, settings)) == 1


async def test_deleting_kubernetes_environment_waits_for_namespace_before_purging_database(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    api = RecordingKubernetesApi(namespace_exists=[True, False])

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)

    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add_all([user, project, environment])
        session.commit()

        await environments.delete_environment(
            session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
        )

        namespace = f"{kubernetes_settings.kubernetes_namespace_prefix}-{environment.id.hex[:12]}"
        assert api.deleted_namespaces == [namespace]
        assert api.checked_namespaces == [namespace, namespace]
        assert api.closed is True
        assert session.get(Environment, environment.id) is None


async def test_deleting_kubernetes_project_removes_every_namespace_without_docker_cleanup(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    api = RecordingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)

    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        production = Environment(project_id=project.id, name="production", is_production=True)
        staging = Environment(project_id=project.id, name="staging")
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add_all([user, project, production, staging, node])
        session.commit()
        _live_service(session, production, node, "api")
        _live_service(session, staging, node, "staging-api")

        agent = RecordingAgent()
        await projects.delete_project(
            session, project.id, agent=agent, settings=kubernetes_settings
        )

        expected_namespaces = {
            f"{kubernetes_settings.kubernetes_namespace_prefix}-{production.id.hex[:12]}",
            f"{kubernetes_settings.kubernetes_namespace_prefix}-{staging.id.hex[:12]}",
        }
        assert set(api.deleted_namespaces) == expected_namespaces
        assert agent.removed == []
        assert session.get(Project, project.id) is None


async def test_kubernetes_namespace_teardown_failure_keeps_environment_for_retry(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(
        update={
            "runtime": "kubernetes",
            "kubernetes_namespace_deletion_timeout_seconds": 0,
        }
    )
    api = RecordingKubernetesApi(namespace_exists=[True])

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)

    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add_all([user, project, environment])
        session.commit()

        with pytest.raises(RudderError) as raised:
            await environments.delete_environment(
                session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
            )

        assert raised.value.code == "kubernetes_namespace_teardown_failed"
        assert session.get(Environment, environment.id) is not None
        assert api.closed is True


# ---- backup identity unbind on environment deletion -------------------------


class OrderedKubernetesApi(RecordingKubernetesApi):
    """Records namespace calls into a list shared with the binder."""

    def __init__(self, events: list[tuple[str, str]], **kwargs) -> None:
        super().__init__(**kwargs)
        self.events = events

    async def delete_namespace(self, namespace: str) -> None:
        self.events.append(("delete_namespace", namespace))
        await super().delete_namespace(namespace)

    async def namespace_exists(self, namespace: str) -> bool:
        exists = await super().namespace_exists(namespace)
        self.events.append(("namespace_exists" if exists else "namespace_gone", namespace))
        return exists


class RecordingBinder:
    def __init__(
        self,
        events: list[tuple[str, str]],
        *,
        error: Exception | None = None,
        hang: bool = False,
    ) -> None:
        self.events = events
        self.error = error
        self.hang = hang

    async def ensure_cnpg_binding(self, *, namespace: str, service_account_name: str) -> None:
        raise AssertionError("deletion never binds")

    async def remove_cnpg_bindings(
        self, *, namespace: str, service_account_name: str | None = None
    ) -> int:
        assert service_account_name is None  # the whole namespace
        self.events.append(("unbind", namespace))
        if self.hang:
            await asyncio.Event().wait()
        if self.error is not None:
            raise self.error
        return 1


def _with_binder(monkeypatch, binder: RecordingBinder | None) -> list[Settings]:
    asked: list[Settings] = []

    def backup_identity_broker_from(settings: Settings) -> RecordingBinder | None:
        asked.append(settings)
        return binder

    monkeypatch.setattr(environments, "backup_identity_broker_from", backup_identity_broker_from)
    return asked


class RecordingLog:
    """Stands in for the module logger; other tests reconfigure logging."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str, *args, **_kwargs) -> None:
        self.warnings.append(message % args)

    def info(self, *_args, **_kwargs) -> None:
        pass


def _one_environment(session: Session) -> Environment:
    user = User(email="owner@example.com", password_hash="x")
    project = Project(name="shop", owner_id=user.id)
    environment = Environment(project_id=project.id, name="production", is_production=True)
    session.add_all([user, project, environment])
    session.commit()
    return environment


async def test_environment_deletion_unbinds_the_backup_identity_after_the_namespace_is_gone(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    events: list[tuple[str, str]] = []
    api = OrderedKubernetesApi(events, namespace_exists=[True, False])

    async def load_kubernetes_client(_settings: Settings) -> OrderedKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    asked = _with_binder(monkeypatch, RecordingBinder(events))

    with Session(engine) as session:
        environment = _one_environment(session)
        await environments.delete_environment(
            session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
        )

        namespace = f"{kubernetes_settings.kubernetes_namespace_prefix}-{environment.id.hex[:12]}"
        # Unbind only once Kubernetes has confirmed the namespace is gone.
        assert events == [
            ("delete_namespace", namespace),
            ("namespace_exists", namespace),
            ("namespace_gone", namespace),
            ("unbind", namespace),
        ]
        assert asked == [kubernetes_settings]
        assert session.get(Environment, environment.id) is None


@pytest.mark.parametrize(
    "binder",
    [
        RecordingBinder([], error=RuntimeError("backup identity broker could not unbind")),
        RecordingBinder([], error=ValueError("backup identity requires a Rudder namespace")),
    ],
)
async def test_a_failed_unbind_is_logged_and_never_blocks_environment_deletion(
    engine, settings, monkeypatch, binder
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    api = RecordingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    _with_binder(monkeypatch, binder)
    log = RecordingLog()
    monkeypatch.setattr(environments, "log", log)

    with Session(engine) as session:
        environment = _one_environment(session)
        await environments.delete_environment(
            session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
        )

        assert binder.events  # it was attempted
        assert session.get(Environment, environment.id) is None
        assert len(log.warnings) == 1
        assert log.warnings[0].startswith("could not unbind the backup identity")


async def test_a_hanging_unbind_is_cut_off_and_deletion_continues(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    api = RecordingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    monkeypatch.setattr(environments, "BACKUP_IDENTITY_UNBIND_TIMEOUT_SECONDS", 0.01)
    binder = RecordingBinder([], hang=True)
    _with_binder(monkeypatch, binder)
    log = RecordingLog()
    monkeypatch.setattr(environments, "log", log)

    with Session(engine) as session:
        environment = _one_environment(session)
        await asyncio.wait_for(
            environments.delete_environment(
                session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
            ),
            timeout=5,
        )

        assert session.get(Environment, environment.id) is None
        assert log.warnings and log.warnings[0].startswith("could not unbind the backup identity")


async def test_a_broker_lookup_failure_never_blocks_environment_deletion(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    api = RecordingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        return api

    def broken(_settings: Settings) -> None:
        raise ValueError("Unsupported RUDDER_KUBERNETES_TARGET")

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    monkeypatch.setattr(environments, "backup_identity_broker_from", broken)

    with Session(engine) as session:
        environment = _one_environment(session)
        await environments.delete_environment(
            session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
        )
        assert session.get(Environment, environment.id) is None


async def test_a_failed_namespace_teardown_keeps_the_backup_identity_bound(
    engine, settings, monkeypatch
):
    """The environment survives for a retry, so its database keeps its binding."""

    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    events: list[tuple[str, str]] = []

    async def load_kubernetes_client(_settings: Settings) -> FailingKubernetesApi:
        return FailingKubernetesApi()

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    _with_binder(monkeypatch, RecordingBinder(events))

    with Session(engine) as session:
        environment = _one_environment(session)
        with pytest.raises(RudderError):
            await environments.delete_environment(
                session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
            )

        assert events == []
        assert session.get(Environment, environment.id) is not None


async def test_kind_has_no_broker_so_deletion_skips_the_unbind(engine, settings, monkeypatch):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    assert kubernetes_settings.kubernetes_target == "kind"
    assert environments.backup_identity_broker_from(kubernetes_settings) is None
    api = RecordingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)

    with Session(engine) as session:
        environment = _one_environment(session)
        await environments.delete_environment(
            session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
        )
        assert session.get(Environment, environment.id) is None


async def test_project_deletion_unbinds_every_environment_namespace(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    events: list[tuple[str, str]] = []
    api = OrderedKubernetesApi(events)

    async def load_kubernetes_client(_settings: Settings) -> OrderedKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    _with_binder(monkeypatch, RecordingBinder(events))

    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        production = Environment(project_id=project.id, name="production", is_production=True)
        staging = Environment(project_id=project.id, name="staging")
        session.add_all([user, project, production, staging])
        session.commit()

        await projects.delete_project(
            session, project.id, agent=RecordingAgent(), settings=kubernetes_settings
        )

        prefix = kubernetes_settings.kubernetes_namespace_prefix
        expected = {f"{prefix}-{production.id.hex[:12]}", f"{prefix}-{staging.id.hex[:12]}"}
        assert {namespace for event, namespace in events if event == "unbind"} == expected
        for namespace in expected:
            assert events.index(("namespace_gone", namespace)) < events.index(
                ("unbind", namespace)
            )
        assert session.get(Project, project.id) is None


async def test_hanging_kubernetes_namespace_delete_returns_retryable_error_and_keeps_database(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(
        update={
            "runtime": "kubernetes",
            "kubernetes_namespace_deletion_timeout_seconds": 0.01,
        }
    )
    api = HangingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> HangingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add_all([user, project, environment])
        session.commit()

        with pytest.raises(RudderError) as raised:
            await asyncio.wait_for(
                environments.delete_environment(
                    session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
                ),
                timeout=0.1,
            )

        assert raised.value.status_code == 503
        assert raised.value.code == "kubernetes_namespace_teardown_failed"
        assert session.get(Environment, environment.id) is not None
        assert api.closed is True


async def test_kubernetes_namespace_api_error_is_retryable_and_keeps_database(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})
    api = FailingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> FailingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add_all([user, project, environment])
        session.commit()

        with pytest.raises(RudderError) as raised:
            await environments.delete_environment(
                session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
            )

        assert raised.value.status_code == 503
        assert raised.value.code == "kubernetes_namespace_teardown_failed"
        assert raised.value.details["retryable"] is True
        assert session.get(Environment, environment.id) is not None
        assert api.closed is True


async def test_kubernetes_client_initialization_error_is_retryable_and_keeps_database(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(update={"runtime": "kubernetes"})

    async def load_kubernetes_client(_settings: Settings) -> RecordingKubernetesApi:
        raise RuntimeError("Kubernetes credentials unavailable")

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add_all([user, project, environment])
        session.commit()

        with pytest.raises(RudderError) as raised:
            await environments.delete_environment(
                session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
            )

        assert raised.value.status_code == 503
        assert raised.value.code == "kubernetes_namespace_teardown_failed"
        assert session.get(Environment, environment.id) is not None


async def test_hanging_kubernetes_client_close_is_retryable_and_keeps_database(
    engine, settings, monkeypatch
):
    kubernetes_settings = settings.model_copy(
        update={
            "runtime": "kubernetes",
            "kubernetes_namespace_deletion_timeout_seconds": 0.01,
        }
    )
    api = HangingCloseKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> HangingCloseKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add_all([user, project, environment])
        session.commit()

        with pytest.raises(RudderError) as raised:
            await asyncio.wait_for(
                environments.delete_environment(
                    session, environment.id, agent=RecordingAgent(), settings=kubernetes_settings
                ),
                timeout=0.1,
            )

        assert raised.value.status_code == 503
        assert raised.value.code == "kubernetes_namespace_teardown_failed"
        assert session.get(Environment, environment.id) is not None
        assert api.closed is True


def test_kubernetes_namespace_deletion_poll_interval_must_be_finite_and_positive() -> None:
    for invalid_interval in (0, -1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            Settings(kubernetes_namespace_deletion_poll_seconds=invalid_interval)


def test_kubernetes_namespace_deletion_timeout_must_be_finite_and_positive() -> None:
    for invalid_interval in (0, -1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            Settings(kubernetes_namespace_deletion_timeout_seconds=invalid_interval)


async def test_failed_service_runtime_cleanup_keeps_database_and_route(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        await traefik.render_all(session, settings)

        with pytest.raises(RuntimeCleanupError, match="cannot remove container-api"):
            await services.delete_service(session, api.id, agent=FailingAgent(), settings=settings)

        assert session.get(Service, api.id) is not None
        assert session.exec(select(Deployment)).one().service_id == api.id
        assert session.exec(select(Instance)).one().container_id == "container-api"
        assert session.exec(select(Domain)).one().service_id == api.id
        assert len(await asyncio.to_thread(_route_files, settings)) == 1


async def test_partial_runtime_cleanup_removes_dead_backend_from_traefik(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        deployment = session.exec(select(Deployment)).one()
        first_instance = session.exec(select(Instance)).one()
        first_instance.container_id = "container-first"
        session.add(first_instance)
        session.add(
            Instance(
                deployment_id=deployment.id,
                node_id=node.id,
                container_id="container-second",
                status=InstanceStatus.HEALTHY,
            )
        )
        session.commit()
        await traefik.render_all(session, settings)

        agent = FailOnSecondRemovalAgent()
        with pytest.raises(RuntimeCleanupError, match="cannot remove container-second"):
            await services.delete_service(session, api.id, agent=agent, settings=settings)

        assert agent.removed == ["container-first"]
        assert session.get(Service, api.id) is not None
        assert session.exec(select(Deployment)).one().service_id == api.id
        instances = session.exec(select(Instance).order_by(Instance.created_at)).all()
        assert [instance.status for instance in instances] == [
            InstanceStatus.STOPPED,
            InstanceStatus.HEALTHY,
        ]
        route = (await asyncio.to_thread(_route_files, settings))[0].read_text()
        assert "container-fi" not in route
        assert "container-se" in route


async def test_failed_environment_runtime_cleanup_keeps_database_and_route(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        await traefik.render_all(session, settings)

        with pytest.raises(RuntimeCleanupError, match="cannot remove container-api"):
            await environments.delete_environment(
                session, environment.id, agent=FailingAgent(), settings=settings
            )

        assert session.get(Environment, environment.id) is not None
        assert session.get(Service, api.id) is not None
        assert session.exec(select(Deployment)).one().service_id == api.id
        assert session.exec(select(Instance)).one().container_id == "container-api"
        assert session.exec(select(Domain)).one().service_id == api.id
        assert len(await asyncio.to_thread(_route_files, settings)) == 1


async def test_deleting_a_live_project_removes_its_containers_and_routes(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        other_project = Project(name="other", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        other_environment = Environment(
            project_id=other_project.id, name="production", is_production=True
        )
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(other_project)
        session.add(environment)
        session.add(other_environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        other_api = _live_service(session, other_environment, node, "other-api")
        capabilities = ServiceManagedCapabilities(
            service_id=api.id,
            database_engine="postgres",
            allowed_job_commands=[["pg_dump"]],
        )
        operation_state = ServiceOperationsState(
            service_id=api.id,
            desired={"run": {"replicas": 2}},
        )
        session.add(capabilities)
        session.add(operation_state)
        session.commit()
        await traefik.render_all(session, settings)

        agent = RecordingAgent()
        await projects.delete_project(session, project.id, agent=agent, settings=settings)

        assert agent.removed == ["container-api"]
        assert session.get(Project, project.id) is None
        assert session.get(Service, api.id) is None
        assert session.get(ServiceManagedCapabilities, capabilities.id) is None
        assert session.get(ServiceOperationsState, operation_state.id) is None
        assert session.get(Service, other_api.id) is not None
        assert len(await asyncio.to_thread(_route_files, settings)) == 1


async def test_deleting_imported_project_removes_import_metadata(engine, settings):
    """An import must not leave foreign-key rows behind after project deletion."""
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="imported", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()

        app = _live_service(session, environment, node, "app")
        imported = GitHubImport(
            installation_id=1,
            repository="acme/imported",
            branch="main",
            compose_source="generated",
            compose_manifest="services: {}\n",
            compose_project_name="rudder-imported",
            project_id=project.id,
            app_service_id=app.id,
        )
        session.add(imported)
        session.flush()
        session.add(
            GitHubImportService(
                github_import_id=imported.id,
                service_id=app.id,
                compose_service="app",
                role="web",
                is_public=True,
            )
        )
        session.commit()

        await projects.delete_project(
            session, project.id, agent=RecordingAgent(), settings=settings
        )

        assert session.get(Project, project.id) is None
        assert session.get(GitHubImport, imported.id) is None
        assert session.exec(select(GitHubImportService)).all() == []


async def test_failed_project_runtime_cleanup_keeps_database_and_route(engine, settings):
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        await traefik.render_all(session, settings)

        with pytest.raises(RuntimeCleanupError, match="cannot remove container-api"):
            await projects.delete_project(
                session, project.id, agent=FailingAgent(), settings=settings
            )

        assert session.get(Project, project.id) is not None
        assert session.get(Environment, environment.id) is not None
        assert session.get(Service, api.id) is not None
        assert session.exec(select(Deployment)).one().service_id == api.id
        assert session.exec(select(Instance)).one().container_id == "container-api"
        assert session.exec(select(Domain)).one().service_id == api.id
        assert len(await asyncio.to_thread(_route_files, settings)) == 1


def test_service_delete_returns_runtime_cleanup_error(engine, settings, monkeypatch):
    monkeypatch.setenv("RUDDER_JWT_SECRET", "runtime-deletion-api-test-secret-32")
    get_settings.cache_clear()
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(user)
        session.add(project)
        session.add(environment)
        session.add(node)
        session.commit()
        api = _live_service(session, environment, node, "api")
        token = issue_token(user.id).token

    app = FastAPI()
    app.state.settings = settings
    app.state.agent = FailingAgent()
    install_error_handlers(app)
    app.include_router(services_router.router)

    def override_get_session():
        with Session(engine) as request_session:
            yield request_session

    app.dependency_overrides[get_session] = override_get_session
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        response = client.delete(f"/services/{api.id}")

    assert response.status_code == 503
    assert response.json()["code"] == "runtime_cleanup_failed"
    with Session(engine) as session:
        assert session.get(Service, api.id) is not None
    get_settings.cache_clear()


def test_environment_delete_returns_retryable_namespace_teardown_error(
    engine, settings, monkeypatch
):
    monkeypatch.setenv("RUDDER_JWT_SECRET", "runtime-deletion-api-test-secret-32")
    get_settings.cache_clear()
    kubernetes_settings = settings.model_copy(
        update={
            "runtime": "kubernetes",
            "kubernetes_namespace_deletion_timeout_seconds": 0.01,
        }
    )
    api = HangingKubernetesApi()

    async def load_kubernetes_client(_settings: Settings) -> HangingKubernetesApi:
        return api

    monkeypatch.setattr(environments, "load_kubernetes_client", load_kubernetes_client)
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        project = Project(name="shop", owner_id=user.id)
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add_all([user, project, environment])
        session.commit()
        environment_id = environment.id
        token = issue_token(user.id).token

    app = FastAPI()
    app.state.settings = kubernetes_settings
    app.state.agent = RecordingAgent()
    install_error_handlers(app)
    app.include_router(environments_router.router)

    def override_get_session():
        with Session(engine) as request_session:
            yield request_session

    app.dependency_overrides[get_session] = override_get_session
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        response = client.delete(f"/environments/{environment_id}")

    assert response.status_code == 503
    assert response.json()["code"] == "kubernetes_namespace_teardown_failed"
    with Session(engine) as session:
        assert session.get(Environment, environment_id) is not None
    assert api.closed is True
    get_settings.cache_clear()

"""Deploy-path tests, including the concurrency test D14 requires.

There is no scheduler until Phase 2, so D14 points the required concurrency test
at the deploy path instead.

Caveat stated up front: the real D11 mechanism is a Postgres advisory lock, and
these tests run on SQLite, which has none. They exercise the in-process fallback
in locks.py. That fallback shares the *shape* of the real thing — try-acquire,
no blocking, released on exit — but a test passing here does NOT prove the
Postgres path works. Re-run this file against Postgres once a database is up.
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings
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
    Project,
    Service,
    ServiceKind,
    ServiceManagedCapabilities,
    User,
    Volume,
)
from rudder_cp.schemas.common import ConflictError
from rudder_cp.services import deploy as deploy_service
from rudder_cp.services import locks
from rudder_cp.services.agent_client import (
    AgentError,
    ComposeResult,
    ComposeServiceState,
    ContainerState,
    ProbeResult,
)
from rudder_cp.services.builder import BuildFailed, BuildResult
from rudder_cp.services.deploy import run_deployment


@pytest.fixture(autouse=True)
def _clean_locks():
    locks._reset_fallback_locks()
    yield
    locks._reset_fallback_locks()


@pytest.fixture
def engine(tmp_path):
    # A file-backed SQLite database, not in-memory: the deploy path opens more
    # than one session and they must see each other's writes.
    engine = create_engine(f"sqlite:///{tmp_path/'test.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        node = Node(
            hostname="test-node",
            ip_address="127.0.0.1",
            status=NodeStatus.HEALTHY,
            cpu_total=4.0,
            memory_total_mb=8192,
        )
        session.add(node)
        session.commit()
    yield engine
    SQLModel.metadata.drop_all(engine)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        secret_keys="",
        traefik_dynamic_dir=str(tmp_path / "dynamic"),
        build_log_dir=str(tmp_path / "logs"),
        health_start_grace_seconds=0,
        health_interval_seconds=0,
        health_timeout_seconds=2,
        drain_seconds=0,
    )


@pytest.fixture
def service(engine) -> Service:
    with Session(engine) as session:
        user = User(email="a@b.c", password_hash="x")
        session.add(user)
        session.commit()
        project = Project(name="shop", owner_id=user.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add(environment)
        session.commit()
        svc = Service(
            environment_id=environment.id,
            name="api",
            source_repo="me/shop-api",
            container_port=8080,
            health_check_port=9999,
        )
        session.add(svc)
        session.commit()
        session.refresh(svc)
        return svc


class FakeAgent:
    """Stands in for the node agent. Records what the deploy path asked for."""

    def __init__(
        self,
        *,
        healthy: bool = True,
        alive_after_health: bool = True,
        compose_fails: bool = False,
        compose_services: tuple[str, ...] = ("app",),
    ):
        self.healthy = healthy
        self.alive_after_health = alive_after_health
        self.created: list[str] = []
        self.removed: list[str] = []
        self._probe_count = 0
        self.compose_fails = compose_fails
        self.compose_projects: list[str] = []
        self.compose_down_projects: list[str] = []
        self.compose_services = compose_services

    async def create_container(self, *, image, name, env, container_port, **_kw) -> ContainerState:
        self.created.append(name)
        self.last_env = env
        self.last_port = container_port
        self.last_create_kwargs = _kw
        self.last_image = image
        return ContainerState(id=f"container-{name}", status="starting", docker_status="running")

    def for_node(self, ip_address: str, *, port: int = 9000) -> "FakeAgent":
        self.selected_nodes = getattr(self, "selected_nodes", []) + [f"{ip_address}:{port}"]
        return self

    async def inspect(self, container_id: str) -> ContainerState:
        if self._probe_count and not self.alive_after_health:
            return ContainerState(id=container_id, status="stopped", exit_code=1)
        return ContainerState(id=container_id, status="healthy", docker_status="running")

    async def probe(
        self, container_id, *, path, port, timeout_seconds=5.0, protocol="http"
    ) -> ProbeResult:
        self._probe_count += 1
        self.last_protocol = protocol
        if self.healthy:
            return ProbeResult(ok=True, status_code=200, reason=None)
        return ProbeResult(ok=False, status_code=502, reason="connection refused")

    async def remove(self, container_id: str, *, drain_seconds: float) -> None:
        self.removed.append(container_id)

    async def compose_up(self, *, project_name: str, manifest: str) -> ComposeResult:
        if self.compose_fails:
            raise AgentError("compose_error: application exited")
        self.compose_projects.append(project_name)
        self.last_compose_manifest = manifest
        return ComposeResult(project_name=project_name, log="Container app Started\n")

    async def compose_ps(self, *, project_name: str) -> list[ComposeServiceState]:
        return [
            ComposeServiceState(
                service=service,
                container_id=f"compose-{project_name}-{service}",
                status="running",
                health="healthy",
                exit_code=None,
            )
            for service in self.compose_services
        ]

    async def compose_down(self, *, project_name: str) -> ComposeResult:
        self.compose_down_projects.append(project_name)
        return ComposeResult(project_name=project_name, log="Container app Removed\n")


@dataclass
class SlowBuilder:
    """A build that takes measurable time, so two deploys genuinely overlap."""

    delay: float = 0.05
    started: int = 0

    async def __call__(self, request, store, settings) -> BuildResult:
        self.started += 1
        await asyncio.sleep(self.delay)
        return BuildResult(image_tag=f"registry/{request.service_id}:sha", commit_sha="sha")


async def _ok_builder(request, store, settings) -> BuildResult:
    return BuildResult(image_tag=f"registry/{request.service_id}:abc123", commit_sha="abc123")


async def _failing_builder(request, store, settings):
    raise BuildFailed("npm install exited 1")


def _queue(engine, service_id) -> uuid.UUID:
    with Session(engine) as session:
        deployment = Deployment(service_id=service_id, status=DeploymentStatus.QUEUED)
        session.add(deployment)
        session.commit()
        return deployment.id


async def _run(engine, deployment_id, agent, settings, builder, store=None):
    from rudder_cp.logs.store import BuildLogStore

    with Session(engine) as session:
        return await run_deployment(
            deployment_id,
            session=session,
            engine=engine,
            agent=agent,  # type: ignore[arg-type]
            store=store or BuildLogStore(settings.build_log_dir),
            settings=settings,
            builder=builder,
        )


class FakeKubernetesApi:
    """Records the real imported-deploy dispatch without requiring a cluster."""

    def __init__(
        self,
        *,
        fail_service: str | None = None,
        fail_public_route_name: str | None = None,
    ) -> None:
        self.fail_service = fail_service
        self.fail_public_route_name = fail_public_route_name
        self.calls: list[tuple[str, str]] = []
        self.public_routes: dict[str, str] = {}
        self.workloads: dict[str, object] = {}
        self.closed = False

    async def ensure_namespace(self, namespace: str, _labels: dict[str, str]) -> None:
        self.calls.append(("namespace", namespace))

    async def ensure_guardrails(self, namespace: str, _labels: dict[str, str]) -> None:
        self.calls.append(("guardrails", namespace))

    async def ensure_workload_service_account(
        self, namespace: str, *, name: str, labels: dict[str, str]
    ) -> None:
        self.calls.append(("workload-service-account", name))

    async def apply_service(self, namespace: str, spec) -> None:
        self.calls.append(("service", spec.name))

    async def apply_workload(self, namespace: str, spec) -> None:
        self.calls.append(("workload", spec.name))
        self.workloads[spec.service_name] = spec

    async def apply_cloudnative_postgres(self, namespace: str, spec) -> None:
        self.calls.append(("cloudnative-postgres", spec.name))
        self.workloads[spec.service_name] = spec

    async def apply_autoscaler(self, namespace: str, spec) -> None:
        self.calls.append(("autoscaler", spec.name))

    async def delete_autoscaler(self, namespace: str, name: str) -> None:
        self.calls.append(("delete-autoscaler", name))

    async def apply_cron_job(self, namespace: str, spec) -> None:
        self.calls.append(("cronjob", spec.name))

    async def delete_cron_jobs_for_workload(
        self, namespace: str, *, workload_name: str, release_id: str
    ) -> None:
        self.calls.append(("delete-cronjobs", workload_name))

    async def apply_job(self, namespace: str, spec) -> None:
        self.calls.append(("job", spec.name))

    async def wait_job_complete(self, namespace: str, spec, **_kwargs) -> bool:
        self.calls.append(("job-complete", spec.name))
        return True

    async def wait_ready(self, namespace: str, spec, **_kwargs) -> str:
        self.calls.append(("ready", spec.name))
        if spec.service_name == self.fail_service:
            raise RuntimeError(f"{spec.service_name} image pull failed")
        return f"pod-{spec.name}"

    async def wait_cloudnative_postgres_ready(self, namespace: str, spec, **_kwargs) -> str:
        self.calls.append(("cloudnative-postgres-ready", spec.name))
        if spec.service_name == self.fail_service:
            raise RuntimeError(f"{spec.service_name} image pull failed")
        return f"pod-{spec.name}-1"

    async def promote_public_service(self, namespace: str, spec) -> None:
        self.calls.append(("ingress", spec.name))
        if spec.name == self.fail_public_route_name:
            raise RuntimeError(f"ingress update failed for {spec.name}")
        self.public_routes[spec.name] = spec

    async def delete_release(self, namespace: str, release_id: str) -> None:
        self.calls.append(("cleanup", release_id))

    async def delete_stateful_member(self, namespace: str, member_name: str) -> None:
        self.calls.append(("delete-stateful", member_name))

    async def scale_release(self, namespace: str, release_id: str, *, running: bool) -> int:
        self.calls.append(("scale-up" if running else "scale-down", release_id))
        return 1

    async def wait_release_ready(self, namespace: str, release_id: str, **_kwargs) -> None:
        self.calls.append(("release-ready", release_id))

    async def close(self) -> None:
        self.closed = True


def _configure_kubernetes_import(engine, service: Service) -> None:
    """Create the same persisted graph an approved GitHub import produces."""
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "app", "managed_image": "nginx:alpine"}
        postgres = Service(
            environment_id=environment.id,
            name="postgres",
            container_port=5432,
            build_config={"compose_service": "postgres"},
        )
        redis = Service(
            environment_id=environment.id,
            name="redis",
            container_port=6379,
            build_config={"compose_service": "redis"},
        )
        session.add_all([app, postgres, redis])
        session.commit()
        session.refresh(postgres)
        session.refresh(redis)
        session.add_all(
            [
                Volume(service_id=postgres.id, mount_path="/var/lib/postgresql/data"),
                Volume(service_id=redis.id, mount_path="/data"),
            ]
        )
        imported = GitHubImport(
            installation_id=7,
            repository="acme/kubernetes-import",
            branch="main",
            compose_source="generated",
            compose_manifest=(
                "services:\n"
                "  app:\n    build: .\n    expose: ['8080']\n"
                "  postgres:\n    image: postgres:16-alpine\n    expose: ['5432']\n"
                "    environment:\n      POSTGRES_PASSWORD: rudder\n"
                "  redis:\n    image: redis:7-alpine\n    expose: ['6379']\n"
            ),
            compose_project_name="rudder-kubernetes-import",
            project_id=environment.project_id,
            app_service_id=app.id,
            postgres_service_id=postgres.id,
            redis_service_id=redis.id,
        )
        session.add(imported)
        session.commit()
        session.add_all(
            [
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=app.id,
                    compose_service="app",
                    role="web",
                    is_public=True,
                ),
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=postgres.id,
                    compose_service="postgres",
                    role="database",
                ),
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=redis.id,
                    compose_service="redis",
                    role="cache",
                ),
            ]
        )
        session.commit()


async def test_imported_kubernetes_uses_cnpg_only_for_catalog_managed_postgres(
    engine, service, settings, monkeypatch
):
    _configure_kubernetes_import(engine, service)
    with Session(engine) as session:
        postgres = session.exec(select(Service).where(Service.name == "postgres")).one()
        session.add(
            ServiceManagedCapabilities(
                service_id=postgres.id,
                database_engine="postgres",
                data_role="primary",
                source="catalog",
            )
        )
        session.commit()

    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE
    assert ("cloudnative-postgres", "postgres") in api.calls
    assert ("cloudnative-postgres-ready", "postgres") in api.calls
    assert "postgres" not in {value for name, value in api.calls if name == "workload"}


def _use_kubernetes_api(monkeypatch, *apis: FakeKubernetesApi) -> None:
    pending = list(apis)

    async def from_kubeconfig(_cls, _settings, *, kubeconfig_path: str = ""):
        assert kubeconfig_path == ""
        return pending.pop(0)

    monkeypatch.setattr(
        deploy_service.AsyncKubernetesApi,
        "from_kubeconfig",
        classmethod(from_kubeconfig),
    )


# ------------------------------------------------------------------ happy path


async def test_docker_database_service_gets_no_deployment_pinned_domain(
    engine, service, settings
):
    """A private data service is never routed, so it gets no pinned URL."""
    with Session(engine) as session:
        database = session.get(Service, service.id)
        database.kind = ServiceKind.DATABASE
        session.add(database)
        session.commit()

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        assert session.exec(
            select(Domain).where(Domain.deployment_id == outcome.deployment_id)
        ).all() == []


async def test_successful_deploy_goes_live(engine, service, settings, monkeypatch):
    notified: list[uuid.UUID] = []

    def record_pr_notification(*_args, **kwargs):
        notified.append(kwargs["deployment"].id)

    monkeypatch.setattr(deploy_service, "enqueue_ready_notification", record_pr_notification)
    agent = FakeAgent()
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        deployment = session.get(Deployment, outcome.deployment_id)
        assert deployment.became_live_at is not None
        assert deployment.image_tag.endswith(":abc123")
        release_domain = session.exec(
            select(Domain).where(Domain.deployment_id == deployment.id)
        ).one()
        assert release_domain.hostname == f"d-{deployment.id.hex[:12]}.localhost"
        assert release_domain.target_type.value == "deployment"
        instances = session.exec(select(Instance)).all()
        assert [i.status for i in instances] == [InstanceStatus.HEALTHY]
    assert notified == [outcome.deployment_id]


async def test_standard_docker_deploy_starts_every_requested_replica(engine, service, settings):
    """replica_count is desired state, not merely UI metadata."""
    with Session(engine) as session:
        persisted = session.get(Service, service.id)
        assert persisted is not None
        persisted.replica_count = 2
        session.add(persisted)
        session.commit()

    agent = FakeAgent()
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE
    assert len(agent.created) == 2
    assert len(set(agent.created)) == 2
    with Session(engine) as session:
        instances = session.exec(
            select(Instance).where(Instance.deployment_id == outcome.deployment_id)
        ).all()
        assert len(instances) == 2
        assert {instance.status for instance in instances} == {InstanceStatus.HEALTHY}
        node = session.exec(select(Node).where(Node.hostname == "test-node")).one()
        assert node.cpu_allocated == 2.0
        assert node.memory_allocated_mb == 1024


async def test_standard_docker_replica_start_failure_releases_every_reservation(
    engine, service, settings
):
    with Session(engine) as session:
        persisted = session.get(Service, service.id)
        assert persisted is not None
        persisted.replica_count = 2
        session.add(persisted)
        session.commit()

    agent = FakeAgent()
    original_create = agent.create_container
    starts = 0

    async def fail_second_replica(**kwargs) -> ContainerState:
        nonlocal starts
        starts += 1
        if starts == 2:
            raise AgentError("second replica failed")
        return await original_create(**kwargs)

    agent.create_container = fail_second_replica  # type: ignore[method-assign]
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert len(agent.created) == 1
    assert agent.removed == ["container-" + agent.created[0]]
    with Session(engine) as session:
        instances = session.exec(
            select(Instance).where(Instance.deployment_id == outcome.deployment_id)
        ).all()
        assert len(instances) == 2
        assert {instance.status for instance in instances} == {InstanceStatus.STOPPED}
        node = session.exec(select(Node).where(Node.hostname == "test-node")).one()
        assert node.cpu_allocated == 0
        assert node.memory_allocated_mb == 0


async def test_standard_docker_replica_capacity_shortfall_leaks_no_reservations(
    engine, service, settings
):
    with Session(engine) as session:
        persisted = session.get(Service, service.id)
        assert persisted is not None
        persisted.replica_count = 5
        session.add(persisted)
        session.commit()

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    with Session(engine) as session:
        assert session.exec(
            select(Instance).where(Instance.deployment_id == outcome.deployment_id)
        ).all() == []
        node = session.exec(select(Node).where(Node.hostname == "test-node")).one()
        assert node.cpu_allocated == 0
        assert node.memory_allocated_mb == 0


async def test_permanent_url_failure_does_not_promote_a_deployment(
    engine, service, settings, monkeypatch
):
    async def fail_permanent_domain(*_args, **_kwargs):
        raise ConflictError("permanent URL creation failed")

    monkeypatch.setattr(deploy_service.domains, "create_deployment_domain", fail_permanent_domain)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    with Session(engine) as session:
        deployment = session.get(Deployment, outcome.deployment_id)
        assert deployment is not None
        assert deployment.status is DeploymentStatus.FAILED
        deployment_domain = session.exec(
            select(Domain).where(Domain.deployment_id == deployment.id)
        ).first()
        assert deployment_domain is None


async def test_rollback_reuses_the_immutable_image_without_rebuilding(engine, service, settings):
    """A rollback is a new candidate run of a known-good image, not a rebuild."""
    with Session(engine) as session:
        deployment = Deployment(
            service_id=service.id,
            image_tag="registry/api:known-good",
            commit_sha="known-good",
            status=DeploymentStatus.QUEUED,
        )
        session.add(deployment)
        session.commit()
        deployment_id = deployment.id

    outcome = await _run(engine, deployment_id, FakeAgent(), settings, _failing_builder)

    assert outcome.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        deployed = session.get(Deployment, deployment_id)
        assert deployed is not None
        assert deployed.image_tag == "registry/api:known-good"


async def test_health_check_probes_health_port_not_container_port(engine, service, settings):
    """container_port routes traffic, health_check_port is probed. D1."""
    agent = FakeAgent()
    probed: list[int] = []
    original = agent.probe

    async def record(container_id, *, path, port, timeout_seconds=5.0):
        probed.append(port)
        return await original(container_id, path=path, port=port)

    agent.probe = record  # type: ignore[method-assign]
    await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert probed == [9999]
    assert agent.last_port == 8080


# ------------------------------------------------------------------ failure paths


async def test_failed_build_marks_deployment_failed_with_reason(engine, service, settings):
    agent = FakeAgent()
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _failing_builder)

    assert outcome.status is DeploymentStatus.FAILED
    with Session(engine) as session:
        failed = session.get(Deployment, outcome.deployment_id)
        assert failed.error_message == "npm install exited 1"
        assert session.exec(select(Instance)).all() == []
    assert agent.created == []


async def test_failed_deploy_leaves_previous_version_serving(engine, service, settings):
    """The core promise: a failed deploy is a no-op from the user's perspective."""
    first = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    assert first.status is DeploymentStatus.LIVE

    second = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _failing_builder)
    assert second.status is DeploymentStatus.FAILED

    with Session(engine) as session:
        live = session.get(Deployment, first.deployment_id)
        assert live.status is DeploymentStatus.LIVE
        healthy = session.exec(
            select(Instance).where(Instance.status == InstanceStatus.HEALTHY)
        ).all()
        assert len(healthy) == 1
        assert healthy[0].deployment_id == first.deployment_id


async def test_imported_compose_failure_keeps_the_previous_release_live(
    engine, service, settings
):
    """Candidate Compose projects are isolated until their app is healthy."""
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "app", "managed_image": "nginx:alpine"}
        session.add(app)
        session.add(
            GitHubImport(
                installation_id=7,
                repository="acme/shop-api",
                branch="main",
                compose_source="generated",
                compose_manifest="services:\n  app:\n    build: .\n    expose: ['8080']\n",
                compose_project_name="rudder-compose-test",
                project_id=environment.project_id,
                app_service_id=app.id,
            )
        )
        session.commit()

    first_agent = FakeAgent()
    first = await _run(engine, _queue(engine, service.id), first_agent, settings, _ok_builder)
    failed = await _run(
        engine, _queue(engine, service.id), FakeAgent(compose_fails=True), settings, _ok_builder
    )

    assert first.status is DeploymentStatus.LIVE
    assert failed.status is DeploymentStatus.FAILED
    assert first_agent.compose_projects
    with Session(engine) as session:
        assert session.get(Deployment, first.deployment_id).status is DeploymentStatus.LIVE
        healthy = session.exec(
            select(Instance).where(Instance.deployment_id == first.deployment_id)
        ).one()
        assert healthy.status is InstanceStatus.HEALTHY


async def test_imported_compose_permanent_url_failure_does_not_promote_candidate(
    engine, service, settings, monkeypatch
):
    """A permanent URL is part of promotion, not a best-effort follow-up."""
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "app", "managed_image": "nginx:alpine"}
        session.add(app)
        session.add(
            GitHubImport(
                installation_id=7,
                repository="acme/permanent-url-compose",
                branch="main",
                compose_source="generated",
                compose_manifest="services:\n  app:\n    build: .\n    expose: ['8080']\n",
                compose_project_name="rudder-permanent-url-compose",
                project_id=environment.project_id,
                app_service_id=app.id,
            )
        )
        session.commit()

    async def fail_permanent_domain(*_args, **_kwargs):
        raise ConflictError("permanent URL creation failed")

    monkeypatch.setattr(deploy_service.domains, "create_deployment_domain", fail_permanent_domain)
    agent = FakeAgent()
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert len(agent.removed) == 1
    assert agent.removed[0].endswith("-app")
    with Session(engine) as session:
        deployment = session.get(Deployment, outcome.deployment_id)
        assert deployment is not None
        assert deployment.status is DeploymentStatus.FAILED
        deployment_domain = session.exec(
            select(Domain).where(Domain.deployment_id == deployment.id)
        ).first()
        assert deployment_domain is None


async def test_imported_kubernetes_release_waits_for_every_member_before_public_promotion(
    engine, service, settings, monkeypatch
):
    """The selected runtime must drive the persisted import graph, not a side path."""
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    settings.kubernetes_local_domain = "kind.local"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE
    assert api.closed is True
    assert [name for name, _ in api.calls].count("ready") == 3
    assert [name for name, _ in api.calls].index("ingress") > max(
        index for index, (name, _) in enumerate(api.calls) if name == "ready"
    )
    app_workload = next(
        value for name, value in api.calls if name == "workload" and value.startswith("app-")
    )
    assert api.public_routes["route-app"].backend_service_name == app_workload
    assert api.workloads["postgres"].environment == {"POSTGRES_PASSWORD": "rudder"}
    with Session(engine) as session:
        instances = list(
            session.exec(
                select(Instance).where(Instance.deployment_id == outcome.deployment_id)
            ).all()
        )
        assert {instance.compose_service for instance in instances} == {"app", "postgres", "redis"}
        assert {instance.status for instance in instances} == {InstanceStatus.HEALTHY}
    from rudder_cp.logs.store import BuildLogStore

    contents = BuildLogStore(settings.build_log_dir).path_for(outcome.deployment_id).read_text()
    assert "kubernetes: applying StatefulSet for postgres" in contents
    assert "kubernetes: postgres is ready" in contents
    assert "kubernetes: promoted public route for app" in contents


async def test_imported_kubernetes_permanent_url_failure_does_not_promote_candidate(
    engine, service, settings, monkeypatch
):
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api, api)

    async def fail_permanent_domain(*_args, **_kwargs):
        raise ConflictError("permanent URL creation failed")

    monkeypatch.setattr(deploy_service.domains, "create_deployment_domain", fail_permanent_domain)
    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert not any(name == "workload" for name, _ in api.calls)
    with Session(engine) as session:
        deployment = session.get(Deployment, outcome.deployment_id)
        assert deployment is not None
        assert deployment.status is DeploymentStatus.FAILED
        deployment_domain = session.exec(
            select(Domain).where(Domain.deployment_id == deployment.id)
        ).first()
        assert deployment_domain is None


async def test_imported_kubernetes_permanent_url_routes_to_its_immutable_release(
    engine, service, settings, monkeypatch
):
    """A deployment URL must retain a concrete route to its own revision."""
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE
    app_workload = next(
        value for name, value in api.calls if name == "workload" and value.startswith("app-")
    )
    with Session(engine) as session:
        deployment = session.get(Deployment, outcome.deployment_id)
        assert deployment is not None
        domain = session.exec(select(Domain).where(Domain.deployment_id == deployment.id)).one()
    permanent_route = next(
        route for route in api.public_routes.values() if route.host == domain.hostname
    )
    assert permanent_route.backend_service_name == app_workload
    assert permanent_route.name != "route-app"


async def test_imported_kubernetes_persistence_failure_never_promotes_candidate_route(
    engine, service, settings, monkeypatch
):
    """A rejected LIVE commit must leave Kubernetes ingress on the old release."""
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    original_commit = Session.commit
    failed_live_commit = False

    def reject_candidate_live_commit(self):
        nonlocal failed_live_commit
        pending_live = any(
            isinstance(entity, Deployment) and entity.status is DeploymentStatus.LIVE
            for entity in self.identity_map.values()
        )
        if pending_live and not failed_live_commit:
            failed_live_commit = True
            raise RuntimeError("database unavailable during LIVE transition")
        return original_commit(self)

    monkeypatch.setattr(Session, "commit", reject_candidate_live_commit)
    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert failed_live_commit is True
    assert not api.public_routes
    assert ("cleanup", str(outcome.deployment_id)) in api.calls
    with Session(engine) as session:
        deployment = session.get(Deployment, outcome.deployment_id)
        assert deployment is not None
        assert deployment.status is DeploymentStatus.FAILED


async def test_imported_kubernetes_route_failure_restores_the_previous_live_release(
    engine, service, settings, monkeypatch
):
    """A partial Ingress handoff must compensate both Kubernetes and the live pointer."""
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api, api)

    first = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    prior_stable_route = api.public_routes["route-app"]

    # The stable route is applied first, then the immutable deployment route.
    # Fail the latter so the test exercises a genuinely partial promotion.
    # The exact release id is generated by queueing, so make the fake reject
    # the next immutable route rather than the existing stable ingress.
    original_promote = api.promote_public_service

    async def fail_candidate_permanent_route(namespace, spec):
        if spec.name != "route-app":
            raise RuntimeError(f"ingress update failed for {spec.name}")
        await original_promote(namespace, spec)

    api.promote_public_service = fail_candidate_permanent_route  # type: ignore[method-assign]
    failed = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert first.status is DeploymentStatus.LIVE
    assert failed.status is DeploymentStatus.FAILED
    assert (
        api.public_routes["route-app"].backend_service_name
        == prior_stable_route.backend_service_name
    )
    assert ("cleanup", str(failed.deployment_id)) in api.calls
    with Session(engine) as session:
        previous = session.get(Deployment, first.deployment_id)
        candidate = session.get(Deployment, failed.deployment_id)
        assert previous is not None and previous.status is DeploymentStatus.LIVE
        assert candidate is not None and candidate.status is DeploymentStatus.FAILED


async def test_gke_import_creates_an_accounting_projection_without_an_agent_node(
    engine, service, settings, monkeypatch
):
    """GKE owns pod placement; imported releases must not require a Phase 2 VM."""
    _configure_kubernetes_import(engine, service)
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        app.build_config = {"compose_service": "app"}
        session.add(app)
        for node in session.exec(select(Node)).all():
            session.delete(node)
        session.commit()

    settings.runtime = "kubernetes"
    settings.kubernetes_target = "gke"
    settings.kubernetes_public_domain = "apps.rudder.example"
    settings.registry = "asia-south1-docker.pkg.dev/invytt-2483d/rudder"
    api = FakeKubernetesApi()

    async def use_gke_target(_settings):
        return api

    monkeypatch.setattr(deploy_service, "load_kubernetes_client", use_gke_target)

    with Session(engine) as session:
        deployment = Deployment(
            service_id=service.id,
            image_tag=(
                "asia-south1-docker.pkg.dev/invytt-2483d/rudder/app"
                "@sha256:" + "a" * 64
            ),
            commit_sha="abc123",
            status=DeploymentStatus.QUEUED,
        )
        session.add(deployment)
        session.commit()
        deployment_id = deployment.id

    outcome = await _run(engine, deployment_id, FakeAgent(), settings, _failing_builder)

    assert outcome.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        node = session.exec(select(Node).where(Node.hostname == "gke-runtime")).one()
        assert node.reported_state == {"runtime": "kubernetes", "accounting_only": True}
        assert {
            instance.node_id
            for instance in session.exec(
                select(Instance).where(Instance.deployment_id == outcome.deployment_id)
            )
        } == {node.id}


async def test_imported_kubernetes_release_uses_its_persisted_public_domain(
    engine, service, settings, monkeypatch
):
    _configure_kubernetes_import(engine, service)
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        session.add(
            Domain(
                hostname="api.production.localhost",
                environment_id=app.environment_id,
                service_id=app.id,
                is_system=True,
            )
        )
        session.commit()

    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE
    assert api.public_routes["route-app"].host == "api.production.localhost"


async def test_imported_kubernetes_failure_keeps_previous_live_route_unchanged(
    engine, service, settings, monkeypatch
):
    """A failed candidate may be cleaned up, but cannot alter the live route."""
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    first_api = FakeKubernetesApi()
    failed_api = FakeKubernetesApi(fail_service="postgres")
    _use_kubernetes_api(monkeypatch, first_api, failed_api)

    first = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    previous_route = dict(first_api.public_routes)
    failed = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert first.status is DeploymentStatus.LIVE
    assert failed.status is DeploymentStatus.FAILED
    assert failed_api.public_routes == {}, "candidate must not promote a partial route"
    assert previous_route == first_api.public_routes
    assert any(name == "cleanup" for name, _ in failed_api.calls)
    with Session(engine) as session:
        prior = session.get(Deployment, first.deployment_id)
        assert prior is not None
        assert prior.status is DeploymentStatus.LIVE


async def test_imported_kubernetes_release_retains_superseded_stateless_candidate(
    engine, service, settings, monkeypatch
):
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    first_api = FakeKubernetesApi()
    second_api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, first_api, second_api)

    first = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    second = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert first.status is DeploymentStatus.LIVE
    assert second.status is DeploymentStatus.LIVE
    # Every immutable deployment owns a d- host whose Ingress points at this
    # release. Deleting the old candidate would turn that still-displayed URL
    # into a dead route.
    assert ("cleanup", str(first.deployment_id)) not in second_api.calls
    # It is kept as a rollback target, but stopped so it holds no quota, and
    # only after the new release's route was promoted.
    assert ("scale-down", str(first.deployment_id)) in second_api.calls
    assert second_api.calls.index(("ingress", "route-app")) < second_api.calls.index(
        ("scale-down", str(first.deployment_id))
    )
    with Session(engine) as session:
        assert session.get(Deployment, first.deployment_id).status is DeploymentStatus.SUPERSEDED
        assert {
            instance.status
            for instance in session.exec(
                select(Instance).where(Instance.deployment_id == first.deployment_id)
            ).all()
        } == {InstanceStatus.STOPPED}


async def test_imported_kubernetes_restore_reuses_the_recorded_image_without_a_builder(
    engine, service, settings, monkeypatch
):
    _configure_kubernetes_import(engine, service)
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)
    with Session(engine) as session:
        rollback = Deployment(
            service_id=service.id,
            image_tag="registry/acme/api@sha256:known-good",
            commit_sha="known-good",
            status=DeploymentStatus.QUEUED,
        )
        session.add(rollback)
        session.commit()
        rollback_id = rollback.id

    outcome = await _run(engine, rollback_id, FakeAgent(), settings, _failing_builder)

    assert outcome.status is DeploymentStatus.LIVE
    assert any(
        name == "workload" and value.startswith("app-") for name, value in api.calls
    )


def _configure_repository_compose_import(
    engine,
    service: Service,
    db_compose: str,
    *,
    recorded_mount_path: str | None = None,
    db_container_port: int = 5432,
    db_role: str = "database",
) -> None:
    """Persist a repository-Compose import: ``web`` plus a private ``db`` child.

    Repository Compose children get no ``Volume`` row at import time, which is
    exactly the graph a Kind import of ``db: image: postgres:16`` produced.
    """
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "web", "managed_image": "nginx:alpine"}
        db = Service(
            environment_id=environment.id,
            name="db",
            container_port=db_container_port,
            build_config={"compose_service": "db", "compose_role": db_role},
        )
        session.add_all([app, db])
        session.commit()
        session.refresh(db)
        if recorded_mount_path is not None:
            session.add(Volume(service_id=db.id, mount_path=recorded_mount_path))
        imported = GitHubImport(
            installation_id=7,
            repository="acme/compose-only",
            branch="main",
            compose_source="repository",
            compose_manifest=(
                "services:\n  web:\n    build: .\n    expose: ['8080']\n" + db_compose
            ),
            compose_project_name="rudder-compose-only",
            project_id=environment.project_id,
            app_service_id=app.id,
        )
        session.add(imported)
        session.commit()
        session.add_all(
            [
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=app.id,
                    compose_service="web",
                    role="web",
                    is_public=True,
                ),
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=db.id,
                    compose_service="db",
                    role=db_role,
                ),
            ]
        )
        session.commit()


@pytest.mark.parametrize(
    ("db_compose", "recorded_mount_path", "expected_mount_path"),
    [
        # A bare official image falls back to its documented data directory.
        ("  db:\n    image: postgres:16\n", None, "/var/lib/postgresql/data"),
        # A declared named volume (short syntax, with mode) wins over the image.
        (
            "  db:\n    image: postgres:16\n    volumes: ['pgdata:/srv/pg:rw']\n",
            None,
            "/srv/pg",
        ),
        # Long syntax names the target explicitly.
        (
            "  db:\n    image: postgres:16\n    volumes:\n"
            "      - {type: volume, source: pgdata, target: /srv/long}\n",
            None,
            "/srv/long",
        ),
        # An unrecognised image is fine once it declares a named volume.
        (
            "  db:\n    image: ghcr.io/acme/custom-db:2\n    volumes: ['dbdata:/state']\n",
            None,
            "/state",
        ),
        # A recorded Volume row stays authoritative.
        (
            "  db:\n    image: postgres:16\n    volumes: ['pgdata:/srv/pg']\n",
            "/recorded",
            "/recorded",
        ),
    ],
    ids=["well-known-image", "named-short", "named-long", "custom-image-named", "volume-row"],
)
async def test_imported_kubernetes_mounts_repository_compose_stateful_data(
    engine,
    service,
    settings,
    monkeypatch,
    db_compose: str,
    recorded_mount_path: str | None,
    expected_mount_path: str,
):
    _configure_repository_compose_import(
        engine, service, db_compose, recorded_mount_path=recorded_mount_path
    )
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    assert api.workloads["db"].stateful is True
    assert api.workloads["db"].volume_mount_path == expected_mount_path
    assert api.workloads["web"].stateful is False


async def test_imported_kubernetes_failed_first_release_removes_its_new_statefulset(
    engine, service, settings, monkeypatch
):
    """Live regression: a never-ready ``db`` StatefulSet stayed in the namespace."""
    _configure_repository_compose_import(engine, service, "  db:\n    image: postgres:16\n")
    settings.runtime = "kubernetes"
    failed_api = FakeKubernetesApi(fail_service="db")
    _use_kubernetes_api(monkeypatch, failed_api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert ("delete-stateful", "db") in failed_api.calls
    with Session(engine) as session:
        # A failed release keeps no pinned URL either.
        assert session.exec(
            select(Domain).where(Domain.deployment_id == outcome.deployment_id)
        ).all() == []


async def test_imported_kubernetes_failed_later_release_keeps_its_statefulset(
    engine, service, settings, monkeypatch
):
    _configure_repository_compose_import(engine, service, "  db:\n    image: postgres:16\n")
    settings.runtime = "kubernetes"
    failed_api = FakeKubernetesApi(fail_service="web")
    _use_kubernetes_api(monkeypatch, FakeKubernetesApi(), failed_api)

    live = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    failed = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert live.status is DeploymentStatus.LIVE
    assert failed.status is DeploymentStatus.FAILED
    assert not any(name == "delete-stateful" for name, _ in failed_api.calls)


async def test_imported_kubernetes_private_application_gets_no_pinned_domain(
    engine, service, settings, monkeypatch
):
    _configure_kubernetes_import(engine, service)
    with Session(engine) as session:
        mapping = session.exec(
            select(GitHubImportService).where(GitHubImportService.service_id == service.id)
        ).one()
        mapping.is_public = False
        session.add(mapping)
        session.commit()
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    assert api.public_routes == {}
    with Session(engine) as session:
        assert session.exec(
            select(Domain).where(Domain.deployment_id == outcome.deployment_id)
        ).all() == []


async def test_imported_kubernetes_refuses_unknown_stateful_image_without_a_volume(
    engine, service, settings, monkeypatch
):
    _configure_repository_compose_import(
        engine, service, "  db:\n    image: ghcr.io/acme/custom-db:2\n"
    )
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert outcome.detail is not None
    assert outcome.detail.startswith("Could not apply Kubernetes release. Stateful service db ")
    assert "Declare a named volume for its data in the Compose file" in outcome.detail
    assert not any(name == "workload" for name, _ in api.calls)


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("postgres:16", "/var/lib/postgresql/data"),
        ("docker.io/library/postgres:16-alpine", "/var/lib/postgresql/data"),
        ("postgres@sha256:abc", "/var/lib/postgresql/data"),
        ("redis:7", "/data"),
        ("valkey/valkey:8", "/data"),
        ("mysql:8", "/var/lib/mysql"),
        ("localhost:5000/mariadb:11", "/var/lib/mysql"),
        ("mongo:8", "/data/db"),
        ("bitnami/postgresql:16", None),
    ],
)
def test_well_known_data_directory_matches_the_image_repository(
    image: str, expected: str | None
) -> None:
    if expected is None:
        with pytest.raises(ValueError, match="Declare a named volume"):
            deploy_service._kubernetes_data_mount_path(
                "db", {}, image=image, recorded_mount_path=None
            )
        return
    assert (
        deploy_service._kubernetes_data_mount_path("db", {}, image=image, recorded_mount_path=None)
        == expected
    )


@pytest.mark.parametrize(
    ("db_compose", "db_container_port", "db_role", "expected_port"),
    [
        # The live Kind failure: ``db: image: postgres:16`` declares no port,
        # so import stored the 8080 fallback.  Postgres listens on 5432.
        (
            "  db:\n    image: postgres:16\n    environment:\n"
            "      POSTGRES_USER: app\n      POSTGRES_PASSWORD: app\n",
            8080,
            "database",
            5432,
        ),
        ("  db:\n    image: redis:7-alpine\n", 8080, "cache", 6379),
        ("  db:\n    image: docker.io/library/mysql:8\n", 8080, "database", 3306),
        ("  db:\n    image: mongo:8\n", 8080, "database", 27017),
        # A port the user chose in the service settings stays authoritative.
        ("  db:\n    image: postgres:16\n", 6543, "database", 6543),
        # A Compose-declared port was recorded at import; 8080 is honoured
        # when the Compose service itself declares a port.
        ("  db:\n    image: postgres:16\n    expose: ['8080']\n", 8080, "database", 8080),
        ("  db:\n    image: postgres:16\n    expose: ['5433']\n", 5433, "database", 5433),
        # A private worker that declares no port and runs no recognised image
        # listens on nothing: no Service and no readiness probe.
        ("  db:\n    image: ghcr.io/acme/worker:1\n", 8080, "worker", None),
        # ``container_port`` 0 is "listens on nothing" (the verify-kind
        # worker).  A Service on port 0 is invalid; Kubernetes refused the
        # whole release with 422 before this was handled.
        ("  db:\n    image: busybox:1.36\n", 0, "worker", None),
    ],
    ids=[
        "postgres-fallback",
        "redis-fallback",
        "mysql-fallback",
        "mongo-fallback",
        "user-set-port",
        "declared-8080",
        "declared-port",
        "portless-worker",
        "port-zero-worker",
    ],
)
async def test_imported_kubernetes_resolves_repository_compose_member_ports(
    engine,
    service,
    settings,
    monkeypatch,
    db_compose: str,
    db_container_port: int,
    db_role: str,
    expected_port: int | None,
):
    _configure_repository_compose_import(
        engine,
        service,
        db_compose,
        db_container_port=db_container_port,
        db_role=db_role,
    )
    settings.runtime = "kubernetes"
    api = FakeKubernetesApi()
    _use_kubernetes_api(monkeypatch, api)

    outcome = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    db = api.workloads["db"]
    assert db.port == expected_port
    # The Kubernetes Service (and the readiness probe the runtime derives from
    # the same port) exists only for a member that listens on something.
    assert (("service", db.name) in api.calls) is (expected_port is not None)
    assert api.workloads["web"].port == 8080


@pytest.mark.parametrize(
    ("raw", "image", "recorded", "routed", "expected"),
    [
        ({}, "postgres:16", 8080, False, 5432),
        ({}, "valkey/valkey:8", 8080, False, 6379),
        ({}, "mariadb:11", 8080, False, 3306),
        ({}, "bitnami/postgresql:16", 8080, False, None),
        ({}, "ghcr.io/acme/web:1", 8080, True, 8080),
        ({"expose": ["9000"]}, "ghcr.io/acme/web:1", 8080, True, 8080),
        ({"expose": ["9000"]}, "ghcr.io/acme/web:1", 3000, True, 3000),
        ({}, "postgres:16", 5433, False, 5433),
        # 0 is "listens on nothing" (a worker): never a Service on port 0.
        ({}, "busybox:1.36", 0, False, None),
        ({"expose": ["9000"]}, "busybox:1.36", 0, False, 9000),
    ],
)
def test_kubernetes_member_port_precedence(
    raw: dict[object, object], image: str, recorded: int, routed: bool, expected: int | None
) -> None:
    assert (
        deploy_service._kubernetes_member_port(
            raw, image=image, recorded_port=recorded, routed=routed
        )
        == expected
    )


def test_named_volume_target_ignores_entries_without_a_named_source() -> None:
    volumes = [
        {"type": "tmpfs", "target": "/tmp"},
        "anonymous",
        {"type": "volume", "source": "cache", "target": "/cache"},
        "later:/later",
    ]
    assert deploy_service._compose_named_volume_target(volumes) == "/cache"
    assert deploy_service._compose_named_volume_target(None) is None


async def test_imported_compose_start_failure_releases_its_node_reservation(
    engine, service, settings
):
    """A failed remote Compose start must not leave the node artificially full."""
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "app", "managed_image": "nginx:alpine"}
        session.add(app)
        session.add(
            GitHubImport(
                installation_id=7,
                repository="acme/reservation-test",
                branch="main",
                compose_source="generated",
                compose_manifest="services:\n  app:\n    image: nginx:alpine\n",
                compose_project_name="rudder-reservation-test",
                project_id=environment.project_id,
                app_service_id=app.id,
            )
        )
        session.commit()

    outcome = await _run(
        engine, _queue(engine, service.id), FakeAgent(compose_fails=True), settings, _ok_builder
    )

    assert outcome.status is DeploymentStatus.FAILED
    with Session(engine) as session:
        node = session.exec(select(Node)).one()
        assert node.cpu_allocated == 0
        assert node.memory_allocated_mb == 0


async def test_imported_compose_redeployment_keeps_capacity_for_restore_targets(
    engine, service, settings
):
    """Both immutable Compose releases remain scheduled for instant restore."""
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "app", "managed_image": "nginx:alpine"}
        session.add(app)
        session.add(
            GitHubImport(
                installation_id=7,
                repository="acme/capacity-test",
                branch="main",
                compose_source="generated",
                compose_manifest="services:\n  app:\n    build: .\n    expose: ['8080']\n",
                compose_project_name="rudder-capacity-test",
                project_id=environment.project_id,
                app_service_id=app.id,
            )
        )
        session.commit()

    first = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    second = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    assert first.status is DeploymentStatus.LIVE
    assert second.status is DeploymentStatus.LIVE

    with Session(engine) as session:
        node = session.exec(select(Node)).one()
        assert node.cpu_allocated == 2.0
        assert node.memory_allocated_mb == 1024


async def test_imported_compose_records_every_graph_container_after_release_is_live(
    engine, service, settings
):
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "app", "managed_image": "nginx:alpine"}
        grafana = Service(
            environment_id=environment.id,
            name="grafana",
            container_port=3000,
            build_config={"compose_service": "grafana", "managed_by_service_id": str(app.id)},
        )
        session.add(grafana)
        session.add(app)
        session.commit()
        imported = GitHubImport(
            installation_id=7,
            repository="acme/observed-api",
            branch="main",
            compose_source="generated",
            compose_manifest=(
                "services:\n  app:\n    build: .\n    expose: ['8080']\n"
                "  grafana:\n    image: grafana/grafana\n    expose: ['3000']\n"
            ),
            compose_project_name="rudder-observed-test",
            project_id=environment.project_id,
            app_service_id=app.id,
        )
        session.add(imported)
        session.commit()
        session.add_all(
            [
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=app.id,
                    compose_service="app",
                    role="web",
                    is_public=True,
                ),
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=grafana.id,
                    compose_service="grafana",
                    role="observability",
                    is_public=True,
                ),
            ]
        )
        session.commit()

    outcome = await _run(
        engine,
        _queue(engine, service.id),
        FakeAgent(compose_services=("app", "grafana")),
        settings,
        _ok_builder,
    )

    assert outcome.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        graph = list(session.exec(select(GitHubImportService)).all())
        assert all(entry.container_id for entry in graph)
        assert {
            entry.compose_service: (entry.container_id or "").rsplit("-", 1)[-1]
            for entry in graph
        } == {"app": "app", "grafana": "grafana"}
        instances = list(
            session.exec(
                select(Instance).where(Instance.deployment_id == outcome.deployment_id)
            ).all()
        )
        assert len(instances) == 2
        assert {instance.status for instance in instances} == {InstanceStatus.HEALTHY}


async def test_unhealthy_container_is_removed_and_deploy_fails(engine, service, settings):
    agent = FakeAgent(healthy=False)
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert "did not pass" in (outcome.detail or "")
    assert agent.removed == ["container-" + agent.created[0]]


async def test_container_dying_between_health_check_and_shift_fails_the_deploy(
    engine, service, settings
):
    """The race the phase doc names: 200, then dead, then the traffic shift."""
    agent = FakeAgent(healthy=True, alive_after_health=False)
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    with Session(engine) as session:
        assert session.exec(select(Instance)).first().status is InstanceStatus.STOPPED


async def test_agent_failure_is_a_readable_error_not_a_traceback(engine, service, settings):
    agent = FakeAgent()

    async def boom(**_kw):
        raise AgentError("422: image_pull_failed")

    agent.create_container = boom  # type: ignore[method-assign]
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert outcome.status is DeploymentStatus.FAILED
    assert "image_pull_failed" in (outcome.detail or "")
    with Session(engine) as session:
        instance = session.exec(select(Instance)).one()
        node = session.exec(select(Node)).one()
        assert instance.status is InstanceStatus.STOPPED
        assert instance.container_id is None
        assert node.cpu_allocated == 0
        assert node.memory_allocated_mb == 0


# ------------------------------------------------------------------ rolling deploy


async def test_second_deploy_keeps_the_first_as_an_immutable_restore_target(
    engine, service, settings
):
    first = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)
    agent = FakeAgent()
    second = await _run(engine, _queue(engine, service.id), agent, settings, _ok_builder)

    assert second.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        instances = {i.deployment_id: i for i in session.exec(select(Instance)).all()}
        assert instances[first.deployment_id].status is InstanceStatus.HEALTHY
        assert instances[first.deployment_id].stopped_at is None
        assert instances[second.deployment_id].status is InstanceStatus.HEALTHY
        # Exactly one Deployment is `live` afterwards.
        assert session.get(Deployment, first.deployment_id).status is DeploymentStatus.SUPERSEDED
    assert agent.removed == []


# ------------------------------------------------------------------ D14: concurrency


async def test_concurrent_deploys_produce_one_live_release_and_keep_restore_targets(
    engine, service, settings
):
    """Two deploys launched together. D11/D14.

    The lock is try-acquire, so the loser stays queued rather than blocking a
    worker. Running the loser again afterwards is what a real worker tick does.
    """
    builder = SlowBuilder(delay=0.05)
    agent_a, agent_b = FakeAgent(), FakeAgent()
    first, second = _queue(engine, service.id), _queue(engine, service.id)

    outcomes = await asyncio.gather(
        _run(engine, first, agent_a, settings, builder),
        _run(engine, second, agent_b, settings, builder),
    )
    statuses = [o.status for o in outcomes]

    assert statuses.count(DeploymentStatus.LIVE) == 1
    assert statuses.count(DeploymentStatus.QUEUED) == 1
    # The loser never built. That is the point of the lock: no two builds race.
    assert builder.started == 1

    loser_id = next(o.deployment_id for o in outcomes if o.status is DeploymentStatus.QUEUED)
    winner_id = next(o.deployment_id for o in outcomes if o.status is DeploymentStatus.LIVE)

    retry = await _run(engine, loser_id, FakeAgent(), settings, builder)
    assert retry.status is DeploymentStatus.LIVE

    with Session(engine) as session:
        healthy = session.exec(
            select(Instance).where(Instance.status == InstanceStatus.HEALTHY)
        ).all()
        assert len(healthy) == 2, "both successful releases remain restore targets"
        assert {instance.deployment_id for instance in healthy} == {winner_id, loser_id}
        # The newer push wins in the end, and exactly one Deployment receives traffic.
        assert session.get(Deployment, winner_id).status is DeploymentStatus.SUPERSEDED
        live = session.exec(
            select(Deployment).where(Deployment.status == DeploymentStatus.LIVE)
        ).all()
        assert [d.id for d in live] == [loser_id]


async def test_a_newer_queued_deploy_is_never_superseded_by_an_older_one(engine, service, settings):
    """The newest push must win. Superseding by "not me" instead of "older than
    me" would silently drop it and leave stale code live."""
    older = _queue(engine, service.id)
    newer = _queue(engine, service.id)

    await _run(engine, older, FakeAgent(), settings, _ok_builder)

    with Session(engine) as session:
        assert session.get(Deployment, newer).status is DeploymentStatus.QUEUED

    outcome = await _run(engine, newer, FakeAgent(), settings, _ok_builder)
    assert outcome.status is DeploymentStatus.LIVE


async def test_older_in_flight_deployments_are_superseded(engine, service, settings):
    stale = _queue(engine, service.id)
    with Session(engine) as session:
        deployment = session.get(Deployment, stale)
        deployment.status = DeploymentStatus.BUILDING
        deployment.created_at = datetime.now(UTC)
        session.add(deployment)
        session.commit()

    current = await _run(engine, _queue(engine, service.id), FakeAgent(), settings, _ok_builder)

    assert current.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        assert session.get(Deployment, stale).status is DeploymentStatus.SUPERSEDED


async def test_a_non_queued_deployment_is_not_run_twice(engine, service, settings):
    deployment_id = _queue(engine, service.id)
    await _run(engine, deployment_id, FakeAgent(), settings, _ok_builder)

    builder = SlowBuilder()
    again = await _run(engine, deployment_id, FakeAgent(), settings, builder)

    assert again.detail == "not queued"
    assert builder.started == 0


async def test_interrupted_deploying_release_resumes_from_its_built_image(
    engine, service, settings
):
    """A control-plane restart must not strand a running candidate forever.

    The image has already been pushed when the interruption occurs. Recovery
    must reuse that immutable artifact, finish the normal health/traffic path,
    and never invoke the source builder a second time.
    """
    with Session(engine) as session:
        deployment = Deployment(
            service_id=service.id,
            image_tag="registry/api:already-built",
            status=DeploymentStatus.DEPLOYING,
        )
        session.add(deployment)
        session.commit()
        deployment_id = deployment.id

    async def should_not_build(*_args, **_kwargs):
        raise AssertionError("an interrupted release must reuse its built image")

    outcome = await _run(engine, deployment_id, FakeAgent(), settings, should_not_build)

    assert outcome.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        assert session.get(Deployment, deployment_id).status is DeploymentStatus.LIVE


async def test_interrupted_compose_release_adopts_its_running_candidate(
    engine, service, settings
):
    """Recovery must not require a fresh scheduler heartbeat after compose up.

    A control-plane restart may occur in the gap between the agent starting a
    Compose project and the control plane recording its Instance rows.  The
    node may still look stale at that instant, but the project itself is the
    source of truth and must be adopted rather than failed for capacity.
    """
    with Session(engine) as session:
        app = session.get(Service, service.id)
        assert app is not None
        environment = session.get(Environment, app.environment_id)
        assert environment is not None
        app.build_config = {"compose_service": "app", "managed_image": "nginx:alpine"}
        session.add(app)
        session.add(
            GitHubImport(
                installation_id=7,
                repository="acme/recoverable-compose",
                branch="main",
                compose_source="generated",
                compose_manifest="services:\n  app:\n    build: .\n    expose: ['8080']\n",
                compose_project_name="rudder-recoverable-compose",
                project_id=environment.project_id,
                app_service_id=app.id,
            )
        )
        deployment = Deployment(
            service_id=app.id,
            image_tag="registry/app:already-built",
            status=DeploymentStatus.DEPLOYING,
        )
        session.add(deployment)
        session.commit()
        deployment_id = deployment.id

    agent = FakeAgent()

    async def should_not_build(*_args, **_kwargs):
        raise AssertionError("an interrupted Compose release must reuse its image")

    outcome = await _run(engine, deployment_id, agent, settings, should_not_build)

    assert outcome.status is DeploymentStatus.LIVE
    assert agent.compose_projects == [], "existing candidate must not be started twice"
    with Session(engine) as session:
        assert session.get(Deployment, deployment_id).status is DeploymentStatus.LIVE


async def test_worker_recovers_only_the_newest_interrupted_release(engine, service, settings):
    """A restart must not revive stale work behind the interrupted release."""
    from rudder_cp.logs.store import BuildLogStore
    from rudder_cp.services.worker import recover_interrupted_deployments

    with Session(engine) as session:
        stale = Deployment(
            service_id=service.id,
            status=DeploymentStatus.BUILDING,
            created_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        current = Deployment(
            service_id=service.id,
            image_tag="registry/api:already-built",
            status=DeploymentStatus.DEPLOYING,
        )
        session.add_all([stale, current])
        session.commit()
        stale_id, current_id = stale.id, current.id

    recovered = await recover_interrupted_deployments(
        engine=engine,
        settings=settings,
        store=BuildLogStore(settings.build_log_dir),
        agent=FakeAgent(),  # type: ignore[arg-type]
    )

    assert recovered == 1
    with Session(engine) as session:
        assert session.get(Deployment, stale_id).status is DeploymentStatus.FAILED
        assert session.get(Deployment, current_id).status is DeploymentStatus.LIVE


async def test_managed_addon_uses_an_image_volume_alias_and_tcp_readiness(
    engine, service, settings
):
    """Managed infrastructure bypasses BuildKit but stays private and durable."""
    with Session(engine) as session:
        managed = session.get(Service, service.id)
        assert managed is not None
        managed.name = "redis"
        managed.source_repo = None
        managed.container_port = 6379
        managed.health_check_port = 6379
        managed.build_config = {
            "managed_image": "redis:7-alpine",
            "command": ["redis-server", "--requirepass", "secret"],
        }
        session.add(managed)
        session.flush()
        session.add(Volume(service_id=managed.id, mount_path="/data"))
        session.commit()

    async def should_not_build(*_args, **_kwargs):
        raise AssertionError("managed images must not go through BuildKit")

    agent = FakeAgent()
    outcome = await _run(engine, _queue(engine, service.id), agent, settings, should_not_build)

    assert outcome.status is DeploymentStatus.LIVE
    assert agent.last_image == "redis:7-alpine"
    assert agent.last_protocol == "tcp"
    assert agent.last_create_kwargs["network_aliases"] == ["redis"]
    assert list(agent.last_create_kwargs["volumes"].values()) == [
        {"bind": "/data", "mode": "rw"}
    ]
    assert agent.last_create_kwargs["command"] == ["redis-server", "--requirepass", "secret"]


async def test_managed_addon_has_a_completed_lifecycle_log(engine, service, settings):
    with Session(engine) as session:
        managed = session.get(Service, service.id)
        assert managed is not None
        managed.name = "postgres"
        managed.source_repo = None
        managed.container_port = 5432
        managed.health_check_port = 5432
        managed.build_config = {"managed_image": "postgres:16-alpine"}
        session.add(managed)
        session.commit()

    from rudder_cp.logs.store import BuildLogStore

    store = BuildLogStore(settings.build_log_dir)
    outcome = await _run(
        engine,
        _queue(engine, service.id),
        FakeAgent(),
        settings,
        builder=lambda *_args: (_ for _ in ()).throw(AssertionError("must not build")),
        store=store,
    )

    assert outcome.status is DeploymentStatus.LIVE
    contents = store.path_for(outcome.deployment_id).read_text()
    assert "using managed image postgres:16-alpine" in contents
    assert "starting private service postgres" in contents
    assert "deployment is live" in contents

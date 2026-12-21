"""Directly created services on the Kubernetes runtime.

A repository service, a Docker-image service (``build_config.managed_image``)
or a Postgres/Redis/MySQL template is released as a one-member Kubernetes
release in its environment namespace, using the same member model, guardrails,
readiness gate, Ingress promotion and CloudNativePG mapping as an imported
graph. These tests drive ``run_deployment`` end to end against a recording
Kubernetes API and an agent that fails the test if it is touched at all.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings, get_settings
from rudder_cp.logs.store import BuildLogStore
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
    NodeStatus,
    OperationKind,
    OperationStatus,
    Project,
    Service,
    ServiceKind,
    ServiceOperation,
    ServiceOperationsState,
    User,
    Volume,
)
from rudder_cp.runtime.kubernetes import (
    CloudNativePostgresSpec,
    KubernetesRuntime,
    RuntimeSettings,
    ServiceSpec,
    WorkloadSpec,
)
from rudder_cp.runtime.models import ComposeService, KubernetesRelease
from rudder_cp.schemas.service import ServiceCreate
from rudder_cp.services import (
    data_operations,
    kubernetes_releases,
    locks,
    operation_capabilities,
    operation_dispatch,
    release_retention,
    rollbacks,
    variables,
)
from rudder_cp.services import deploy as deploy_service
from rudder_cp.services import services as service_ops
from rudder_cp.services.builder import BuildResult
from rudder_cp.services.deploy import run_deployment
from rudder_cp.services.imports import provision_database_template
from rudder_cp.services.nodes import fleet_view


class AgentMustNotBeCalled:
    """Any use of the Docker node agent on the Kubernetes runtime is a bug."""

    def __getattr__(self, name: str):
        raise AssertionError(f"the Docker node agent was used on Kubernetes: {name}")


class RecordingKubernetesApi:
    """Records every rendered object, keyed by kind, without a cluster."""

    def __init__(self, *, fail_ready: str | None = None, fail_route: str | None = None):
        self.fail_ready = fail_ready
        self.fail_route = fail_route
        self.calls: list[tuple[str, str]] = []
        self.services: dict[str, ServiceSpec] = {}
        self.workloads: dict[str, WorkloadSpec] = {}
        self.postgres: dict[str, CloudNativePostgresSpec] = {}
        self.routes: dict[str, object] = {}
        self.namespaces: list[str] = []
        self.deleted_members: list[tuple[str, str]] = []
        # workload name -> ready Pod UID that wait_release_ready reports.
        self.restarted_pod_uids: dict[str, str] = {}
        self.closed = 0

    async def ensure_namespace(self, namespace, labels):
        self.namespaces.append(namespace)
        self.calls.append(("namespace", namespace))

    async def ensure_guardrails(self, namespace, labels):
        self.calls.append(("guardrails", namespace))

    async def ensure_workload_service_account(self, namespace, *, name, labels):
        self.calls.append(("service-account", name))

    async def apply_service(self, namespace, spec):
        self.calls.append(("service", spec.name))
        self.services[spec.name] = spec

    async def apply_workload(self, namespace, spec):
        self.calls.append(("workload", spec.name))
        self.workloads[spec.name] = spec

    async def apply_cloudnative_postgres(self, namespace, spec):
        self.calls.append(("cloudnative-postgres", spec.name))
        self.postgres[spec.name] = spec

    async def apply_cloudnative_postgres_scheduled_backup(self, namespace, spec):
        self.calls.append(("scheduled-backup", spec.name))

    async def apply_cloudnative_postgres_backup(self, namespace, spec):
        self.calls.append(("backup", spec.name))

    async def wait_cloudnative_postgres_backup(self, namespace, spec, **_kwargs):
        return True

    async def apply_autoscaler(self, namespace, spec):
        self.calls.append(("autoscaler", spec.name))

    async def delete_autoscaler(self, namespace, name):
        self.calls.append(("delete-autoscaler", name))

    async def apply_disruption_budget(self, namespace, spec):
        self.calls.append(("pdb", spec.name))

    async def delete_cron_jobs_for_workload(self, namespace, *, workload_name, release_id):
        self.calls.append(("delete-cronjobs", workload_name))

    async def wait_ready(self, namespace, spec, **_kwargs):
        self.calls.append(("ready", spec.name))
        if spec.service_name == self.fail_ready:
            raise RuntimeError(f"{spec.service_name} never became ready")
        return f"pod-{spec.name}"

    async def wait_cloudnative_postgres_ready(self, namespace, spec, **_kwargs):
        self.calls.append(("postgres-ready", spec.name))
        return f"pod-{spec.name}-1"

    async def promote_public_service(self, namespace, spec):
        self.calls.append(("ingress", spec.name))
        if spec.name == self.fail_route:
            raise RuntimeError(f"ingress update failed for {spec.name}")
        self.routes[spec.name] = spec

    async def delete_release(self, namespace, release_id):
        self.calls.append(("cleanup", release_id))

    async def delete_service_resources(self, namespace, member_name):
        self.deleted_members.append((namespace, member_name))

    async def delete_stateful_member(self, namespace, member_name):
        self.calls.append(("delete-stateful", member_name))

    async def scale_release(self, namespace, release_id, *, running):
        self.calls.append(("scale-up" if running else "scale-down", release_id))
        return 1

    async def wait_release_ready(self, namespace, release_id, **_kwargs):
        self.calls.append(("release-ready", release_id))
        return dict(self.restarted_pod_uids)

    async def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def _clean_locks():
    locks._reset_fallback_locks()
    yield
    locks._reset_fallback_locks()


@pytest.fixture
def engine(tmp_path, monkeypatch) -> Iterator[object]:
    monkeypatch.setenv("RUDDER_SECRET_KEYS", Fernet.generate_key().decode())
    get_settings.cache_clear()
    engine = create_engine(f"sqlite:///{tmp_path / 'standalone.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Node(
                hostname="kind-anchor",
                ip_address="127.0.0.1",
                status=NodeStatus.HEALTHY,
                cpu_total=4.0,
                memory_total_mb=8192,
            )
        )
        session.commit()
    yield engine
    SQLModel.metadata.drop_all(engine)
    get_settings.cache_clear()


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        secret_keys="",
        runtime="kubernetes",
        build_log_dir=str(tmp_path / "logs"),
        traefik_dynamic_dir=str(tmp_path / "dynamic"),
        # Tests that exercise the drain window set it and record the sleep.
        drain_seconds=0,
    )


@pytest.fixture
def environment_id(engine) -> uuid.UUID:
    with Session(engine) as session:
        user = User(email="owner@example.test", password_hash="x")
        session.add(user)
        session.commit()
        project = Project(name="standalone", owner_id=user.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name="production", is_production=True)
        session.add(environment)
        session.commit()
        return environment.id


def _use_api(monkeypatch, *apis: RecordingKubernetesApi) -> None:
    pending = list(apis)

    async def from_kubeconfig(_cls, _settings, *, kubeconfig_path: str = ""):
        return pending.pop(0)

    monkeypatch.setattr(
        deploy_service.AsyncKubernetesApi, "from_kubeconfig", classmethod(from_kubeconfig)
    )


async def _create(engine, environment_id, **fields) -> uuid.UUID:
    with Session(engine) as session:
        service = await service_ops.create_service(
            session, environment_id, ServiceCreate(**fields)
        )
        return service.id


def _template(engine, environment_id, template: str) -> uuid.UUID:
    with Session(engine) as session:
        return provision_database_template(session, environment_id, template).id


def _queue(engine, service_id, image_tag: str | None = None) -> uuid.UUID:
    with Session(engine) as session:
        deployment = Deployment(
            service_id=service_id, status=DeploymentStatus.QUEUED, image_tag=image_tag
        )
        session.add(deployment)
        session.commit()
        return deployment.id


async def _builder(request, store, settings) -> BuildResult:
    return BuildResult(
        image_tag=f"kind-registry:5000/{request.service_id}:abc123", commit_sha="abc"
    )


async def _builder_must_not_run(*_args, **_kwargs):
    raise AssertionError("a managed or recorded image must never be rebuilt")


async def _deploy(engine, deployment_id, settings, builder=_builder_must_not_run):
    with Session(engine) as session:
        return await run_deployment(
            deployment_id,
            session=session,
            engine=engine,
            agent=AgentMustNotBeCalled(),  # type: ignore[arg-type]
            store=BuildLogStore(settings.build_log_dir),
            settings=settings,
            builder=builder,
        )


def _short(deployment_id: uuid.UUID) -> str:
    return str(deployment_id)[:8]


# --------------------------------------------------------------- image service


async def test_docker_image_service_goes_live_with_route_alias_and_guardrails(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    outcome = await _deploy(engine, _queue(engine, service_id), settings)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    release = _short(outcome.deployment_id)
    namespace = f"rudder-{environment_id.hex[:12]}"
    # Isolation is applied before any workload exists.
    assert api.calls[:3] == [
        ("namespace", namespace),
        ("guardrails", namespace),
        ("service-account", "rudder-workload"),
    ]
    workload = api.workloads[f"whoami-{release}"]
    assert workload.image == "traefik/whoami:v1.10"
    assert workload.stateful is False
    assert workload.port == 80
    assert workload.service_account_name == "rudder-workload"
    assert workload.labels["rudder.service"] == "whoami"
    # Release-qualified Service for the candidate, and the stable private name
    # moved to it only after readiness.
    assert api.services[f"whoami-{release}"].workload_name == f"whoami-{release}"
    alias = api.services["whoami"]
    assert alias.workload_name == f"whoami-{release}"
    assert alias.external_name is None
    assert api.calls.index(("service", "whoami")) > api.calls.index(("ready", f"whoami-{release}"))
    # Public: the system domain is the stable route, plus an immutable URL.
    route = api.routes["route-whoami"]
    assert route.host == "whoami.production.localhost"
    assert route.backend_service_name == f"whoami-{release}"
    assert route.backend_port == 80
    assert f"route-whoami-{release}" in api.routes
    assert api.closed >= 1
    with Session(engine) as session:
        instance = session.exec(select(Instance)).one()
        assert instance.compose_service == "whoami"
        assert instance.container_id == f"pod-whoami-{release}"
        assert instance.status is InstanceStatus.HEALTHY
        deployment = session.get(Deployment, outcome.deployment_id)
        assert deployment is not None
        assert deployment.image_tag == "traefik/whoami:v1.10"


async def test_repository_service_is_built_once_then_released_on_kubernetes(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine, environment_id, name="api", source_repo="me/api", container_port=8080
    )
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)
    builds: list[object] = []

    async def builder(request, store, settings):
        builds.append(request)
        return await _builder(request, store, settings)

    outcome = await _deploy(engine, _queue(engine, service_id), settings, builder)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    assert len(builds) == 1
    release = _short(outcome.deployment_id)
    workload = api.workloads[f"api-{release}"]
    assert workload.image == f"kind-registry:5000/{service_id}:abc123"
    # A repository build's start command is baked into the image; the
    # runtime must not override the image entrypoint.
    assert workload.command is None
    assert api.routes["route-api"].host == "api.production.localhost"


async def test_private_database_kind_image_has_no_ingress_but_keeps_its_private_name(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="search",
        kind=ServiceKind.DATABASE,
        container_port=7700,
        build_config={"managed_image": "getmeili/meilisearch:v1.13"},
    )
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    outcome = await _deploy(engine, _queue(engine, service_id), settings)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    assert api.routes == {}
    assert api.services["search"].workload_name == f"search-{_short(outcome.deployment_id)}"


async def test_replica_count_is_the_default_scale_on_kubernetes(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="web",
        container_port=80,
        replica_count=3,
        build_config={"managed_image": "nginx:1.27-alpine"},
    )
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    outcome = await _deploy(engine, _queue(engine, service_id), settings)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    assert api.workloads[f"web-{_short(outcome.deployment_id)}"].replicas == 3


# ------------------------------------------------------------------ templates


async def test_postgres_template_becomes_a_private_cloudnativepg_cluster(
    engine, environment_id, settings, monkeypatch
):
    service_id = _template(engine, environment_id, "postgres")
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    outcome = await _deploy(engine, _queue(engine, service_id), settings)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    cluster = api.postgres["postgres"]
    assert cluster.app_database == "app"
    assert cluster.app_user == "rudder"
    assert cluster.app_password  # the template's generated credential
    assert api.workloads == {}
    # Reachable inside the namespace as ``postgres``; never publicly routed.
    assert api.services["postgres"].selector == {
        "cnpg.io/cluster": "postgres",
        "cnpg.io/instanceRole": "primary",
    }
    assert api.services["postgres-read"].selector == {
        "cnpg.io/cluster": "postgres",
        "cnpg.io/instanceRole": "replica",
    }
    assert api.routes == {}
    with Session(engine) as session:
        instance = session.exec(select(Instance)).one()
        assert instance.compose_service == "postgres"
        assert instance.container_id == "pod-postgres-1"


async def test_redis_template_is_a_private_statefulset_under_its_plain_name(
    engine, environment_id, settings, monkeypatch
):
    service_id = _template(engine, environment_id, "redis")
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    outcome = await _deploy(engine, _queue(engine, service_id), settings)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    workload = api.workloads["redis"]
    assert workload.stateful is True
    assert workload.volume_mount_path == "/data"
    assert workload.image == "redis:7-alpine"
    assert workload.command is not None and workload.command[0] == "redis-server"
    assert workload.labels["rudder.release"] == "stateful"
    assert api.services["redis"].workload_name == "redis"
    assert api.routes == {}


async def test_mysql_template_is_a_private_statefulset(
    engine, environment_id, settings, monkeypatch
):
    service_id = _template(engine, environment_id, "mysql")
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    outcome = await _deploy(engine, _queue(engine, service_id), settings)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    workload = api.workloads["mysql"]
    assert workload.stateful is True
    assert workload.volume_mount_path == "/var/lib/mysql"
    assert workload.image == "mysql:8"
    assert {"MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD"} <= set(workload.environment)
    assert api.routes == {}


async def test_catalog_templates_are_exempt_from_the_digest_rule_but_user_images_are_not(
    engine, environment_id, settings, monkeypatch
):
    """GKE/EKS/AKS run only immutable registry images, except reviewed catalog tags.

    A catalog add-on runs exactly as the same add-on does in an imported
    graph. A user-supplied Docker-image service must be an immutable digest.
    """

    class DigestProvider:
        requires_immutable_digest = True
        display_name = "GKE"

        def validate_image_reference(self, image: str) -> str:
            if "@sha256:" not in image:
                raise ValueError(f"{image} is not an immutable digest.")
            return image

        def accounting_node_hostname(self):
            return None

    monkeypatch.setattr(deploy_service, "cloud_provider", lambda _settings: DigestProvider())
    monkeypatch.setattr(kubernetes_releases, "cloud_provider", lambda _settings: DigestProvider())
    postgres_id = _template(engine, environment_id, "postgres")
    image_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    ok = await _deploy(engine, _queue(engine, postgres_id), settings)
    refused = await _deploy(engine, _queue(engine, image_id), settings)

    assert ok.status is DeploymentStatus.LIVE, ok.detail
    assert refused.status is DeploymentStatus.FAILED
    assert refused.detail is not None
    assert "GKE runs only immutable images" in refused.detail
    assert "not an immutable digest" in refused.detail
    with Session(engine) as session:
        assert kubernetes_releases.kubernetes_release_refusal(
            session, session.get(Service, image_id), settings
        ).code == "kubernetes_image_not_allowed"


# --------------------------------------------------------- cross-service DNS


async def test_app_reaches_template_and_sibling_by_service_name(
    engine, environment_id, settings, monkeypatch
):
    """References resolve to plain names the namespace actually serves."""
    postgres_id = _template(engine, environment_id, "postgres")
    backend_id = await _create(
        engine,
        environment_id,
        name="backend",
        container_port=9000,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    web_id = await _create(
        engine,
        environment_id,
        name="web",
        container_port=80,
        build_config={"managed_image": "nginx:1.27-alpine"},
    )
    with Session(engine) as session:
        await variables.set_variable(
            session, web_id, "DATABASE_URL", "${{postgres.DATABASE_URL}}"
        )
        await variables.set_variable(session, web_id, "BACKEND_URL", "http://backend:9000")
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api, api, api)

    for service_id in (postgres_id, backend_id, web_id):
        outcome = await _deploy(engine, _queue(engine, service_id), settings)
        assert outcome.status is DeploymentStatus.LIVE, outcome.detail

    web = next(spec for name, spec in api.workloads.items() if name.startswith("web-"))
    assert "@postgres:5432/app" in web.environment["DATABASE_URL"]
    # Every name the app uses is a Service in the same namespace.
    assert {"postgres", "backend", "web"} <= set(api.services)
    assert api.services["backend"].port == 9000
    assert len(set(api.namespaces)) == 1


# -------------------------------------------------------- failure and rollback


async def test_failed_candidate_never_moves_the_private_name_or_the_route(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    good = RecordingKubernetesApi()
    broken = RecordingKubernetesApi(fail_ready="whoami")
    _use_api(monkeypatch, good, broken)
    live = await _deploy(engine, _queue(engine, service_id), settings)
    failed = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:broken"), settings)

    assert live.status is DeploymentStatus.LIVE
    assert failed.status is DeploymentStatus.FAILED
    assert "whoami" not in broken.services
    assert broken.routes == {}
    assert ("cleanup", str(failed.deployment_id)) in broken.calls
    with Session(engine) as session:
        assert session.get(Deployment, live.deployment_id).status is DeploymentStatus.LIVE


async def test_route_promotion_failure_restores_the_previous_name_and_route(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    first = RecordingKubernetesApi()
    second = RecordingKubernetesApi(fail_route="route-whoami")
    _use_api(monkeypatch, first, second)
    live = await _deploy(engine, _queue(engine, service_id), settings)
    second.fail_route = "route-whoami"

    # Fail only the candidate's promotion; the restore succeeds.
    original = second.promote_public_service
    attempts = {"n": 0}

    async def fail_once(namespace, spec):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("ingress update failed")
        second.fail_route = None
        await original(namespace, spec)

    second.promote_public_service = fail_once  # type: ignore[method-assign]
    outcome = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.11"), settings)

    assert outcome.status is DeploymentStatus.FAILED
    previous = f"whoami-{_short(live.deployment_id)}"
    # The private name and the stable route are back on the previous release,
    # labelled with it, so removing the failed candidate cannot delete them.
    assert second.services["whoami"].workload_name == previous
    assert second.services["whoami"].labels["rudder.release"] == str(live.deployment_id)[:63]
    assert second.routes["route-whoami"].backend_service_name == previous
    assert second.routes["route-whoami"].labels["rudder.release"] == str(live.deployment_id)
    with Session(engine) as session:
        assert session.get(Deployment, live.deployment_id).status is DeploymentStatus.LIVE


async def test_rollback_moves_the_private_name_and_route_without_a_build(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    deploy_api = RecordingKubernetesApi()
    second_api = RecordingKubernetesApi()
    _use_api(monkeypatch, deploy_api, second_api)
    first = await _deploy(engine, _queue(engine, service_id), settings)
    second = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.11"), settings)
    assert first.status is second.status is DeploymentStatus.LIVE
    rollback_api = RecordingKubernetesApi()

    async def load(_settings):
        return rollback_api

    monkeypatch.setattr(rollbacks, "load_kubernetes_client", load)
    with Session(engine) as session:
        restored = await rollbacks.restore_immutable_deployment(
            session, deployment_id=first.deployment_id, settings=settings
        )
        assert restored.status is DeploymentStatus.LIVE

    target = f"whoami-{_short(first.deployment_id)}"
    assert rollback_api.services["whoami"].workload_name == target
    route = rollback_api.routes["route-whoami"]
    assert route.backend_service_name == target
    assert route.host == "whoami.production.localhost"
    assert route.labels["rudder.service"] == "whoami"
    assert rollback_api.workloads == {}
    # The second release stopped the first; restoring restarts it and waits
    # for readiness before the private name or the route moves, then stops
    # the release it replaced.
    assert ("scale-down", str(first.deployment_id)) in second_api.calls
    calls = rollback_api.calls
    assert calls.index(("scale-up", str(first.deployment_id))) < calls.index(
        ("release-ready", str(first.deployment_id))
    ) < calls.index(("service", "whoami")) < calls.index(("ingress", "route-whoami"))
    assert ("scale-down", str(second.deployment_id)) in calls
    with Session(engine) as session:
        restored_instances = session.exec(
            select(Instance).where(Instance.deployment_id == first.deployment_id)
        ).all()
        assert {i.status for i in restored_instances} == {InstanceStatus.HEALTHY}
        replaced = session.exec(
            select(Instance).where(Instance.deployment_id == second.deployment_id)
        ).all()
        assert {i.status for i in replaced} == {InstanceStatus.STOPPED}


async def test_rollback_points_the_restored_release_at_its_new_pods(
    engine, environment_id, settings, monkeypatch
):
    """Restarting a stopped release creates new Pods; logs and metrics follow them.

    Live on Kind the restored release kept the UID of the Pod that scale-down
    deleted, so the runtime-log collector warned "pod ... no longer exists"
    on every tick and the release's runtime log never updated again.
    """
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    _use_api(monkeypatch, RecordingKubernetesApi(), RecordingKubernetesApi())
    first = await _deploy(engine, _queue(engine, service_id), settings)
    second = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.11"), settings)
    assert first.status is second.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        recorded = {
            instance.container_id
            for instance in session.exec(
                select(Instance).where(Instance.deployment_id == first.deployment_id)
            ).all()
        }
    rollback_api = RecordingKubernetesApi()
    rollback_api.restarted_pod_uids = {f"whoami-{_short(first.deployment_id)}": "pod-after-restart"}

    async def load(_settings):
        return rollback_api

    monkeypatch.setattr(rollbacks, "load_kubernetes_client", load)
    with Session(engine) as session:
        await rollbacks.restore_immutable_deployment(
            session, deployment_id=first.deployment_id, settings=settings
        )
    with Session(engine) as session:
        restored = session.exec(
            select(Instance).where(Instance.deployment_id == first.deployment_id)
        ).all()
        assert {instance.container_id for instance in restored} == {"pod-after-restart"}
        assert "pod-after-restart" not in recorded
        assert {instance.status for instance in restored} == {InstanceStatus.HEALTHY}


# ---------------------------------------------------------------- operations


async def test_scale_operation_reconciles_through_the_services_own_release(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    first_api = RecordingKubernetesApi()
    reconcile_api = RecordingKubernetesApi()
    _use_api(monkeypatch, first_api, reconcile_api)
    live = await _deploy(engine, _queue(engine, service_id), settings)
    assert live.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        state = ServiceOperationsState(
            service_id=service_id, version=1, pending_reconciliation=True, desired={"replicas": 2}
        )
        operation = ServiceOperation(
            service_id=service_id,
            kind=OperationKind.SCALE,
            status=OperationStatus.PENDING,
            requested={"replicas": 2},
        )
        session.add_all((state, operation))
        session.commit()
        operation_id = operation.id
        assert operation_dispatch.fail_unreconcilable_operations(session, settings=settings) == 0
        queued = operation_dispatch.queue_pending_operation_reconciliations(
            session, settings=settings
        )
    assert len(queued) == 1

    outcome = await _deploy(engine, queued[0], settings)

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    assert reconcile_api.workloads[f"whoami-{_short(outcome.deployment_id)}"].replicas == 2
    with Session(engine) as session:
        assert session.get(ServiceOperation, operation_id).status is OperationStatus.HEALTHY


def test_capability_flags_are_truthful_for_standalone_services(engine, environment_id):
    with Session(engine) as session:
        postgres = provision_database_template(session, environment_id, "postgres")
        app = Service(environment_id=environment_id, name="api", source_repo="me/api")
        session.add(app)
        session.commit()
        kubernetes = Settings(
            secret_keys="",
            runtime="kubernetes",
            kubernetes_postgres_operator="cloudnativepg",
            kubernetes_backup_s3_endpoint="http://minio:9000",
            kubernetes_backup_s3_bucket="rudder-backups",
            kubernetes_backup_s3_access_key="minio",
            kubernetes_backup_s3_secret_key="secret",
        )
        database = operation_capabilities.operation_support(session, postgres, kubernetes)
        application = operation_capabilities.operation_support(session, app, kubernetes)
        docker = operation_capabilities.operation_support(
            session, app, Settings(secret_keys="", runtime="docker")
        )

    assert database[OperationKind.BACKUP].available is True
    assert database[OperationKind.READ_REPLICA].available is True
    assert database[OperationKind.STORAGE].available is True
    assert database[OperationKind.RESTORE].available is False
    for kind in (OperationKind.SCALE, OperationKind.RESOURCES, OperationKind.ROLLBACK):
        assert application[kind].available is True, kind
    assert docker[OperationKind.SCALE].available is False


# ----------------------------------------------------- deletion and accounting


async def test_deleting_a_standalone_service_removes_only_its_kubernetes_objects(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    deploy_api = RecordingKubernetesApi()
    _use_api(monkeypatch, deploy_api)
    assert (await _deploy(engine, _queue(engine, service_id), settings)).status is (
        DeploymentStatus.LIVE
    )
    delete_api = RecordingKubernetesApi()

    async def load(_settings):
        return delete_api

    monkeypatch.setattr(service_ops, "load_kubernetes_client", load)
    with Session(engine) as session:
        await service_ops.delete_service(
            session,
            service_id,
            agent=AgentMustNotBeCalled(),  # type: ignore[arg-type]
            settings=settings,
        )
        assert session.get(Service, service_id) is None

    assert delete_api.deleted_members == [(f"rudder-{environment_id.hex[:12]}", "whoami")]
    assert delete_api.closed == 1


async def test_fleet_and_monitor_treat_standalone_releases_as_kubernetes(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    _use_api(monkeypatch, RecordingKubernetesApi())
    outcome = await _deploy(engine, _queue(engine, service_id), settings)
    assert outcome.status is DeploymentStatus.LIVE
    with Session(engine) as session:
        # A Docker-era row of the same service (no member name) is history.
        node = session.exec(select(Node)).one()
        old = Deployment(service_id=service_id, status=DeploymentStatus.LIVE, image_tag="x")
        session.add(old)
        session.commit()
        session.add(
            Instance(
                deployment_id=old.id,
                node_id=node.id,
                container_id="docker-container",
                status=InstanceStatus.HEALTHY,
            )
        )
        session.commit()
        assert service_id in kubernetes_releases.kubernetes_release_owner_ids(session)
        (view,) = fleet_view(session, runtime="kubernetes", stale_after_seconds=30)
        assert [instance.compose_service for instance in view.current_instances] == ["whoami"]
        assert view.historical_instance_count == 1


# ------------------------------------------------------------ refusal cases


async def test_imported_member_and_name_conflict_are_refused_before_a_build(
    engine, environment_id, settings, monkeypatch
):
    app_id = await _create(engine, environment_id, name="shop", source_repo="me/shop")
    member_id = await _create(engine, environment_id, name="shop-worker", source_repo="me/shop")
    clash_id = await _create(
        engine,
        environment_id,
        name="worker",
        container_port=80,
        build_config={"managed_image": "busybox:1.36"},
    )
    with Session(engine) as session:
        environment = session.get(Environment, environment_id)
        imported = GitHubImport(
            installation_id=1,
            repository="me/shop",
            branch="main",
            compose_source="generated",
            compose_manifest="services: {}\n",
            compose_project_name="rudder-shop",
            project_id=environment.project_id,
            app_service_id=app_id,
        )
        session.add(imported)
        session.commit()
        session.add(
            GitHubImportService(
                github_import_id=imported.id,
                service_id=member_id,
                compose_service="worker",
                role="worker",
            )
        )
        session.commit()
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api)

    member = await _deploy(engine, _queue(engine, member_id), settings, _builder)
    clash = await _deploy(engine, _queue(engine, clash_id), settings)

    assert member.status is DeploymentStatus.FAILED
    assert "released with its application" in (member.detail or "")
    assert clash.status is DeploymentStatus.FAILED
    assert "Kubernetes name 'worker'" in (clash.detail or "")
    assert api.calls == []


async def test_docker_runtime_path_is_unchanged_for_a_standalone_service(
    engine, environment_id, settings, monkeypatch
):
    """Only the Kubernetes runtime changes: Docker still asks the node agent."""
    from tests.test_deploy import FakeAgent

    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    docker = settings.model_copy(
        update={
            "runtime": "docker",
            "health_start_grace_seconds": 0,
            "health_interval_seconds": 0,
            "health_timeout_seconds": 2,
        }
    )
    agent = FakeAgent()
    with Session(engine) as session:
        outcome = await run_deployment(
            _queue(engine, service_id),
            session=session,
            engine=engine,
            agent=agent,  # type: ignore[arg-type]
            store=BuildLogStore(docker.build_log_dir),
            settings=docker,
            builder=_builder_must_not_run,
        )

    assert outcome.status is DeploymentStatus.LIVE, outcome.detail
    assert len(agent.created) == 1
    assert agent.last_create_kwargs["network_aliases"] == ["whoami"]


# --------------------------------------------------------------- runtime layer


class _RuntimeApi(RecordingKubernetesApi):
    pass


async def test_apply_service_renders_an_explicit_selector_as_a_cluster_ip():
    from types import SimpleNamespace

    from kubernetes_asyncio.client import ApiException

    from rudder_cp.runtime.kubernetes import AsyncKubernetesApi

    created: list[object] = []

    async def read(**_kwargs):
        raise ApiException(status=404)

    async def create(*, namespace, body):
        created.append(body)

    api = AsyncKubernetesApi.__new__(AsyncKubernetesApi)
    api.core = SimpleNamespace(
        read_namespaced_service=read,
        create_namespaced_service=create,
        replace_namespaced_service=None,
    )
    selector = {"cnpg.io/cluster": "postgres", "cnpg.io/instanceRole": "primary"}

    await api.apply_service(
        "rudder-env",
        ServiceSpec(
            name="postgres", workload_name="postgres", port=5432, labels={}, selector=selector
        ),
    )

    (body,) = created
    assert body.spec.type == "ClusterIP"
    assert body.spec.selector == selector
    assert body.spec.external_name is None


async def test_runtime_promotes_stable_alias_only_with_routes_and_skips_stateful():
    api = _RuntimeApi()
    runtime = KubernetesRuntime(api, RuntimeSettings())  # type: ignore[arg-type]
    release = KubernetesRelease(
        namespace="rudder-env",
        release_id="12345678-aaaa",
        services=(
            ComposeService(name="web", image="nginx", port=80, public=True, stable_alias=True),
            ComposeService(
                name="cache",
                image="redis",
                port=6379,
                stateful=True,
                volume_mount_path="/data",
                stable_alias=True,
            ),
            ComposeService(name="worker", image="busybox", stable_alias=True),
        ),
    )

    deferred = await runtime.apply(
        release, project_id="p", environment_id="e", promote_public_routes=False
    )
    assert [spec.name for spec in deferred.stable_services] == ["web"]
    assert deferred.stable_services[0].workload_name == "web-12345678"
    assert deferred.stable_services[0].labels["rudder.alias"] == "web"
    assert "web" not in api.services  # not promoted yet

    await runtime.apply(release, project_id="p", environment_id="e")
    assert api.services["web"].workload_name == "web-12345678"
    assert api.calls.index(("service", "web")) < api.calls.index(("ingress", "route-web"))
    assert api.services["cache"].workload_name == "cache"


async def test_delete_service_resources_selects_only_the_member():
    from types import SimpleNamespace

    from kubernetes_asyncio.client import ApiException

    from rudder_cp.runtime.kubernetes import AsyncKubernetesApi

    deleted: list[tuple[str, str]] = []

    def collection(kind):
        async def delete(namespace, *, label_selector, body):
            deleted.append((kind, label_selector))

        return delete

    def named(kind):
        async def delete(name, namespace, *, body):
            deleted.append((kind, name))
            if name == "route-whoami" and kind == "ingress-missing":
                raise ApiException(status=404)

        return delete

    api = AsyncKubernetesApi.__new__(AsyncKubernetesApi)
    api.apps = SimpleNamespace(
        delete_collection_namespaced_deployment=collection("deployment"),
        delete_collection_namespaced_stateful_set=collection("statefulset"),
    )
    api.autoscaling = SimpleNamespace(
        delete_collection_namespaced_horizontal_pod_autoscaler=collection("hpa")
    )
    api.policy = SimpleNamespace(
        delete_collection_namespaced_pod_disruption_budget=collection("pdb")
    )
    api.batch = SimpleNamespace(
        delete_collection_namespaced_job=collection("job"),
        delete_collection_namespaced_cron_job=collection("cronjob"),
    )
    api.core = SimpleNamespace(
        delete_collection_namespaced_service=collection("service"),
        delete_collection_namespaced_secret=collection("secret"),
    )

    async def list_ingress(namespace, *, label_selector):
        return SimpleNamespace(
            items=[SimpleNamespace(metadata=SimpleNamespace(name="route-whoami-1a2b3c4d"))]
        )

    async def list_policies(namespace, *, label_selector):
        return SimpleNamespace(items=[])

    api.networking = SimpleNamespace(
        list_namespaced_ingress=list_ingress,
        delete_namespaced_ingress=named("ingress"),
        list_namespaced_network_policy=list_policies,
        delete_namespaced_network_policy=named("policy"),
    )

    async def list_custom(**kwargs):
        if kwargs["plural"] == "clusters":
            return {"items": [{"metadata": {"name": "whoami"}}]}
        raise ApiException(status=404)

    async def delete_custom(**kwargs):
        deleted.append(("cnpg-" + kwargs["plural"], kwargs["name"]))

    api.custom = SimpleNamespace(
        list_namespaced_custom_object=list_custom,
        delete_namespaced_custom_object=delete_custom,
    )

    await AsyncKubernetesApi.delete_service_resources(api, "rudder-env", "WhoAmI")

    selectors = {selector for _, selector in deleted if selector.startswith("rudder.")}
    assert selectors == {"rudder.service=whoami"}
    assert ("ingress", "route-whoami") in deleted
    assert ("ingress", "route-whoami-1a2b3c4d") in deleted
    assert ("cnpg-clusters", "whoami") in deleted
    # Volume claims are never deleted from a service teardown.
    assert not any(kind == "pvc" for kind, _ in deleted)


def test_release_owner_ids_cover_imported_apps_and_standalone_services(engine, environment_id):
    with Session(engine) as session:
        app = Service(environment_id=environment_id, name="app")
        member = Service(environment_id=environment_id, name="cache")
        loose = Service(environment_id=environment_id, name="loose")
        session.add_all((app, member, loose))
        session.commit()
        environment = session.get(Environment, environment_id)
        imported = GitHubImport(
            installation_id=1,
            repository="me/app",
            branch="main",
            compose_source="generated",
            compose_manifest="services: {}\n",
            compose_project_name="rudder-app",
            project_id=environment.project_id,
            app_service_id=app.id,
        )
        session.add(imported)
        session.commit()
        for service, name in ((app, "app"), (member, "cache")):
            session.add(
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=service.id,
                    compose_service=name,
                    role="web" if name == "app" else "cache",
                )
            )
        session.commit()
        owners = kubernetes_releases.kubernetes_release_owner_ids(session)
        assert owners == {app.id, loose.id}
        assert kubernetes_releases.is_standalone(session, loose) is True
        assert kubernetes_releases.is_standalone(session, member) is False
        assert session.exec(select(Domain)).all() == []


# ------------------------------------------- superseded releases and retention


async def test_superseded_releases_are_stopped_then_pruned_beyond_retention(
    engine, environment_id, settings, monkeypatch
):
    """Old releases stop holding quota; only the retention count stays restorable."""
    settings.kubernetes_release_retention = 1
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    apis = [RecordingKubernetesApi() for _ in range(3)]
    _use_api(monkeypatch, *apis)

    first = await _deploy(engine, _queue(engine, service_id), settings)
    second = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.11"), settings)
    third = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.12"), settings)

    assert first.status is second.status is third.status is DeploymentStatus.LIVE
    # The second release stops the first once its route is promoted.
    assert ("scale-down", str(first.deployment_id)) in apis[1].calls
    assert apis[1].calls.index(("ingress", "route-whoami")) < apis[1].calls.index(
        ("scale-down", str(first.deployment_id))
    )
    # The third stops the second and prunes the first (retention 1).
    assert ("scale-down", str(second.deployment_id)) in apis[2].calls
    assert ("cleanup", str(first.deployment_id)) in apis[2].calls
    assert ("scale-down", str(first.deployment_id)) not in apis[2].calls
    with Session(engine) as session:
        pruned = session.get(Deployment, first.deployment_id)
        kept = session.get(Deployment, second.deployment_id)
        assert pruned.pruned_at is not None
        assert kept.pruned_at is None
        statuses = {
            deployment_id: {
                instance.status
                for instance in session.exec(
                    select(Instance).where(Instance.deployment_id == deployment_id)
                ).all()
            }
            for deployment_id in (first.deployment_id, second.deployment_id, third.deployment_id)
        }
        assert statuses[first.deployment_id] == {InstanceStatus.STOPPED}
        assert statuses[second.deployment_id] == {InstanceStatus.STOPPED}
        assert statuses[third.deployment_id] == {InstanceStatus.HEALTHY}
        # The pruned release's pinned URL is gone; the kept one still exists.
        pinned = {
            domain.deployment_id
            for domain in session.exec(
                select(Domain).where(Domain.deployment_id.is_not(None))  # type: ignore[union-attr]
            ).all()
        }
        assert first.deployment_id not in pinned
        assert {second.deployment_id, third.deployment_id} <= pinned

        with pytest.raises(HTTPException) as refused:
            await rollbacks.restore_immutable_deployment(
                session, deployment_id=first.deployment_id, settings=settings
            )
        assert refused.value.status_code == 422
        assert "pruned" in str(refused.value.detail)


def _record_drain(monkeypatch, api_by_call: list[RecordingKubernetesApi]) -> list[float]:
    """Replace the drain sleep; record it into the API call log it happens in."""
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        api_by_call[0].calls.append(("drain", str(seconds)))

    monkeypatch.setattr(release_retention, "_sleep", sleep, raising=False)
    return slept


async def test_a_deploy_drains_the_replaced_release_before_stopping_it(
    engine, environment_id, settings, monkeypatch
):
    """Stopping the old release at once dropped traffic until the ingress reloaded.

    Live on Kind: the stable URL answered 502, then timed out, for about 5 s on
    every deploy, because ingress-nginx still routed to the release that had
    just been scaled to zero.
    """
    settings.drain_seconds = 7
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    first_api, second_api = RecordingKubernetesApi(), RecordingKubernetesApi()
    _use_api(monkeypatch, first_api, second_api)
    current = [first_api]
    slept = _record_drain(monkeypatch, current)

    first = await _deploy(engine, _queue(engine, service_id), settings)
    # Nothing was replaced, so nothing drains.
    assert slept == []
    current[0] = second_api
    second = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.11"), settings)

    assert first.status is second.status is DeploymentStatus.LIVE
    assert slept == [7]
    calls = second_api.calls
    assert (
        calls.index(("ingress", "route-whoami"))
        < calls.index(("drain", "7"))
        < calls.index(("scale-down", str(first.deployment_id)))
    )


async def test_a_rollback_drains_the_release_it_replaced_before_stopping_it(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    _use_api(monkeypatch, RecordingKubernetesApi(), RecordingKubernetesApi())
    first = await _deploy(engine, _queue(engine, service_id), settings)
    second = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.11"), settings)
    rollback_api = RecordingKubernetesApi()

    async def load(_settings):
        return rollback_api

    monkeypatch.setattr(rollbacks, "load_kubernetes_client", load)
    settings.drain_seconds = 4
    slept = _record_drain(monkeypatch, [rollback_api])
    with Session(engine) as session:
        restored = await rollbacks.restore_immutable_deployment(
            session, deployment_id=first.deployment_id, settings=settings
        )
        assert restored.status is DeploymentStatus.LIVE

    assert slept == [4]
    calls = rollback_api.calls
    assert (
        calls.index(("release-ready", str(first.deployment_id)))
        < calls.index(("ingress", "route-whoami"))
        < calls.index(("drain", "4"))
        < calls.index(("scale-down", str(second.deployment_id)))
    )


async def test_a_release_with_a_user_pinned_domain_is_never_pruned(
    engine, environment_id, settings, monkeypatch
):
    settings.kubernetes_release_retention = 1
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    apis = [RecordingKubernetesApi() for _ in range(3)]
    _use_api(monkeypatch, *apis)
    first = await _deploy(engine, _queue(engine, service_id), settings)
    with Session(engine) as session:
        session.add(
            Domain(
                hostname="review.example.test",
                environment_id=environment_id,
                target_type=DomainTargetType.DEPLOYMENT,
                deployment_id=first.deployment_id,
            )
        )
        session.commit()
    await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.11"), settings)
    await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v1.12"), settings)

    assert ("cleanup", str(first.deployment_id)) not in apis[2].calls
    with Session(engine) as session:
        assert session.get(Deployment, first.deployment_id).pruned_at is None


async def test_a_failed_release_never_stops_the_live_one(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="whoami",
        container_port=80,
        build_config={"managed_image": "traefik/whoami:v1.10"},
    )
    good = RecordingKubernetesApi()
    failing = RecordingKubernetesApi(fail_ready="whoami")
    _use_api(monkeypatch, good, failing)
    live = await _deploy(engine, _queue(engine, service_id), settings)
    failed = await _deploy(engine, _queue(engine, service_id, "traefik/whoami:v9"), settings)

    assert failed.status is DeploymentStatus.FAILED
    assert not any(name in {"scale-down", "scale-up"} for name, _ in failing.calls)
    with Session(engine) as session:
        assert session.get(Deployment, live.deployment_id).status is DeploymentStatus.LIVE


# ------------------------------------------------------ private data services


async def test_a_database_template_gets_no_deployment_pinned_domain(
    engine, environment_id, settings, monkeypatch
):
    """Nothing routes a private database, so it must not get a pinned URL."""
    postgres_id = _template(engine, environment_id, "postgres")
    redis_id = _template(engine, environment_id, "redis")
    api = RecordingKubernetesApi()
    _use_api(monkeypatch, api, RecordingKubernetesApi())

    postgres = await _deploy(engine, _queue(engine, postgres_id), settings)
    redis = await _deploy(engine, _queue(engine, redis_id), settings)

    assert postgres.status is redis.status is DeploymentStatus.LIVE
    assert api.routes == {}
    with Session(engine) as session:
        assert session.exec(select(Domain)).all() == []


# ------------------------------------------------- failure compensation


async def test_failed_first_release_removes_the_statefulset_it_created(
    engine, environment_id, settings, monkeypatch
):
    """A never-ready StatefulSet must not stay behind; its volume claim does."""
    service_id = await _create(
        engine,
        environment_id,
        name="cache",
        container_port=6379,
        build_config={"managed_image": "redis:7-alpine"},
    )
    with Session(engine) as session:
        session.add(Volume(service_id=service_id, mount_path="/data"))
        session.commit()
    first_api = RecordingKubernetesApi(fail_ready="cache")
    _use_api(monkeypatch, first_api)

    outcome = await _deploy(engine, _queue(engine, service_id), settings)

    assert outcome.status is DeploymentStatus.FAILED
    assert ("delete-stateful", "cache") in first_api.calls


async def test_failed_later_release_keeps_the_existing_statefulset(
    engine, environment_id, settings, monkeypatch
):
    service_id = await _create(
        engine,
        environment_id,
        name="cache",
        container_port=6379,
        build_config={"managed_image": "redis:7-alpine"},
    )
    with Session(engine) as session:
        session.add(Volume(service_id=service_id, mount_path="/data"))
        session.commit()
    failing = RecordingKubernetesApi(fail_ready="cache")
    _use_api(monkeypatch, RecordingKubernetesApi(), failing)
    live = await _deploy(engine, _queue(engine, service_id), settings)
    failed = await _deploy(engine, _queue(engine, service_id, "redis:7.4-alpine"), settings)

    assert live.status is DeploymentStatus.LIVE
    assert failed.status is DeploymentStatus.FAILED
    assert not any(name == "delete-stateful" for name, _ in failing.calls)


async def test_failed_first_release_never_deletes_a_cloudnativepg_cluster(
    engine, environment_id, settings, monkeypatch
):
    postgres_id = _template(engine, environment_id, "postgres")

    class FailingPostgres(RecordingKubernetesApi):
        async def wait_cloudnative_postgres_ready(self, namespace, spec, **_kwargs):
            raise RuntimeError("postgres never became ready")

    api = FailingPostgres()
    _use_api(monkeypatch, api)

    outcome = await _deploy(engine, _queue(engine, postgres_id), settings)

    assert outcome.status is DeploymentStatus.FAILED
    assert not any(name == "delete-stateful" for name, _ in api.calls)


# ------------------------------------------------ in-place data operations


def _backup_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "kubernetes_postgres_operator": "cloudnativepg",
            "kubernetes_backup_s3_endpoint": "http://minio:9000",
            "kubernetes_backup_s3_bucket": "rudder-backups",
            "kubernetes_backup_s3_access_key": "minio",
            "kubernetes_backup_s3_secret_key": "secret",
        }
    )


def _pending_backup(engine, service_id) -> uuid.UUID:
    with Session(engine) as session:
        operation = ServiceOperation(
            service_id=service_id,
            kind=OperationKind.BACKUP,
            status=OperationStatus.PENDING,
            requested={"retention_days": 7},
        )
        session.add(operation)
        session.commit()
        session.add(
            ServiceOperationsState(
                service_id=service_id,
                version=1,
                pending_reconciliation=True,
                desired={"backups": {"retention_days": 7, "operation_id": str(operation.id)}},
            )
        )
        session.commit()
        return operation.id


async def test_backup_reconciles_the_database_in_place_without_a_release(
    engine, environment_id, settings, monkeypatch
):
    """A backup never re-releases anything or adds a deployment row."""
    settings = _backup_settings(settings)
    postgres_id = _template(engine, environment_id, "postgres")
    data_api = RecordingKubernetesApi()
    _use_api(monkeypatch, RecordingKubernetesApi(), data_api)
    live = await _deploy(engine, _queue(engine, postgres_id), settings)
    assert live.status is DeploymentStatus.LIVE
    operation_id = _pending_backup(engine, postgres_id)

    with Session(engine) as session:
        reconciled = await data_operations.reconcile_pending_data_operations(
            session, engine=engine, settings=settings
        )
        queued = operation_dispatch.queue_pending_operation_reconciliations(
            session, settings=settings
        )

    assert reconciled == 1
    assert queued == []
    kinds = [name for name, _ in data_api.calls]
    assert "cloudnative-postgres" in kinds
    assert "backup" in kinds
    assert "postgres-ready" in kinds
    assert not {"namespace", "workload", "ingress", "scale-down"} & set(kinds)
    with Session(engine) as session:
        assert [d.id for d in session.exec(select(Deployment)).all()] == [live.deployment_id]
        operation = session.get(ServiceOperation, operation_id)
        assert operation.status is OperationStatus.HEALTHY
        state = session.exec(
            select(ServiceOperationsState).where(
                ServiceOperationsState.service_id == postgres_id
            )
        ).one()
        assert state.pending_reconciliation is False
        # A one-shot backup is not run again by a later release.
        assert "backups" not in state.desired


async def test_backup_waits_for_the_first_release(engine, environment_id, settings, monkeypatch):
    settings = _backup_settings(settings)
    postgres_id = _template(engine, environment_id, "postgres")
    operation_id = _pending_backup(engine, postgres_id)

    with Session(engine) as session:
        reconciled = await data_operations.reconcile_pending_data_operations(
            session, engine=engine, settings=settings
        )
        assert reconciled == 0
        assert session.get(ServiceOperation, operation_id).status is OperationStatus.PENDING


async def test_backup_failure_is_recorded_on_the_operation(
    engine, environment_id, settings, monkeypatch
):
    settings = _backup_settings(settings)
    postgres_id = _template(engine, environment_id, "postgres")

    class BackupFails(RecordingKubernetesApi):
        async def apply_cloudnative_postgres_backup(self, namespace, spec):
            raise RuntimeError("object store unreachable")

    _use_api(monkeypatch, RecordingKubernetesApi(), BackupFails())
    assert (await _deploy(engine, _queue(engine, postgres_id), settings)).status is (
        DeploymentStatus.LIVE
    )
    operation_id = _pending_backup(engine, postgres_id)

    with Session(engine) as session:
        await data_operations.reconcile_pending_data_operations(
            session, engine=engine, settings=settings
        )
        operation = session.get(ServiceOperation, operation_id)
        assert operation.status is OperationStatus.FAILED
        assert "object store unreachable" in (operation.error_message or "")
        assert len(session.exec(select(Deployment)).all()) == 1

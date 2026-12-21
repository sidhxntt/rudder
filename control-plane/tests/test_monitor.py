"""Instance reconciliation tests.

The behaviour under test is the one the live stack exposed: `docker kill` a
container and the database keeps claiming `healthy` while Traefik routes to a
corpse.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from kubernetes_asyncio.client import ApiException
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    DomainTargetType,
    Environment,
    GitHubImport,
    Instance,
    InstanceStatus,
    Node,
    Project,
    Service,
    User,
)
from rudder_cp.runtime.models import KubernetesRelease, dns_label
from rudder_cp.services.agent_client import AgentError, ContainerState
from rudder_cp.services.kubernetes_namespace import environment_namespace
from rudder_cp.services.monitor import (
    reconcile_instances,
    reconcile_kubernetes_instances,
)
from rudder_cp.services.nodes import fleet_view


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'monitor.db'}")
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(secret_keys="", traefik_dynamic_dir=str(tmp_path / "dynamic"))


@pytest.fixture
def live(engine):
    """A live deployment with one healthy instance and a system domain."""
    with Session(engine) as session:
        user = User(email="a@b.c", password_hash="x")
        session.add(user)
        session.commit()
        project = Project(name="shop", owner_id=user.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name="production")
        session.add(environment)
        session.commit()
        service = Service(environment_id=environment.id, name="api", container_port=3000)
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(service)
        session.add(node)
        session.commit()
        deployment = Deployment(service_id=service.id, status=DeploymentStatus.LIVE)
        session.add(deployment)
        session.commit()
        instance = Instance(
            deployment_id=deployment.id,
            node_id=node.id,
            container_id="abcdef123456",
            status=InstanceStatus.HEALTHY,
        )
        domain = Domain(
            hostname="api.production.localhost",
            environment_id=environment.id,
            target_type=DomainTargetType.SERVICE,
            service_id=service.id,
            is_system=True,
        )
        session.add(instance)
        session.add(domain)
        session.commit()
        return {
            "instance_id": instance.id,
            "domain_id": domain.id,
            "service_id": service.id,
            "environment_id": environment.id,
            "deployment_id": deployment.id,
        }


class FakeAgent:
    def __init__(self, status: str | None = "healthy", error: Exception | None = None):
        self.status = status
        self.error = error
        self.calls = 0

    def for_node(self, ip_address: str) -> "FakeAgent":
        del ip_address
        return self

    async def inspect(self, container_id: str) -> ContainerState:
        self.calls += 1
        if self.error:
            raise self.error
        return ContainerState(id=container_id, status=self.status or "healthy")


async def test_killed_container_is_recorded_as_stopped(engine, settings, live):
    agent = FakeAgent(status="stopped")
    changed = await reconcile_instances(Session(engine), agent, settings)  # type: ignore[arg-type]

    assert changed == 1
    with Session(engine) as session:
        assert session.get(Instance, live["instance_id"]).status is InstanceStatus.STOPPED


async def test_routing_is_regenerated_when_state_changes(engine, settings, live):
    agent = FakeAgent(status="stopped")
    await reconcile_instances(Session(engine), agent, settings)  # type: ignore[arg-type]

    dynamic_dir = _dir(settings)
    router_files = sorted(dynamic_dir.glob("*.yml"))
    assert router_files, "a router file should have been written"
    contents = router_files[0].read_text()
    assert "abcdef123456" not in contents, "a dead instance must leave the backend"


async def test_reconciliation_is_idempotent(engine, settings, live):
    """Running twice changes nothing the second time, and does not re-render."""
    agent = FakeAgent(status="healthy")
    assert await reconcile_instances(Session(engine), agent, settings) == 0  # type: ignore[arg-type]
    assert await reconcile_instances(Session(engine), agent, settings) == 0  # type: ignore[arg-type]


async def test_an_unreachable_agent_does_not_take_a_service_out_of_rotation(
    engine, settings, live
):
    """Uncertainty is not evidence of death. A network blip must not deroute."""
    agent = FakeAgent(error=AgentError("Node agent unreachable at http://agent:9000"))
    changed = await reconcile_instances(Session(engine), agent, settings)  # type: ignore[arg-type]

    assert changed == 0
    with Session(engine) as session:
        assert session.get(Instance, live["instance_id"]).status is InstanceStatus.HEALTHY


async def test_a_missing_container_is_evidence_of_death(engine, settings, live):
    agent = FakeAgent(error=AgentError("container_not_found: no such container"))
    changed = await reconcile_instances(Session(engine), agent, settings)  # type: ignore[arg-type]

    assert changed == 1
    with Session(engine) as session:
        assert session.get(Instance, live["instance_id"]).status is InstanceStatus.STOPPED


async def test_instances_of_non_live_deployments_are_left_alone(engine, settings, live):
    """The deploy path owns in-flight instances; the monitor must not race it."""
    with Session(engine) as session:
        deployment = session.exec(select(Deployment)).one()
        deployment.status = DeploymentStatus.DEPLOYING
        session.add(deployment)
        session.commit()

    agent = FakeAgent(status="stopped")
    assert await reconcile_instances(Session(engine), agent, settings) == 0  # type: ignore[arg-type]
    assert agent.calls == 0




# --------------------------------------------------------------------------
# Kubernetes runtime: Pods are observed through a (fake) cluster API.
# --------------------------------------------------------------------------


def _pod(uid: str, *, labels: dict[str, str] | None = None, ready: bool = True, deleting=False):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            uid=uid,
            name=f"pod-{uid}",
            labels=labels or {},
            deletion_timestamp=datetime.now(UTC) if deleting else None,
        ),
        status=SimpleNamespace(
            conditions=[SimpleNamespace(type="Ready", status="True" if ready else "False")]
        ),
    )


def _workloads(names: dict[str, int]):
    return SimpleNamespace(
        items=[
            SimpleNamespace(metadata=SimpleNamespace(name=name), spec=SimpleNamespace(replicas=n))
            for name, n in names.items()
        ]
    )


class FakeKubernetes:
    """Read-only cluster double: namespaces -> pods, workloads, CNPG clusters."""

    def __init__(self, namespaces: dict[str, dict] | None = None, *, fail_reads: bool = False):
        self.namespaces = namespaces or {}
        self.fail_reads = fail_reads
        self.closed = False
        self.core = SimpleNamespace(list_namespaced_pod=self._pods)
        self.apps = SimpleNamespace(
            list_namespaced_deployment=self._deployments,
            list_namespaced_stateful_set=self._stateful_sets,
        )
        self.custom = SimpleNamespace(list_namespaced_custom_object=self._clusters)

    async def namespace_exists(self, namespace: str) -> bool:
        if self.fail_reads:
            raise OSError("connection refused")
        return namespace in self.namespaces

    async def _pods(self, namespace: str):
        return SimpleNamespace(items=list(self.namespaces[namespace].get("pods", [])))

    async def _deployments(self, namespace: str):
        return _workloads(self.namespaces[namespace].get("deployments", {}))

    async def _stateful_sets(self, namespace: str):
        return _workloads(self.namespaces[namespace].get("stateful_sets", {}))

    async def _clusters(self, *, group, version, namespace, plural):
        clusters = self.namespaces[namespace].get("clusters")
        if clusters is None:
            raise ApiException(status=404)
        return {"items": [{"metadata": {"name": name}} for name in clusters]}

    async def close(self) -> None:
        self.closed = True


def _loader(api):
    async def load(settings):
        del settings
        return api

    return load


@pytest.fixture
def kubernetes_live(engine, settings, live):
    """The live release of an imported application, under the Kubernetes runtime."""
    settings.runtime = "kubernetes"
    with Session(engine) as session:
        session.add(
            GitHubImport(
                installation_id=1,
                repository="acme/example",
                branch="main",
                compose_source="generated",
                compose_manifest="services: {}\n",
                compose_project_name="monitor-kubernetes-import",
                project_id=uuid4(),
                app_service_id=live["service_id"],
            )
        )
        instance = session.get(Instance, live["instance_id"])
        assert instance is not None
        instance.container_id = "pod-uid-1"
        instance.compose_service = "api"
        session.add(instance)
        session.commit()
    namespace = dns_label(environment_namespace(settings, live["environment_id"]))
    workload = KubernetesRelease(
        namespace=namespace, release_id=str(live["deployment_id"]), services=()
    ).resource_name("api")
    return {**live, "namespace": namespace, "workload": workload}


_ROLE = "cnpg.io/instanceRole"


def _container(engine, instance_id) -> str | None:
    with Session(engine) as session:
        instance = session.get(Instance, instance_id)
        assert instance is not None
        return instance.container_id


def _status(engine, instance_id) -> InstanceStatus:
    with Session(engine) as session:
        instance = session.get(Instance, instance_id)
        assert instance is not None
        return instance.status


async def test_kubernetes_import_pods_are_not_inspected_as_docker_containers(
    engine, settings, kubernetes_live
):
    """A ready pod ID is not a Docker container ID on the Rudder node."""
    api = FakeKubernetes(
        {kubernetes_live["namespace"]: {"pods": [_pod("pod-uid-1")]}}
    )
    agent = FakeAgent(error=AgentError("container_not_found: pod IDs are not Docker IDs"))
    changed = await reconcile_instances(
        Session(engine), agent, settings, load_kubernetes=_loader(api)  # type: ignore[arg-type]
    )
    assert changed == 0
    assert agent.calls == 0
    assert api.closed
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.HEALTHY


async def test_an_instance_whose_namespace_is_gone_is_recorded_stopped(
    engine, settings, kubernetes_live
):
    """The live E2E bug: releases from August, namespaces long deleted."""
    api = FakeKubernetes({})
    changed = await reconcile_kubernetes_instances(
        Session(engine), settings, load_client=_loader(api)
    )

    assert changed == 1
    with Session(engine) as session:
        instance = session.get(Instance, kubernetes_live["instance_id"])
        # History is kept: the row is stopped, not deleted.
        assert instance is not None
        assert instance.status is InstanceStatus.STOPPED
        assert instance.stopped_at is not None
        [view] = fleet_view(session, runtime="kubernetes", stale_after_seconds=30)
        assert view.current_instances == []
        assert view.healthy_instance_count == 0
        assert view.historical_instance_count == 1

    # Idempotent: the second pass changes nothing.
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 0
    )


async def test_a_stopped_row_is_not_revived_when_its_namespace_is_gone(
    engine, settings, kubernetes_live
):
    """No blind startup repair: stopped stays stopped without evidence."""
    with Session(engine) as session:
        instance = session.get(Instance, kubernetes_live["instance_id"])
        instance.status = InstanceStatus.STOPPED
        session.add(instance)
        session.commit()

    api = FakeKubernetes({})
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 0
    )
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.STOPPED


async def test_a_wrongly_stopped_row_is_restored_only_on_ready_pod_evidence(
    engine, settings, kubernetes_live
):
    with Session(engine) as session:
        instance = session.get(Instance, kubernetes_live["instance_id"])
        instance.status = InstanceStatus.STOPPED
        instance.stopped_at = datetime.now(UTC)
        session.add(instance)
        session.commit()

    api = FakeKubernetes({kubernetes_live["namespace"]: {"pods": [_pod("pod-uid-1")]}})
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 1
    )
    with Session(engine) as session:
        instance = session.get(Instance, kubernetes_live["instance_id"])
        assert instance.status is InstanceStatus.HEALTHY
        assert instance.stopped_at is None


async def test_a_replaced_pod_of_the_same_release_keeps_the_instance_healthy(
    engine, settings, kubernetes_live
):
    """Kubernetes replaces Pods; the recorded UID going away is not death.

    The row is re-pointed at the replacement so runtime logs and metrics (which
    resolve Pods by UID) keep following the live release. Live on Kind, a
    release restored before #178 kept a deleted Pod's UID and the runtime-log
    collector warned "pod ... no longer exists" on every tick.
    """
    api = FakeKubernetes(
        {
            kubernetes_live["namespace"]: {
                "pods": [_pod("pod-uid-2", labels={"rudder.workload": kubernetes_live["workload"]})]
            }
        }
    )
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 1
    )
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.HEALTHY
    assert _container(engine, kubernetes_live["instance_id"]) == "pod-uid-2"
    # Idempotent: the next tick has nothing to change.
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 0
    )


async def test_a_recorded_pod_that_still_exists_is_never_re_pointed(
    engine, settings, kubernetes_live
):
    api = FakeKubernetes(
        {
            kubernetes_live["namespace"]: {
                "pods": [
                    _pod("pod-uid-1", ready=False),
                    _pod("pod-uid-2", labels={"rudder.workload": kubernetes_live["workload"]}),
                ]
            }
        }
    )
    await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
    assert _container(engine, kubernetes_live["instance_id"]) == "pod-uid-1"


async def test_a_gone_pod_is_not_replaced_by_another_member_or_an_unready_pod(
    engine, settings, kubernetes_live
):
    api = FakeKubernetes(
        {
            kubernetes_live["namespace"]: {
                "pods": [
                    _pod("other-member", labels={"rudder.workload": "worker-1a2b3c4d"}),
                    _pod(
                        "starting",
                        labels={"rudder.workload": kubernetes_live["workload"]},
                        ready=False,
                    ),
                ]
            }
        }
    )
    await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
    assert _container(engine, kubernetes_live["instance_id"]) == "pod-uid-1"


async def test_a_pod_that_is_not_ready_is_recorded_unhealthy(engine, settings, kubernetes_live):
    api = FakeKubernetes(
        {kubernetes_live["namespace"]: {"pods": [_pod("pod-uid-1", ready=False)]}}
    )
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 1
    )
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.UNHEALTHY


async def test_workloads_gone_from_an_existing_namespace_are_recorded_stopped(
    engine, settings, kubernetes_live
):
    """Another release's Pod and a terminating Pod are not this member."""
    api = FakeKubernetes(
        {
            kubernetes_live["namespace"]: {
                "pods": [
                    _pod("other", labels={"rudder.workload": "worker-12345678"}),
                    _pod("pod-uid-1", deleting=True),
                ],
                "deployments": {"worker-12345678": 1},
            }
        }
    )
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 1
    )
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.STOPPED


async def test_a_workload_without_pods_is_unhealthy_unless_scaled_to_zero(
    engine, settings, kubernetes_live
):
    namespace = kubernetes_live["namespace"]
    wanting = FakeKubernetes({namespace: {"deployments": {kubernetes_live["workload"]: 2}}})
    assert (
        await reconcile_kubernetes_instances(
            Session(engine), settings, load_client=_loader(wanting)
        )
        == 1
    )
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.UNHEALTHY

    idle = FakeKubernetes({namespace: {"deployments": {kubernetes_live["workload"]: 0}}})
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(idle))
        == 1
    )
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.HEALTHY


async def test_a_postgres_cluster_pod_is_matched_by_its_cluster_label(
    engine, settings, kubernetes_live
):
    api = FakeKubernetes(
        {
            kubernetes_live["namespace"]: {
                "pods": [
                    _pod("cnpg-2", labels={"cnpg.io/cluster": "api", _ROLE: "replica"}),
                    _pod("cnpg-1", labels={"cnpg.io/cluster": "api", _ROLE: "primary"}),
                ],
                "clusters": ["api"],
            }
        }
    )
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 1
    )
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.HEALTHY
    # The recorded UID was gone; the cluster's primary is recorded instead.
    assert _container(engine, kubernetes_live["instance_id"]) == "cnpg-1"


async def test_an_unreachable_cluster_changes_nothing(engine, settings, kubernetes_live):
    """Uncertainty is not evidence: neither a failed client nor a failed read."""

    async def broken(settings):
        raise OSError("kubeconfig unreadable")

    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=broken) == 0
    )
    api = FakeKubernetes(fail_reads=True)
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 0
    )
    assert api.closed
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.HEALTHY


async def test_docker_runtime_never_loads_a_kubernetes_client(engine, settings, live):
    async def forbidden(settings):
        raise AssertionError("the Docker runtime must not open a cluster client")

    agent = FakeAgent(status="healthy")
    assert (
        await reconcile_instances(
            Session(engine), agent, settings, load_kubernetes=forbidden  # type: ignore[arg-type]
        )
        == 0
    )
    assert agent.calls == 1


def test_control_plane_start_no_longer_resets_instance_status():
    """The blind startup repair is gone; only observation changes status."""
    import rudder_cp.main as main
    import rudder_cp.services.monitor as monitor

    assert not hasattr(monitor, "recover_kubernetes_instance_projection")
    assert "recover_kubernetes_instance_projection" not in vars(main)


def _dir(settings: Settings):
    from pathlib import Path

    return Path(settings.traefik_dynamic_dir)


# --------------------------------------------------------------------------
# Kubernetes rows of releases that are no longer live.
# --------------------------------------------------------------------------


def _old_release(
    engine,
    kubernetes_live,
    *,
    deployment_status: DeploymentStatus = DeploymentStatus.SUPERSEDED,
    instance_status: InstanceStatus = InstanceStatus.HEALTHY,
    container_id: str = "pod-uid-old",
) -> dict:
    """A history release of the same service with a row still claiming a status."""
    august = datetime(2026, 8, 3, 9, 30)
    with Session(engine) as session:
        node = session.exec(select(Node)).one()
        deployment = Deployment(
            service_id=kubernetes_live["service_id"],
            status=deployment_status,
            commit_sha="b" * 40,
        )
        session.add(deployment)
        session.commit()
        instance = Instance(
            deployment_id=deployment.id,
            node_id=node.id,
            container_id=container_id,
            compose_service="api",
            status=instance_status,
            started_at=august,
        )
        session.add(instance)
        session.commit()
        workload = KubernetesRelease(
            namespace="", release_id=str(deployment.id), services=()
        ).resource_name("api")
        return {"instance_id": instance.id, "deployment_id": deployment.id, "workload": workload}


def _live_pods(kubernetes_live) -> list:
    return [_pod("pod-uid-1", labels={"rudder.workload": kubernetes_live["workload"]})]


async def test_a_retained_stopped_release_is_settled_stopped(engine, settings, kubernetes_live):
    """The E2E gap: rows of superseded releases stayed ``healthy`` after #172."""
    old = _old_release(engine, kubernetes_live)
    with Session(engine) as session:
        before = session.get(Instance, old["instance_id"]).model_dump()
    api = FakeKubernetes(
        {
            kubernetes_live["namespace"]: {
                "pods": _live_pods(kubernetes_live),
                # A retained release is scaled to zero, not deleted.
                "deployments": {kubernetes_live["workload"]: 1, old["workload"]: 0},
            }
        }
    )
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 1
    )
    with Session(engine) as session:
        after = session.get(Instance, old["instance_id"]).model_dump()
    assert after["status"] is InstanceStatus.STOPPED
    # Only the status of a history row changes.
    assert {key: value for key, value in after.items() if key != "status"} == {
        key: value for key, value in before.items() if key != "status"
    }
    assert _status(engine, kubernetes_live["instance_id"]) is InstanceStatus.HEALTHY
    # Idempotent.
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 0
    )


async def test_a_retired_row_is_not_kept_healthy_by_shared_or_recorded_pods(
    engine, settings, kubernetes_live
):
    """A shared stateful Pod, its recorded UID or a CNPG cluster belong to the live release."""
    old = _old_release(engine, kubernetes_live, container_id="pod-uid-stateful")
    api = FakeKubernetes(
        {
            kubernetes_live["namespace"]: {
                "pods": [
                    *_live_pods(kubernetes_live),
                    _pod("pod-uid-stateful", labels={"rudder.workload": "api"}),
                    _pod("cnpg-1", labels={"cnpg.io/cluster": "api"}),
                ],
                "stateful_sets": {"api": 1},
                "clusters": ["api"],
            }
        }
    )
    await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
    assert _status(engine, old["instance_id"]) is InstanceStatus.STOPPED


async def test_a_retired_release_whose_own_pods_run_is_recorded_from_them(
    engine, settings, kubernetes_live
):
    old = _old_release(engine, kubernetes_live, instance_status=InstanceStatus.UNREACHABLE)
    namespace = kubernetes_live["namespace"]
    running = FakeKubernetes(
        {namespace: {"pods": [_pod("old-1", labels={"rudder.workload": old["workload"]})]}}
    )
    assert (
        await reconcile_kubernetes_instances(
            Session(engine), settings, load_client=_loader(running)
        )
        >= 1
    )
    assert _status(engine, old["instance_id"]) is InstanceStatus.HEALTHY

    not_ready = FakeKubernetes(
        {
            namespace: {
                "pods": [
                    _pod("old-1", labels={"rudder.workload": old["workload"]}, ready=False)
                ]
            }
        }
    )
    await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(not_ready))
    assert _status(engine, old["instance_id"]) is InstanceStatus.UNHEALTHY


async def test_a_failed_release_row_is_stopped_when_its_namespace_is_gone(
    engine, settings, kubernetes_live
):
    old = _old_release(engine, kubernetes_live, deployment_status=DeploymentStatus.FAILED)
    api = FakeKubernetes({})
    await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
    assert _status(engine, old["instance_id"]) is InstanceStatus.STOPPED


async def test_a_draining_retired_row_only_ever_moves_to_stopped(
    engine, settings, kubernetes_live
):
    """A release being drained right now is not called healthy by the observer."""
    old = _old_release(engine, kubernetes_live, instance_status=InstanceStatus.DRAINING)
    namespace = kubernetes_live["namespace"]
    draining = FakeKubernetes(
        {
            namespace: {
                "pods": [
                    *_live_pods(kubernetes_live),
                    _pod("old-1", labels={"rudder.workload": old["workload"]}),
                ]
            }
        }
    )
    assert (
        await reconcile_kubernetes_instances(
            Session(engine), settings, load_client=_loader(draining)
        )
        == 0
    )
    assert _status(engine, old["instance_id"]) is InstanceStatus.DRAINING

    drained = FakeKubernetes({namespace: {"pods": _live_pods(kubernetes_live)}})
    assert (
        await reconcile_kubernetes_instances(
            Session(engine), settings, load_client=_loader(drained)
        )
        == 1
    )
    assert _status(engine, old["instance_id"]) is InstanceStatus.STOPPED


async def test_rows_of_a_release_in_flight_are_never_observed(engine, settings, kubernetes_live):
    """The deploy path owns a release until it reaches a terminal status."""
    candidate = _old_release(
        engine,
        kubernetes_live,
        deployment_status=DeploymentStatus.DEPLOYING,
        instance_status=InstanceStatus.STARTING,
    )
    api = FakeKubernetes({kubernetes_live["namespace"]: {"pods": _live_pods(kubernetes_live)}})
    assert (
        await reconcile_kubernetes_instances(Session(engine), settings, load_client=_loader(api))
        == 0
    )
    assert _status(engine, candidate["instance_id"]) is InstanceStatus.STARTING

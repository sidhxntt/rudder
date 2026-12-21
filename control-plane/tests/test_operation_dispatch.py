"""Manual-operation dispatch never creates another source build.

These tests exercise the durable bridge from an Operations API intent to an
existing immutable deployment.  The deploy worker is allowed to apply the
image again to reconcile Kubernetes, but it must never invoke BuildKit merely
because a user changed replicas, resources, or a schedule.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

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
    OperationKind,
    OperationStatus,
    Project,
    Service,
    ServiceOperation,
    ServiceOperationsState,
    User,
)
from rudder_cp.services import operation_dispatch, rollbacks


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path/'operations.db'}")
    SQLModel.metadata.create_all(engine)
    yield engine
    SQLModel.metadata.drop_all(engine)


def _imported_app(session: Session) -> tuple[Service, Node]:
    user = User(email="operations@example.test", password_hash="x")
    session.add(user)
    session.commit()
    project = Project(name="operations", owner_id=user.id)
    environment = Environment(project_id=project.id, name="production")
    node = Node(hostname="operations-node", ip_address="127.0.0.1")
    session.add_all((project, environment, node))
    session.commit()
    app = Service(
        environment_id=environment.id,
        name="app",
        source_repo="owner/app",
        source_branch="main",
        container_port=8080,
    )
    session.add(app)
    session.commit()
    imported = GitHubImport(
        installation_id=1,
        repository="owner/app",
        branch="main",
        compose_source="generated",
        compose_manifest="services: {}\n",
        compose_project_name="operations-test",
        project_id=project.id,
        app_service_id=app.id,
    )
    session.add(imported)
    session.commit()
    session.add(
        GitHubImportService(
            github_import_id=imported.id,
            service_id=app.id,
            compose_service="app",
            role="app",
            is_public=True,
        )
    )
    session.add(
        Domain(
            hostname="app.production.localhost",
            environment_id=environment.id,
            service_id=app.id,
            is_system=True,
        )
    )
    session.commit()
    return app, node


def test_pending_scale_queues_the_current_immutable_image_without_a_build(engine) -> None:
    with Session(engine) as session:
        app, _node = _imported_app(session)
        live = Deployment(
            service_id=app.id,
            status=DeploymentStatus.LIVE,
            image_tag="registry.local/app:immutable-sha",
            commit_sha="a" * 40,
        )
        session.add(live)
        session.commit()
        state = ServiceOperationsState(
            service_id=app.id,
            desired={"replicas": 3},
            version=1,
            pending_reconciliation=True,
        )
        operation = ServiceOperation(
            service_id=app.id,
            kind=OperationKind.SCALE,
            status=OperationStatus.PENDING,
            requested={"replicas": 3},
        )
        session.add_all((state, operation))
        session.commit()

        queued = operation_dispatch.queue_pending_operation_reconciliations(session)
        assert len(queued) == 1
        candidate = session.get(Deployment, queued[0])
        assert candidate is not None
        assert candidate.status is DeploymentStatus.QUEUED
        assert candidate.image_tag == "registry.local/app:immutable-sha"
        assert candidate.commit_sha == "a" * 40
        # It is a release row only; no source build metadata is invented.
        assert len(session.exec(select(Deployment)).all()) == 2


@pytest.mark.asyncio
async def test_pending_rollback_repoints_a_healthy_immutable_release_without_building(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(engine) as session:
        app, node = _imported_app(session)
        source = Deployment(
            service_id=app.id,
            status=DeploymentStatus.SUPERSEDED,
            image_tag="registry.local/app:old",
        )
        current = Deployment(
            service_id=app.id,
            status=DeploymentStatus.LIVE,
            image_tag="registry.local/app:new",
        )
        session.add_all((source, current))
        session.commit()
        session.add(
            Instance(
                deployment_id=source.id,
                node_id=node.id,
                container_id="old-healthy",
                status=InstanceStatus.HEALTHY,
            )
        )
        session.add(
            ServiceOperationsState(
                service_id=app.id,
                desired={},
                version=1,
                pending_reconciliation=True,
            )
        )
        session.add(
            ServiceOperation(
                service_id=app.id,
                kind=OperationKind.ROLLBACK,
                status=OperationStatus.PENDING,
                requested={"deployment_id": str(source.id)},
            )
        )
        session.commit()

        render = AsyncMock()
        monkeypatch.setattr("rudder_cp.services.rollbacks.traefik.render_all", render)
        assert await operation_dispatch.reconcile_pending_rollbacks(
            session, settings=Settings(secret_keys="")
        ) == 1
        session.refresh(source)
        session.refresh(current)
        operation = session.exec(select(ServiceOperation)).one()
        assert source.status is DeploymentStatus.LIVE
        assert current.status is DeploymentStatus.SUPERSEDED
        assert operation.status is OperationStatus.HEALTHY
        assert operation.observed["mechanism"] == "immutable_route_restore"
        assert len(session.exec(select(Deployment)).all()) == 2
        render.assert_awaited_once()


@pytest.mark.asyncio
async def test_kubernetes_rollback_repoints_only_the_stable_ingress(
    engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Kubernetes rollback must switch the existing route without rebuilding."""
    with Session(engine) as session:
        app, node = _imported_app(session)
        source = Deployment(
            service_id=app.id,
            status=DeploymentStatus.SUPERSEDED,
            image_tag="registry.local/app:old",
        )
        current = Deployment(
            service_id=app.id,
            status=DeploymentStatus.LIVE,
            image_tag="registry.local/app:new",
        )
        session.add_all((source, current))
        session.commit()
        session.add(
            Instance(
                deployment_id=source.id,
                node_id=node.id,
                container_id="old-healthy",
                status=InstanceStatus.HEALTHY,
            )
        )
        session.commit()

        class FakeKubernetesApi:
            def __init__(self) -> None:
                self.routes = []
                self.calls = []
                self.closed = False

            async def scale_release(self, namespace, release_id, *, running) -> int:
                self.calls.append(("scale", release_id, running))
                return 1

            async def wait_release_ready(self, namespace, release_id, **_kwargs) -> None:
                self.calls.append(("ready", release_id))

            async def delete_release(self, namespace, release_id) -> None:
                self.calls.append(("delete", release_id))

            async def promote_public_service(self, namespace, spec) -> None:
                self.calls.append(("route", spec.name))
                self.routes.append((namespace, spec))

            async def close(self) -> None:
                self.closed = True

        api = FakeKubernetesApi()

        async def load_kubernetes_client(*_args, **_kwargs):
            return api

        render = AsyncMock()
        monkeypatch.setattr(
            "rudder_cp.services.rollbacks.load_kubernetes_client",
            load_kubernetes_client,
        )
        monkeypatch.setattr("rudder_cp.services.rollbacks.traefik.render_all", render)

        restored = await rollbacks.restore_immutable_deployment(
            session,
            deployment_id=source.id,
            settings=Settings(runtime="kubernetes", secret_keys=""),
        )

        assert restored.id == source.id
        assert source.status is DeploymentStatus.LIVE
        assert current.status is DeploymentStatus.SUPERSEDED
        assert api.closed is True
        assert len(api.routes) == 1
        namespace, route = api.routes[0]
        assert namespace.startswith("rudder-")
        assert route.host == "app.production.localhost"
        assert route.name == "route-app"
        assert route.backend_service_name == f"app-{str(source.id)[:8]}"
        assert route.backend_port == 8080
        render.assert_not_awaited()
        # The stopped release is restarted and ready before traffic moves.
        assert api.calls[:3] == [
            ("scale", str(source.id), True),
            ("ready", str(source.id)),
            ("route", "route-app"),
        ]


def _pending(session: Session, service: Service, kind: OperationKind, requested: dict):
    state = ServiceOperationsState(service_id=service.id, version=1, pending_reconciliation=True)
    operation = ServiceOperation(
        service_id=service.id, kind=kind, status=OperationStatus.PENDING, requested=requested
    )
    session.add_all((state, operation))
    session.commit()
    if kind is OperationKind.BACKUP:
        state.desired = {"backups": {**requested, "operation_id": str(operation.id)}}
        session.add(state)
        session.commit()
    return state, operation


def test_pending_operation_of_a_standalone_service_is_kept_on_kubernetes(engine) -> None:
    """A directly created service is released, so its intent reconciles.

    Only a standalone service the runtime refuses to release (here: its
    Kubernetes name collides with a member of an imported graph) is failed.
    """
    with Session(engine) as session:
        app, _node = _imported_app(session)
        standalone = Service(environment_id=app.environment_id, name="postgres")
        child = Service(environment_id=app.environment_id, name="queue-worker")
        clashing = Service(environment_id=app.environment_id, name="worker")
        session.add_all((standalone, child, clashing))
        session.commit()
        imported = session.exec(select(GitHubImport)).one()
        session.add(
            GitHubImportService(
                github_import_id=imported.id,
                service_id=child.id,
                compose_service="worker",
                role="worker",
            )
        )
        session.commit()
        state, operation = _pending(
            session, standalone, OperationKind.BACKUP, {"retention_days": 7}
        )
        _clash_state, clash_op = _pending(session, clashing, OperationKind.SCALE, {"replicas": 2})

        failed = operation_dispatch.fail_unreconcilable_operations(
            session, settings=Settings(runtime="kubernetes", secret_keys="")
        )

        assert failed == 1
        session.refresh(operation)
        session.refresh(state)
        session.refresh(clash_op)
        assert operation.status is OperationStatus.PENDING
        assert state.pending_reconciliation is True
        assert clash_op.status is OperationStatus.FAILED
        assert "already uses the Kubernetes name 'worker'" in (clash_op.error_message or "")


def test_pending_standalone_intent_queues_its_own_immutable_release(engine) -> None:
    """On Kubernetes a standalone service is its own release owner."""
    with Session(engine) as session:
        app, _node = _imported_app(session)
        standalone = Service(
            environment_id=app.environment_id,
            name="whoami",
            container_port=80,
            build_config={"managed_image": "traefik/whoami:v1.10"},
        )
        session.add(standalone)
        session.commit()
        session.add(
            Deployment(
                service_id=standalone.id,
                status=DeploymentStatus.LIVE,
                image_tag="traefik/whoami:v1.10",
            )
        )
        session.commit()
        _pending(session, standalone, OperationKind.SCALE, {"replicas": 2})

        docker = operation_dispatch.queue_pending_operation_reconciliations(
            session, settings=Settings(runtime="docker", secret_keys="")
        )
        queued = operation_dispatch.queue_pending_operation_reconciliations(
            session, settings=Settings(runtime="kubernetes", secret_keys="")
        )

        assert docker == []
        assert len(queued) == 1
        candidate = session.get(Deployment, queued[0])
        assert candidate is not None
        assert candidate.service_id == standalone.id
        assert candidate.image_tag == "traefik/whoami:v1.10"
        assert candidate.status is DeploymentStatus.QUEUED
        # Labelled, so the deploy history does not show an unexplained
        # duplicate of the live commit.
        assert candidate.reason == "operations"


@pytest.mark.parametrize(
    "kind",
    [OperationKind.BACKUP, OperationKind.READ_REPLICA, OperationKind.STORAGE],
)
def test_data_operations_never_queue_an_application_release_on_kubernetes(
    engine, kind
) -> None:
    """Backups, read replicas and storage are reconciled in place instead."""
    with Session(engine) as session:
        app, _node = _imported_app(session)
        postgres = Service(environment_id=app.environment_id, name="postgres")
        session.add(postgres)
        session.commit()
        session.add(
            Deployment(
                service_id=postgres.id,
                status=DeploymentStatus.LIVE,
                image_tag="postgres:16-alpine",
            )
        )
        session.commit()
        _pending(session, postgres, kind, {"retention_days": 7})

        queued = operation_dispatch.queue_pending_operation_reconciliations(
            session, settings=Settings(runtime="kubernetes", secret_keys="")
        )

        assert queued == []
        assert len(session.exec(select(Deployment)).all()) == 1


def test_docker_runtime_fails_pending_intent_instead_of_redeploying_forever(engine) -> None:
    with Session(engine) as session:
        app, _node = _imported_app(session)
        session.add(
            Deployment(
                service_id=app.id,
                status=DeploymentStatus.LIVE,
                image_tag="registry.local/app:immutable-sha",
            )
        )
        session.commit()
        state, operation = _pending(session, app, OperationKind.SCALE, {"replicas": 3})

        failed = operation_dispatch.fail_unreconcilable_operations(
            session, settings=Settings(runtime="docker", secret_keys="")
        )
        queued = operation_dispatch.queue_pending_operation_reconciliations(session)

        assert failed == 1
        assert queued == []
        session.refresh(operation)
        session.refresh(state)
        assert operation.status is OperationStatus.FAILED
        assert "Docker runtime" in (operation.error_message or "")
        assert state.pending_reconciliation is False

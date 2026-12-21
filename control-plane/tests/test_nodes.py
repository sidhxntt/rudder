"""Node registration and heartbeat state are the Phase 2 control-plane boundary."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings
from rudder_cp.db import get_session
from rudder_cp.models import Deployment, GitHubImport, Instance, Node
from rudder_cp.models.base import DeploymentStatus
from rudder_cp.models.base import InstanceStatus as ModelInstanceStatus
from rudder_cp.routers import nodes as nodes_router
from rudder_cp.routers.nodes import list_nodes
from rudder_cp.schemas.nodes import ContainerState, InstanceStatus
from rudder_cp.services.nodes import (
    UnknownNodeError,
    fleet_view,
    process_heartbeat,
    register_node,
)


def test_registration_records_the_reachable_agent_address_and_heartbeat_state() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            node = register_node(
                session,
                "node-a",
                ip_address="10.42.0.4",
                cpu_total=4,
                memory_total_mb=8192,
            )
            assert node.ip_address == "10.42.0.4"

            process_heartbeat(
                session,
                "node-a",
                [
                    ContainerState(
                        id="container-a",
                        name="rudder-app-a",
                        status=InstanceStatus.HEALTHY,
                        docker_status="running",
                        labels={"rudder.deployment": "deployment-a"},
                    )
                ],
            )
            session.refresh(node)
            assert node.last_heartbeat_at is not None
            assert node.reported_state == {
                "containers": [
                    {
                        "id": "container-a",
                        "name": "rudder-app-a",
                        "status": "healthy",
                        "docker_status": "running",
                        "docker_health": None,
                        "exit_code": None,
                        "started_at": None,
                        "ip_address": None,
                        "image": None,
                        "labels": {"rudder.deployment": "deployment-a"},
                    }
                ]
            }
    finally:
        SQLModel.metadata.drop_all(engine)


def test_heartbeat_matches_compose_short_container_ids_and_restores_live_health() -> None:
    """Docker heartbeats use full IDs while Compose persists its 12-char form."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            node = register_node(
                session,
                "node-a",
                ip_address="10.42.0.4",
                cpu_total=4,
                memory_total_mb=8192,
            )
            node.cpu_allocated = 4
            node.memory_allocated_mb = 4096
            session.add(node)
            session.commit()
            deployment = Deployment(service_id=uuid.uuid4(), status=DeploymentStatus.LIVE)
            session.add(deployment)
            session.commit()
            instance = Instance(
                deployment_id=deployment.id,
                node_id=node.id,
                container_id="0123456789ab",
                status=ModelInstanceStatus.UNREACHABLE,
            )
            session.add(instance)
            session.commit()

            process_heartbeat(
                session,
                "node-a",
                [
                    ContainerState(
                        id="0123456789ab" + "c" * 52,
                        name="rudder-app-a",
                        status=InstanceStatus.STARTING,
                        docker_status="running",
                    )
                ],
            )

            session.refresh(instance)
            assert instance.status == ModelInstanceStatus.HEALTHY
            session.refresh(node)
            assert node.cpu_allocated == 0
            assert node.memory_allocated_mb == 0
    finally:
        SQLModel.metadata.drop_all(engine)


@pytest.mark.asyncio
async def test_list_nodes_includes_instances_without_duplicate_schema_fields() -> None:
    """Regression test for the authenticated dashboard's GET /nodes response."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add(Node(hostname="node-a", ip_address="10.42.0.4"))
            session.commit()

            response = await list_nodes(session, object())

            assert len(response) == 1
            assert response[0].hostname == "node-a"
            assert response[0].instances == []
            # Registered but never heartbeated: not reported healthy.
            assert response[0].status == "healthy"
            assert response[0].effective_status == "stale"
    finally:
        SQLModel.metadata.drop_all(engine)


# --- fleet honesty: computed liveness and current instances -------------------

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _fleet_fixture(session: Session, *, heartbeat_age_seconds: int | None) -> dict[str, object]:
    """One agent node with a mix of current and historical instance rows."""
    node = Node(
        hostname="localhost",
        ip_address="127.0.0.1",
        last_heartbeat_at=(
            _NOW - timedelta(seconds=heartbeat_age_seconds)
            if heartbeat_age_seconds is not None
            else None
        ),
    )
    imported_app = uuid.uuid4()
    loose_app = uuid.uuid4()
    session.add(node)
    session.add(
        GitHubImport(
            installation_id=1,
            repository="owner/app",
            branch="main",
            compose_source="generated",
            compose_manifest="services: {}\n",
            compose_project_name="fleet-test",
            project_id=uuid.uuid4(),
            app_service_id=imported_app,
        )
    )
    imported_live = Deployment(service_id=imported_app, status=DeploymentStatus.LIVE)
    imported_old = Deployment(service_id=imported_app, status=DeploymentStatus.SUPERSEDED)
    loose_live = Deployment(service_id=loose_app, status=DeploymentStatus.LIVE)
    session.add_all((imported_live, imported_old, loose_live))
    session.commit()
    healthy = ModelInstanceStatus.HEALTHY
    rows = [
        (imported_live, healthy),
        (imported_live, ModelInstanceStatus.STARTING),
        (imported_live, ModelInstanceStatus.STOPPED),  # terminal: history
        (imported_old, healthy),  # superseded release: history
        (loose_live, healthy),  # not an imported graph
    ]
    for deployment, status in rows:
        session.add(Instance(deployment_id=deployment.id, node_id=node.id, status=status))
    session.commit()
    return {"node": node}


@pytest.mark.parametrize(
    ("age", "expected"),
    (
        (5, "healthy"),
        (30, "healthy"),
        (31, "stale"),
        (60 * 60 * 24 * 120, "stale"),
        (None, "stale"),
    ),
)
def test_a_node_with_an_old_heartbeat_is_reported_stale_not_healthy(
    age: int | None, expected: str
) -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _fleet_fixture(session, heartbeat_age_seconds=age)
            [view] = fleet_view(session, runtime="docker", stale_after_seconds=30, now=_NOW)
            assert view.node.status.value == "healthy"  # the stored row is not rewritten
            assert view.effective_status == expected
            assert view.heartbeat_age_seconds == age
    finally:
        SQLModel.metadata.drop_all(engine)


def test_docker_fleet_counts_only_current_instances_and_none_healthy_when_stale() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _fleet_fixture(session, heartbeat_age_seconds=5)
            [fresh] = fleet_view(session, runtime="docker", stale_after_seconds=30, now=_NOW)
            assert fresh.role == "workload_host"
            # Docker runs every live release, imported or not.
            assert len(fresh.current_instances) == 3
            assert fresh.healthy_instance_count == 2
            assert fresh.historical_instance_count == 2

            later = _NOW + timedelta(days=120)
            [stale] = fleet_view(session, runtime="docker", stale_after_seconds=30, now=later)
            assert stale.effective_status == "stale"
            # Nothing has confirmed those containers since heartbeats stopped.
            assert stale.healthy_instance_count == 0
    finally:
        SQLModel.metadata.drop_all(engine)


def test_kubernetes_fleet_marks_the_docker_agent_local_and_ignores_docker_era_rows() -> None:
    """Regression: Kind showed `localhost` healthy with stale 12/27 instances."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _fleet_fixture(session, heartbeat_age_seconds=60 * 60 * 24 * 120)
            [view] = fleet_view(session, runtime="kubernetes", stale_after_seconds=30, now=_NOW)
            assert view.role == "local_agent"
            assert view.effective_status == "stale"
            # Only the imported graph's live release is current; Kubernetes,
            # not the agent heartbeat, owns that Pod accounting.
            assert len(view.current_instances) == 2
            assert view.healthy_instance_count == 1
            assert view.historical_instance_count == 3
    finally:
        SQLModel.metadata.drop_all(engine)


def test_managed_cluster_accounting_node_is_labelled_accounting_only() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add(
                Node(
                    hostname="gke-runtime",
                    ip_address="0.0.0.0",
                    reported_state={"runtime": "kubernetes", "accounting_only": True},
                )
            )
            session.commit()
            [view] = fleet_view(session, runtime="kubernetes", stale_after_seconds=30, now=_NOW)
            assert view.role == "accounting_only"
            assert view.effective_status == "healthy"
    finally:
        SQLModel.metadata.drop_all(engine)


@pytest.mark.asyncio
async def test_list_nodes_reports_computed_status_and_counts() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            _fleet_fixture(session, heartbeat_age_seconds=60 * 60 * 24 * 120)
            settings = Settings(_env_file=None, runtime="kubernetes")  # type: ignore[call-arg]
            [node] = await list_nodes(session, object(), settings)
            assert node.status == "healthy"
            assert node.effective_status == "stale"
            assert node.role == "local_agent"
            assert node.stale_after_seconds == 30
            assert node.current_instance_count == 2 == len(node.instances)
            assert node.healthy_instance_count == 1
            assert node.historical_instance_count == 3
    finally:
        SQLModel.metadata.drop_all(engine)


# --- agent shared-secret authentication ---------------------------------------


def _agent_auth_client(monkeypatch: pytest.MonkeyPatch, **settings_overrides: str) -> TestClient:
    """A minimal app exercising only the agent-secret dependency."""
    for name in ("RUDDER_AGENT_SHARED_SECRET", "RUDDER_BASE_DOMAIN", "RUDDER_TLS_MODE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, **settings_overrides)  # type: ignore[call-arg]
    monkeypatch.setattr(nodes_router, "get_settings", lambda: settings)

    app = FastAPI()

    @app.post("/probe", dependencies=[Depends(nodes_router.verify_agent_secret)])
    async def probe() -> dict[str, bool]:
        return {"ok": True}

    return TestClient(app)


def _probe(client: TestClient, secret: str | bytes | None) -> int:
    headers = {} if secret is None else {"X-Rudder-Agent-Secret": secret}
    return client.post("/probe", headers=headers).status_code


def test_agent_secret_accepts_the_configured_value(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _agent_auth_client(monkeypatch, agent_shared_secret="a-long-unique-agent-secret")
    assert _probe(client, "a-long-unique-agent-secret") == 200


@pytest.mark.parametrize(
    "sent",
    [
        "wrong",
        "",
        "a-long-unique-agent-secre",
        "a-long-unique-agent-secretX",
        # Raw latin-1 bytes: Starlette decodes them to a non-ASCII str, which
        # str-based compare_digest would turn into a 500 instead of a 401.
        b"s\xe9cret",
    ],
)
def test_agent_secret_rejects_a_wrong_value(
    monkeypatch: pytest.MonkeyPatch, sent: str | bytes
) -> None:
    client = _agent_auth_client(monkeypatch, agent_shared_secret="a-long-unique-agent-secret")
    assert _probe(client, sent) == 401


def test_agent_secret_rejects_a_missing_header(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _agent_auth_client(monkeypatch, agent_shared_secret="")
    assert _probe(client, None) == 422


@pytest.mark.parametrize("configured", ["", "   "])
def test_empty_configured_secret_is_rejected_on_a_public_deployment(
    monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    client = _agent_auth_client(
        monkeypatch, agent_shared_secret=configured, base_domain="rudder.example.com"
    )
    # Even a header that matches the empty value exactly must not authenticate.
    assert _probe(client, configured) == 401
    assert _probe(client, "anything") == 401


def test_empty_configured_secret_still_requires_a_match_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local Compose ships the secret blank on both sides; keep that working,
    but any non-empty guess must still fail."""
    client = _agent_auth_client(monkeypatch, agent_shared_secret="")
    assert _probe(client, "") == 200
    assert _probe(client, "secret") == 401


def test_agent_secret_rejection_names_the_setting_and_never_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent logs this detail, so it must say what to fix. A wrong secret
    and an unset one must look identical to the caller."""
    wrong = _agent_auth_client(monkeypatch, agent_shared_secret="a-long-unique-agent-secret")
    response = wrong.post("/probe", headers={"X-Rudder-Agent-Secret": "guess"})
    assert response.status_code == 401
    detail = response.json()["detail"]
    assert detail == nodes_router.INVALID_AGENT_SECRET_DETAIL
    assert "RUDDER_AGENT_SHARED_SECRET" in detail
    assert "a-long-unique-agent-secret" not in detail

    unset = _agent_auth_client(
        monkeypatch, agent_shared_secret="", base_domain="rudder.example.com"
    )
    response = unset.post("/probe", headers={"X-Rudder-Agent-Secret": ""})
    assert response.status_code == 401
    assert response.json()["detail"] == detail


# --- unknown-node heartbeat ----------------------------------------------------


def test_heartbeat_from_an_unknown_node_raises() -> None:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            with pytest.raises(UnknownNodeError) as raised:
                process_heartbeat(session, "never-registered", [])
            assert raised.value.hostname == "never-registered"
            # Nothing is invented: a heartbeat carries no capacity.
            assert session.exec(select(Node)).all() == []
    finally:
        SQLModel.metadata.drop_all(engine)


def _nodes_api_client(monkeypatch: pytest.MonkeyPatch, secret: str) -> TestClient:
    for name in ("RUDDER_AGENT_SHARED_SECRET", "RUDDER_BASE_DOMAIN", "RUDDER_TLS_MODE"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None, agent_shared_secret=secret)  # type: ignore[call-arg]
    monkeypatch.setattr(nodes_router, "get_settings", lambda: settings)
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)

    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app = FastAPI()
    app.include_router(nodes_router.router)
    app.dependency_overrides[get_session] = session_override
    return TestClient(app)


def test_heartbeat_endpoint_answers_404_for_an_unknown_node_then_204_after_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a control-plane database reset the agent must learn to re-register."""
    secret = "a-long-unique-agent-secret"
    client = _nodes_api_client(monkeypatch, secret)
    headers = {"X-Rudder-Agent-Secret": secret}
    heartbeat = {"hostname": "node-a", "containers": []}

    response = client.post("/nodes/heartbeat", json=heartbeat, headers=headers)
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail == nodes_router.UNKNOWN_NODE_DETAIL.format(hostname="node-a")
    assert "POST /nodes/register" in detail
    assert secret not in detail

    registered = client.post(
        "/nodes/register",
        json={
            "hostname": "node-a",
            "ip_address": "10.0.0.5",
            "cpu_total": 2,
            "memory_total_mb": 2048,
        },
        headers=headers,
    )
    assert registered.status_code == 204
    assert client.post("/nodes/heartbeat", json=heartbeat, headers=headers).status_code == 204


def test_unknown_node_heartbeat_still_requires_the_shared_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Authentication runs first: without the secret a caller cannot learn
    which hostnames are registered."""
    client = _nodes_api_client(monkeypatch, "a-long-unique-agent-secret")
    response = client.post(
        "/nodes/heartbeat",
        json={"hostname": "node-a", "containers": []},
        headers={"X-Rudder-Agent-Secret": "guess"},
    )
    assert response.status_code == 401
    assert response.json()["detail"] == nodes_router.INVALID_AGENT_SECRET_DETAIL

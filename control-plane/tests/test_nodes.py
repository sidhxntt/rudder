"""Node registration and heartbeat state are the Phase 2 control-plane boundary."""

import uuid

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, create_engine

from rudder_cp.config import Settings
from rudder_cp.models import Deployment, Instance, Node
from rudder_cp.models.base import DeploymentStatus
from rudder_cp.models.base import InstanceStatus as ModelInstanceStatus
from rudder_cp.routers import nodes as nodes_router
from rudder_cp.routers.nodes import list_nodes
from rudder_cp.schemas.nodes import ContainerState, InstanceStatus
from rudder_cp.services.nodes import process_heartbeat, register_node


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

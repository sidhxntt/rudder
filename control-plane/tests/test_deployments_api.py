"""Deployment endpoints and the GitHub webhook.

The webhook is the one endpoint on this service that an unauthenticated
stranger can reach, so most of what is asserted here is about refusing them.
"""

import asyncio
import hashlib
import hmac
import json
from collections.abc import Iterator
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings, get_settings
from rudder_cp.db import get_session
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Environment,
    GitHubImport,
    GitHubImportService,
    Instance,
    InstanceStatus,
    Node,
    Project,
    Service,
    User,
)
from rudder_cp.routers import deployments as deployments_router
from rudder_cp.routers import webhooks as webhooks_router
from rudder_cp.routers.auth import get_current_user
from rudder_cp.schemas.common import install_error_handlers
from rudder_cp.services import rollbacks
from rudder_cp.services.imports import AddonProposal, provision_import

SECRET = "hook-secret"


@pytest.fixture(name="engine")
def engine_fixture() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    yield engine
    SQLModel.metadata.drop_all(engine)


@pytest.fixture(name="seed")
def seed_fixture(engine: Engine) -> dict[str, str]:
    with Session(engine) as session:
        user = User(email="a@b.c", password_hash="x")
        session.add(user)
        session.commit()
        project = Project(name="shop", owner_id=user.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name="production")
        node = Node(hostname="localhost", ip_address="127.0.0.1")
        session.add(environment)
        session.add(node)
        session.commit()
        with_repo = Service(
            environment_id=environment.id,
            name="api",
            source_repo="me/shop-api",
            source_branch="main",
        )
        without_repo = Service(environment_id=environment.id, name="db")
        session.add(with_repo)
        session.add(without_repo)
        session.commit()
        return {
            "owner": str(user.id),
            "service": str(with_repo.id),
            "no_repo": str(without_repo.id),
            "node": str(node.id),
        }


@pytest.fixture(name="client")
def client_fixture(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, seed: dict[str, str]
) -> Iterator[TestClient]:
    from rudder_cp import config
    from rudder_cp.routers import webhooks

    settings = Settings(secret_keys="", github_webhook_secret=SECRET)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(webhooks, "get_settings", lambda: settings)
    monkeypatch.setattr(webhooks, "get_engine", lambda: engine)

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(deployments_router.router)
    app.include_router(webhooks_router.router)

    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_current_user] = lambda: User(
        id=UUID(seed["owner"]), email="a@b.c", password_hash="x"
    )
    with TestClient(app) as client:
        yield client


def _push(repo: str = "me/shop-api", branch: str = "main", sha: str = "a" * 40) -> bytes:
    return json.dumps(
        {"repository": {"full_name": repo}, "ref": f"refs/heads/{branch}", "after": sha}
    ).encode()


def _sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ deployments


def test_deploy_queues_and_returns_202(client: TestClient, seed: dict[str, str]) -> None:
    response = client.post(f"/services/{seed['service']}/deploy", json={})
    assert response.status_code == 202
    assert response.json()["status"] == "queued"


def test_deploy_accepts_an_explicit_sha(client: TestClient, seed: dict[str, str]) -> None:
    response = client.post(f"/services/{seed['service']}/deploy", json={"commit_sha": "b" * 40})
    assert response.json()["commit_sha"] == "b" * 40


def test_deploy_rejects_an_overlong_explicit_sha_before_database_write(
    client: TestClient, seed: dict[str, str]
) -> None:
    response = client.post(f"/services/{seed['service']}/deploy", json={"commit_sha": "b" * 41})
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"
    assert response.json()["details"]["errors"][0]["type"] == "string_too_long"


def test_deploying_a_service_with_no_repo_is_a_readable_422(
    client: TestClient, seed: dict[str, str]
) -> None:
    response = client.post(f"/services/{seed['no_repo']}/deploy", json={})
    assert response.status_code == 422
    assert response.json()["code"] == "no_source_repo"


def test_deploying_a_compose_child_points_to_its_owning_release(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    with Session(engine) as session:
        child = session.get(Service, UUID(seed["no_repo"]))
        assert child is not None
        child.build_config = {"managed_by_service_id": seed["service"]}
        session.add(child)
        session.commit()

    response = client.post(f"/services/{seed['no_repo']}/deploy", json={})

    assert response.status_code == 422
    assert response.json()["code"] == "managed_by_compose"
    assert response.json()["details"]["release_service_id"] == seed["service"]


def test_kubernetes_runtime_queues_a_directly_created_service(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    """A service created without a GitHub import is released on Kubernetes too."""
    settings = Settings(secret_keys="", runtime="kubernetes")
    client.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]

    response = client.post(f"/services/{seed['service']}/deploy", json={})

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "queued"


def test_kubernetes_runtime_refuses_a_name_that_collides_with_an_imported_member(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    """Two services must not share a Kubernetes name in one environment namespace."""
    with Session(engine) as session:
        api = session.get(Service, UUID(seed["service"]))
        assert api is not None
        environment = session.get(Environment, api.environment_id)
        assert environment is not None
        app = Service(environment_id=environment.id, name="shop", source_repo="me/shop")
        child = Service(environment_id=environment.id, name="shop-api-member")
        session.add_all((app, child))
        session.commit()
        imported = GitHubImport(
            installation_id=1,
            repository="me/shop",
            branch="main",
            compose_source="repository",
            compose_manifest="services: {}",
            compose_project_name="rudder-shop",
            project_id=environment.project_id,
            app_service_id=app.id,
        )
        session.add(imported)
        session.commit()
        session.add(
            GitHubImportService(
                github_import_id=imported.id,
                service_id=child.id,
                compose_service="api",
                role="web",
            )
        )
        session.commit()
    settings = Settings(secret_keys="", runtime="kubernetes")
    client.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]

    response = client.post(f"/services/{seed['service']}/deploy", json={})

    assert response.status_code == 422
    assert response.json()["code"] == "kubernetes_service_name_conflict"
    assert "'api'" in response.json()["message"]
    assert response.json()["details"] == {"service_id": seed["service"], "runtime": "kubernetes"}
    with Session(engine) as session:
        assert session.exec(select(Deployment)).all() == []


def test_kubernetes_runtime_still_queues_an_imported_application(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    with Session(engine) as session:
        service = session.get(Service, UUID(seed["service"]))
        assert service is not None
        environment = session.get(Environment, service.environment_id)
        assert environment is not None
        session.add(
            GitHubImport(
                installation_id=1,
                repository="me/shop-api",
                branch="main",
                compose_source="repository",
                compose_manifest="services: {}",
                compose_project_name="rudder-shop-api",
                project_id=environment.project_id,
                app_service_id=service.id,
            )
        )
        session.commit()
    settings = Settings(secret_keys="", runtime="kubernetes")
    client.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]

    response = client.post(f"/services/{seed['service']}/deploy", json={})

    assert response.status_code == 202
    assert response.json()["status"] == "queued"


def test_deploying_an_unknown_service_is_404(client: TestClient) -> None:
    response = client.post(f"/services/{uuid4()}/deploy", json={})
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_deploy_hides_a_service_owned_by_another_user(
    client: TestClient, engine: Engine
) -> None:
    """A caller cannot queue a release against another user's service ID."""
    with Session(engine) as session:
        other = User(email="other@example.test", password_hash="x")
        session.add(other)
        session.commit()
        project = Project(name="other-project", owner_id=other.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name="production")
        session.add(environment)
        session.commit()
        private_service = Service(
            environment_id=environment.id,
            name="private-api",
            source_repo="other/private-api",
        )
        session.add(private_service)
        session.commit()
        private_service_id = private_service.id

    response = client.post(f"/services/{private_service_id}/deploy", json={})

    assert response.status_code == 404


def test_fetching_an_unknown_deployment_is_404(client: TestClient) -> None:
    response = client.get(f"/deployments/{uuid4()}")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_deployments_are_listed_newest_first(client: TestClient, seed: dict[str, str]) -> None:
    first = client.post(f"/services/{seed['service']}/deploy", json={}).json()["id"]
    second = client.post(f"/services/{seed['service']}/deploy", json={}).json()["id"]
    listed = [d["id"] for d in client.get(f"/services/{seed['service']}/deployments").json()]
    assert listed[0] == second and first in listed


def test_rollback_repoints_to_a_healthy_immutable_release_without_creating_a_deploy(
    client: TestClient, engine: Engine, seed: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restore changes the live pointer; it never queues a build."""
    render = AsyncMock()
    monkeypatch.setattr(rollbacks.traefik, "render_all", render)
    with Session(engine) as session:
        source = Deployment(
            service_id=UUID(seed["service"]),
            status=DeploymentStatus.SUPERSEDED,
            image_tag="registry.local/shop-api:immutable-sha",
            commit_sha="c" * 40,
        )
        session.add(source)
        current = Deployment(
            service_id=UUID(seed["service"]),
            status=DeploymentStatus.LIVE,
            image_tag="registry.local/shop-api:newer-sha",
        )
        session.add(current)
        session.commit()
        source_id = source.id
        current_id = current.id
        session.add(
            Instance(
                deployment_id=source.id,
                node_id=UUID(seed["node"]),
                container_id="source-container",
                status=InstanceStatus.HEALTHY,
            )
        )
        session.commit()

    response = client.post(f"/deployments/{source_id}/rollback", json={})

    assert response.status_code == 202
    restored = response.json()
    assert restored["id"] == str(source_id)
    assert restored["service_id"] == seed["service"]
    assert restored["status"] == "live"
    assert restored["image_tag"] == "registry.local/shop-api:immutable-sha"
    assert restored["commit_sha"] == "c" * 40
    render.assert_awaited_once()
    with Session(engine) as session:
        assert session.get(Deployment, source_id).status is DeploymentStatus.LIVE
        assert session.get(Deployment, current_id).status is DeploymentStatus.SUPERSEDED
        assert len(session.exec(select(Deployment)).all()) == 2


def test_a_compose_child_lists_its_owner_release_history(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    """Compose children inherit the owner release state and its build-log id."""
    owner_id = UUID(seed["service"])
    child_id = UUID(seed["no_repo"])
    with Session(engine) as session:
        owner = session.get(Service, owner_id)
        assert owner is not None
        environment = session.get(Environment, owner.environment_id)
        assert environment is not None
        child = session.get(Service, child_id)
        assert child is not None
        child.build_config = {"managed_by_service_id": str(owner_id)}
        record = GitHubImport(
            installation_id=42,
            repository="acme/shop",
            branch="main",
            compose_source="repository",
            compose_manifest="services: {}",
            compose_project_name="rudder-shop",
            project_id=environment.project_id,
            app_service_id=owner_id,
        )
        session.add(record)
        session.flush()
        session.add(
            GitHubImportService(
                github_import_id=record.id,
                service_id=child_id,
                compose_service="worker",
                role="worker",
                is_public=False,
            )
        )
        deployment = Deployment(service_id=owner_id, status=DeploymentStatus.BUILDING)
        session.add(deployment)
        session.commit()
        deployment_id = deployment.id

    response = client.get(f"/services/{child_id}/deployments")

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": str(deployment_id),
            "service_id": str(owner_id),
            "status": "building",
            "image_tag": None,
            "commit_sha": None,
            "error_message": None,
            "reason": None,
            "created_at": response.json()[0]["created_at"],
            "became_live_at": None,
            "pruned_at": None,
        }
    ]


def test_a_managed_catalog_addon_lists_its_owner_release_history(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generated databases share the app release just like Compose children."""
    monkeypatch.setenv("RUDDER_SECRET_KEYS", Fernet.generate_key().decode())
    get_settings.cache_clear()
    with Session(engine) as session:
        session.add(User(email="catalog-owner@example.com", password_hash="x"))
        session.commit()
        result = asyncio.run(
            provision_import(
                session,
                installation_id=42,
                repository="acme/catalog-api",
                branch="main",
                selected_addons={"postgres"},
                proposal=AddonProposal(
                    is_node_app=True,
                    addons=("postgres",),
                    externally_managed=(),
                ),
            )
        )
        addon = session.exec(select(Service).where(Service.name == "postgres")).one()
        deployment = session.exec(
            select(Deployment).where(Deployment.service_id == result.app_service_id)
        ).one()

    response = client.get(f"/services/{addon.id}/deployments")

    assert response.status_code == 200
    assert response.json()[0]["id"] == str(deployment.id)
    assert response.json()[0]["service_id"] == str(result.app_service_id)
    get_settings.cache_clear()


def test_instances_are_exposed_for_a_service(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    """The canvas cannot tell live from dead without this."""
    deployment_id = client.post(f"/services/{seed['service']}/deploy", json={}).json()["id"]
    with Session(engine) as session:
        session.add(
            Instance(
                deployment_id=UUID(deployment_id),
                node_id=UUID(seed["node"]),
                container_id="abc123",
                status=InstanceStatus.HEALTHY,
            )
        )
        session.commit()

    instances = client.get(f"/services/{seed['service']}/instances").json()
    assert [i["status"] for i in instances] == ["healthy"]
    assert instances[0]["container_id"] == "abc123"


# ------------------------------------------------------------------ webhook


def test_a_valid_push_queues_a_deployment(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    body = _push()
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "push"},
    )
    assert response.status_code == 202
    assert len(response.json()["queued"]) == 1
    with Session(engine) as session:
        deployment = session.exec(select(Deployment)).one()
        assert deployment.commit_sha == "a" * 40
        assert deployment.status is DeploymentStatus.QUEUED


def test_redelivered_push_for_the_same_commit_does_not_queue_a_second_deployment(
    client: TestClient, engine: Engine, seed: dict[str, str]
) -> None:
    """GitHub may retry a 202 delivery; one commit must produce one release."""
    body = _push(sha="b" * 40)
    headers = {"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "push"}

    first = client.post("/webhooks/github", content=body, headers=headers)
    second = client.post("/webhooks/github", content=body, headers=headers)

    assert first.status_code == 202
    assert len(first.json()["queued"]) == 1
    assert second.status_code == 202
    assert second.json()["queued"] == []
    assert second.json()["skipped"] == ["already queued for this commit"]
    with Session(engine) as session:
        deployments = session.exec(select(Deployment)).all()
        assert len(deployments) == 1
        assert deployments[0].commit_sha == "b" * 40


def test_an_unsigned_push_is_refused(client: TestClient, engine: Engine) -> None:
    body = _push()
    response = client.post(
        "/webhooks/github", content=body, headers={"X-GitHub-Event": "push"}
    )
    assert response.status_code == 401
    with Session(engine) as session:
        assert session.exec(select(Deployment)).all() == []


def test_a_wrongly_signed_push_is_refused(client: TestClient, engine: Engine) -> None:
    body = _push()
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body, "wrong-secret"), "X-GitHub-Event": "push"},
    )
    assert response.status_code == 401
    with Session(engine) as session:
        assert session.exec(select(Deployment)).all() == []


def test_a_tampered_body_is_refused(client: TestClient) -> None:
    """The signature covers the body, so changing the SHA must invalidate it."""
    signature = _sign(_push())
    tampered = _push(sha="f" * 40)
    response = client.post(
        "/webhooks/github",
        content=tampered,
        headers={"X-Hub-Signature-256": signature, "X-GitHub-Event": "push"},
    )
    assert response.status_code == 401


def test_a_push_to_another_branch_queues_nothing(client: TestClient) -> None:
    body = _push(branch="feature/x")
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "push"},
    )
    assert response.json()["queued"] == []


def test_a_push_to_an_unknown_repo_queues_nothing(client: TestClient) -> None:
    body = _push(repo="someone/else")
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "push"},
    )
    assert response.json()["queued"] == []


def test_a_deleted_branch_builds_nothing(client: TestClient) -> None:
    """GitHub reports an all-zero SHA when a branch is deleted."""
    body = _push(sha="0" * 40)
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "push"},
    )
    assert response.json() == {"queued": [], "detail": "branch deleted"}


def test_ping_is_answered_and_other_events_ignored(client: TestClient) -> None:
    body = _push()
    ping = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "ping"},
    )
    assert ping.json()["detail"] == "pong"

    other = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "issues"},
    )
    assert other.json()["queued"] == []


def test_a_signed_fork_pull_request_is_acknowledged_and_builds_nothing(
    client: TestClient, engine: Engine
) -> None:
    """GitHub must see a 202 (no retry storm) while the fork PR changes nothing."""
    client.app.state.agent = object()  # type: ignore[attr-defined]
    client.app.state.github = AsyncMock()  # type: ignore[attr-defined]
    base = {"id": 1, "full_name": "me/shop-api"}
    body = json.dumps(
        {
            "action": "opened",
            "number": 7,
            "repository": base,
            "pull_request": {
                "head": {"ref": "main", "sha": "c" * 40, "repo": None},
                "base": {"ref": "main", "repo": base},
            },
        }
    ).encode()
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "pull_request"},
    )
    assert response.status_code == 202
    assert response.json() == {
        "environments": [],
        "detail": "ignored: pull request from a fork",
    }
    with Session(engine) as session:
        assert session.exec(select(Deployment)).all() == []
        assert len(session.exec(select(Environment)).all()) == 1


def test_a_pull_request_over_the_environment_limit_is_acknowledged(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full project is not a failed delivery: GitHub would retry it forever."""
    from rudder_cp.routers import webhooks

    monkeypatch.setattr(
        webhooks,
        "get_settings",
        lambda: Settings(
            secret_keys="", github_webhook_secret=SECRET, github_pr_environment_limit=0
        ),
    )
    with Session(engine) as session:
        production = session.exec(select(Environment)).one()
        production.is_production = True
        session.add(production)
        session.commit()
    client.app.state.agent = object()  # type: ignore[attr-defined]
    client.app.state.github = AsyncMock()  # type: ignore[attr-defined]
    base = {"id": 1, "full_name": "me/shop-api"}
    body = json.dumps(
        {
            "action": "opened",
            "number": 8,
            "repository": base,
            "pull_request": {
                "head": {"ref": "feature/x", "sha": "d" * 40, "repo": base},
                "base": {"ref": "main", "repo": base},
            },
        }
    ).encode()
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body), "X-GitHub-Event": "pull_request"},
    )
    assert response.status_code == 202
    assert response.json() == {
        "environments": [],
        "detail": "ignored: PR environment limit reached",
        "limit": 0,
    }
    with Session(engine) as session:
        assert session.exec(select(Deployment)).all() == []
        assert len(session.exec(select(Environment)).all()) == 1


def test_an_unconfigured_secret_refuses_rather_than_trusting_the_caller(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rudder_cp.routers import webhooks

    monkeypatch.setattr(webhooks, "get_settings", lambda: Settings(secret_keys=""))
    monkeypatch.setattr(webhooks, "get_engine", lambda: engine)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(webhooks.router)
    with TestClient(app) as client:
        response = client.post(
            "/webhooks/github", content=_push(), headers={"X-GitHub-Event": "push"}
        )
    assert response.status_code == 503
    assert response.json()["code"] == "webhook_not_configured"
    assert "RUDDER_GITHUB_WEBHOOK_SECRET" in response.json()["message"]

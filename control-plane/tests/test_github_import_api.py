from collections.abc import Iterator
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import get_settings
from rudder_cp.db import get_session
from rudder_cp.models import Service, User
from rudder_cp.routers import imports as imports_router
from rudder_cp.routers.auth import get_current_user
from rudder_cp.services.github_app import GitHubAppClient, GitHubAppError
from rudder_cp.services.imports import NO_IMPORTABLE_APP_MESSAGE


class FakeGitHub:
    async def installations(self) -> list[object]:
        return [
            SimpleNamespace(
                id=42,
                account_login="acme",
                repository_selection="selected",
            )
        ]

    async def package_json(self, installation_id: int, repository: str, branch: str) -> dict:
        assert (installation_id, repository, branch) == (42, "acme/store-api", "main")
        return {
            "dependencies": {"express": "1", "pg": "1", "redis": "1"},
            "scripts": {"start": "node server.js"},
        }

    async def file_at_ref(
        self, installation_id: int, repository: str, branch: str, path: str
    ) -> str | None:
        assert (installation_id, repository, branch) == (42, "acme/store-api", "main")
        assert path in {
            "compose.yaml",
            "compose.yml",
            "docker-compose.yaml",
            "docker-compose.yml",
            "Procfile",
        }
        return None


def test_github_import_status_reports_setup_required_when_app_is_unconfigured(
    monkeypatch,
) -> None:
    monkeypatch.delenv("RUDDER_GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("RUDDER_GITHUB_APP_PRIVATE_KEY", raising=False)
    get_settings.cache_clear()
    try:
        app = FastAPI()
        app.state.settings = get_settings()
        app.include_router(imports_router.router)
        response = TestClient(app).get("/github/import/status")
    finally:
        get_settings.cache_clear()

    assert response.status_code == 200
    assert response.json() == {
        "configured": False,
        "install_url": None,
        "message": "GitHub App credentials are not configured.",
    }


def test_github_import_templates_are_reviewable_catalog_presets() -> None:
    app = FastAPI()
    app.include_router(imports_router.router)

    response = TestClient(app).get("/github/import/templates")

    assert response.status_code == 200
    assert {template["id"] for template in response.json()} == {
        "node-web",
        "node-postgres-redis",
        "web-worker-redis",
        "node-observability",
        "empty-compose",
    }


@pytest.fixture
def import_client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("RUDDER_SECRET_KEYS", Fernet.generate_key().decode())
    get_settings.cache_clear()
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        owner = User(email="owner@example.com", password_hash="x")
        session.add(owner)
        session.commit()
        owner_id = owner.id

    app = FastAPI()
    app.state.settings = get_settings()
    app.state.github = FakeGitHub()
    app.include_router(imports_router.router)

    def override_get_session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_current_user] = lambda: User(
        id=owner_id, email="owner@example.com", password_hash="x"
    )
    with TestClient(app) as client:
        yield client
    engine.dispose()
    get_settings.cache_clear()


def test_confirm_import_creates_a_pollable_app_graph(import_client: TestClient) -> None:
    response = import_client.post(
        "/github/imports",
        json={
            "installation_id": 42,
            "repository": "acme/store-api",
            "branch": "main",
            "addons": ["postgres", "redis"],
        },
    )
    assert response.status_code == 201, response.text
    created = response.json()

    progress = import_client.get(f"/github/imports/{created['import_id']}")
    assert progress.status_code == 200, progress.text
    assert [step["label"] for step in progress.json()["steps"]] == [
        "Postgres",
        "Redis",
        "Application",
    ]
    assert all(step["status"] == "queued" for step in progress.json()["steps"])


def test_github_import_is_hidden_from_another_owner(import_client: TestClient) -> None:
    created = import_client.post(
        "/github/imports",
        json={
            "installation_id": 42,
            "repository": "acme/store-api",
            "branch": "main",
            "addons": ["postgres", "redis"],
        },
    )
    assert created.status_code == 201, created.text
    import_client.app.dependency_overrides[get_current_user] = lambda: User(
        id=uuid4(), email="other@example.com", password_hash="x"
    )

    response = import_client.get(f"/github/imports/{created.json()['import_id']}")

    assert response.status_code == 404


def test_confirm_import_rejects_public_services_without_declared_ports(
    import_client: TestClient,
) -> None:
    response = import_client.post(
        "/github/imports",
        json={
            "installation_id": 42,
            "repository": "acme/store-api",
            "branch": "main",
            "addons": ["postgres", "redis"],
            "public_services": ["worker"],
        },
    )

    assert response.status_code == 422
    assert "Public services must be selected" in response.json()["detail"]


def test_import_preview_returns_the_resolved_compose_plan(import_client: TestClient) -> None:
    response = import_client.post(
        "/github/import/preview",
        json={"installation_id": 42, "repository": "acme/store-api", "branch": "main"},
    )

    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["compose_source"] == "generated"
    assert [service["name"] for service in preview["services"]] == ["app", "postgres", "redis"]
    assert preview["services"][0]["public_port"] == 3000
    assert preview["services"][0]["role"] == "web"
    assert preview["services"][1]["role"] == "database"
    assert preview["services"][2]["container_port"] == 6379
    assert preview["processes"] == [
        {"role": "web", "command": "npm run start", "source": "package_json"}
    ]


def test_observability_template_is_reviewed_even_without_client_dependencies(
    import_client: TestClient,
) -> None:
    response = import_client.post(
        "/github/import/preview",
        json={
            "installation_id": 42,
            "repository": "acme/store-api",
            "branch": "main",
            "template_id": "node-observability",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["addons"] == ["grafana", "postgres", "prometheus", "redis"]


def test_preview_includes_detected_worker_as_a_private_generated_service(
    import_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = import_client.app.state.github

    async def worker_package_json(*_args: object) -> dict:
        return {
            "dependencies": {"express": "1", "redis": "1"},
            "scripts": {"start": "node server.js", "worker": "node worker.js"},
        }

    monkeypatch.setattr(github, "package_json", worker_package_json)
    response = import_client.post(
        "/github/import/preview",
        json={"installation_id": 42, "repository": "acme/store-api", "branch": "main"},
    )

    assert response.status_code == 200, response.text
    services = response.json()["services"]
    assert [(row["name"], row["role"], row["is_public"]) for row in services] == [
        ("app", "web", True),
        ("worker", "worker", False),
        ("redis", "cache", False),
    ]


def test_github_installations_lists_app_connections(import_client: TestClient) -> None:
    response = import_client.get("/github/import/installations")

    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "id": 42,
            "account_login": "acme",
            "repository_selection": "selected",
        }
    ]


COMPOSE_ONLY_MANIFEST = """\
services:
  web:
    build: .
    ports:
      - "8080:8080"
  db:
    image: postgres:16
    environment:
      POSTGRES_PASSWORD: example
"""


class RepositoryFilesGitHub(FakeGitHub):
    """A GitHub fake backed by a file map and the real package.json parsing."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    package_json = GitHubAppClient.package_json

    async def file_at_ref(
        self, installation_id: int, repository: str, branch: str, path: str
    ) -> str | None:
        assert (installation_id, repository, branch) == (42, "acme/store-api", "main")
        return self.files.get(path)


def _use_repository_files(client: TestClient, files: dict[str, str]) -> None:
    client.app.state.github = RepositoryFilesGitHub(files)


async def test_missing_package_json_is_an_empty_manifest() -> None:
    github = RepositoryFilesGitHub({})

    assert await github.package_json(42, "acme/store-api", "main") == {}


@pytest.mark.parametrize("content", ["{not json", "[]", '"express"'])
async def test_present_but_invalid_package_json_is_refused(content: str) -> None:
    github = RepositoryFilesGitHub({"package.json": content})

    with pytest.raises(GitHubAppError, match="not a valid JSON object"):
        await github.package_json(42, "acme/store-api", "main")


def test_compose_only_repository_previews_its_compose_graph(import_client: TestClient) -> None:
    _use_repository_files(import_client, {"compose.yaml": COMPOSE_ONLY_MANIFEST})

    response = import_client.post(
        "/github/import/preview",
        json={"installation_id": 42, "repository": "acme/store-api", "branch": "main"},
    )

    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["is_node_app"] is False
    assert preview["addons"] == []
    assert preview["processes"] == []
    assert preview["compose_source"] == "repository"
    assert [(row["name"], row["role"], row["is_public"]) for row in preview["services"]] == [
        ("web", "web", True),
        ("db", "database", False),
    ]
    # ``db`` declares no port; the preview shows the port Postgres listens on.
    assert [row["container_port"] for row in preview["services"]] == [8080, 5432]


def test_compose_only_repository_can_be_imported(import_client: TestClient) -> None:
    _use_repository_files(import_client, {"compose.yaml": COMPOSE_ONLY_MANIFEST})

    response = import_client.post(
        "/github/imports",
        json={
            "installation_id": 42,
            "repository": "acme/store-api",
            "branch": "main",
            "addons": [],
        },
    )

    assert response.status_code == 201, response.text
    progress = import_client.get(f"/github/imports/{response.json()['import_id']}")
    assert progress.status_code == 200, progress.text
    assert {step["service_name"] for step in progress.json()["steps"]} >= {"db"}
    # The child is persisted on the port Postgres listens on, not the 8080
    # fallback, so the canvas, the API and a Kubernetes release agree.
    session = next(import_client.app.dependency_overrides[get_session]())
    ports = {row.name: row.container_port for row in session.exec(select(Service)).all()}
    assert ports["db"] == 5432


def test_invalid_package_json_is_refused_even_beside_a_compose_file(
    import_client: TestClient,
) -> None:
    _use_repository_files(
        import_client,
        {"compose.yaml": COMPOSE_ONLY_MANIFEST, "package.json": "{not json"},
    )

    for path, body in (
        ("/github/import/preview", {}),
        ("/github/imports", {"addons": []}),
    ):
        response = import_client.post(
            path,
            json={"installation_id": 42, "repository": "acme/store-api", "branch": "main", **body},
        )
        assert response.status_code == 422, response.text
        assert "package.json" in response.json()["detail"]


@pytest.mark.parametrize(
    "files",
    [
        {},
        {"package.json": '{"dependencies": {"left-pad": "1"}}'},
    ],
    ids=["no-manifest", "non-express-package-json"],
)
def test_repository_without_compose_or_node_app_is_refused_clearly(
    import_client: TestClient, files: dict[str, str]
) -> None:
    _use_repository_files(import_client, files)

    for path, body in (
        ("/github/import/preview", {}),
        ("/github/imports", {"addons": []}),
    ):
        response = import_client.post(
            path,
            json={"installation_id": 42, "repository": "acme/store-api", "branch": "main", **body},
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"] == NO_IMPORTABLE_APP_MESSAGE


def test_invalid_repository_compose_is_a_preview_422_not_a_500(
    import_client: TestClient,
) -> None:
    _use_repository_files(import_client, {"compose.yaml": "services: [not, a, mapping]"})

    response = import_client.post(
        "/github/import/preview",
        json={"installation_id": 42, "repository": "acme/store-api", "branch": "main"},
    )

    assert response.status_code == 422, response.text
    assert "Compose" in response.json()["detail"]

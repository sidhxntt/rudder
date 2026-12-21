from collections.abc import Iterator
from types import SimpleNamespace
from uuid import UUID, uuid4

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
                account_id=9001,
                account_type="Organization",
            )
        ]

    async def installation(self, installation_id: int) -> object | None:
        rows = {row.id: row for row in await self.installations()}
        return rows.get(installation_id)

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
    # The signed-in fixture user is the operator, who may use every App
    # installation; the scoping tests below sign in as GitHub OAuth users.
    monkeypatch.setenv("RUDDER_ADMIN_EMAIL", "owner@example.com")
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


def test_import_naming_rule_is_previewed_and_applied(import_client: TestClient) -> None:
    """The public ``web`` member is named after the repository; others keep
    their Compose names; the Compose name of the app stays its member name."""
    from sqlmodel import select

    from rudder_cp.models import GitHubImportService, Service

    _use_repository_files(import_client, {"compose.yaml": COMPOSE_ONLY_MANIFEST})
    body = {"installation_id": 42, "repository": "acme/store-api", "branch": "main"}

    preview = import_client.post("/github/import/preview", json=body)
    assert preview.status_code == 200, preview.text
    assert preview.json()["app_service_name"] == "store-api"

    created = import_client.post("/github/imports", json={**body, "addons": []})
    assert created.status_code == 201, created.text
    get_session_override = import_client.app.dependency_overrides[get_session]
    session = next(get_session_override())
    app = session.get(Service, UUID(created.json()["app_service_id"]))
    assert app is not None
    assert app.name == "store-api"
    assert app.build_config["compose_service"] == "web"
    members = {
        row.compose_service: row.service_id
        for row in session.exec(select(GitHubImportService)).all()
    }
    assert members["web"] == app.id
    names = {
        service.name
        for service in session.exec(
            select(Service).where(Service.environment_id == app.environment_id)
        ).all()
    }
    assert names == {"store-api", "db"}

    # A repeat import of the same repository is suffixed, and the preview
    # says so before anything is created.
    again = import_client.post("/github/import/preview", json=body)
    assert again.json()["app_service_name"] == "store-api-2"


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


# --------------------------------------------------------------------------
# Installation scoping: Rudder is not multi-tenant, but the App's credentials
# can read every installation, so a GitHub OAuth user must only reach their
# own personal-account installation. Organization installations are admin-only.
# --------------------------------------------------------------------------

OCTO_GITHUB_ID = 777


class ScopedGitHub(FakeGitHub):
    """Two installations: the ``acme`` organization and ``octo``'s own account."""

    def __init__(self) -> None:
        self.content_reads: list[int] = []

    async def installations(self) -> list[object]:
        return [
            *await super().installations(),
            SimpleNamespace(
                id=43,
                account_login="octo",
                repository_selection="all",
                account_id=OCTO_GITHUB_ID,
                account_type="User",
            ),
        ]

    async def repositories(self, installation_id: int) -> list[object]:
        self.content_reads.append(installation_id)
        return [SimpleNamespace(full_name="octo/app", default_branch="main", private=True)]

    async def branches(self, installation_id: int, repository: str) -> list[str]:
        self.content_reads.append(installation_id)
        return ["main"]

    async def package_json(self, installation_id: int, repository: str, branch: str) -> dict:
        self.content_reads.append(installation_id)
        return {"dependencies": {"express": "1"}, "scripts": {"start": "node server.js"}}

    async def file_at_ref(
        self, installation_id: int, repository: str, branch: str, path: str
    ) -> str | None:
        self.content_reads.append(installation_id)
        return None


def _sign_in(client: TestClient, user: User) -> ScopedGitHub:
    github = ScopedGitHub()
    client.app.state.github = github
    client.app.dependency_overrides[get_current_user] = lambda: user
    return github


def _octo() -> User:
    return User(
        id=uuid4(),
        email="octo@example.com",
        password_hash="x",
        github_id=OCTO_GITHUB_ID,
        github_login="octo",
    )


def test_admin_sees_every_installation(import_client: TestClient) -> None:
    _sign_in(import_client, User(id=uuid4(), email="Owner@Example.com", password_hash="x"))

    response = import_client.get("/github/import/installations")

    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()] == [42, 43]


def test_github_user_sees_only_their_own_account_installation(
    import_client: TestClient,
) -> None:
    _sign_in(import_client, _octo())

    response = import_client.get("/github/import/installations")

    assert response.status_code == 200, response.text
    assert response.json() == [
        {"id": 43, "account_login": "octo", "repository_selection": "all"}
    ]


def test_a_matching_login_without_the_matching_github_id_is_not_enough(
    import_client: TestClient,
) -> None:
    """Logins are mutable and can be re-registered; only the numeric ID counts."""
    impostor = User(
        id=uuid4(), email="x@example.com", password_hash="x", github_id=1, github_login="octo"
    )
    _sign_in(import_client, impostor)

    assert import_client.get("/github/import/installations").json() == []


def test_a_password_user_who_is_not_the_admin_sees_no_installation(
    import_client: TestClient,
) -> None:
    _sign_in(import_client, User(id=uuid4(), email="other@example.com", password_hash="x"))

    assert import_client.get("/github/import/installations").json() == []


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/github/import/repositories?installation_id={id}", None),
        ("get", "/github/import/branches?installation_id={id}&repository=acme/x", None),
        ("post", "/github/import/preview", {}),
        ("post", "/github/imports", {"addons": []}),
    ],
)
@pytest.mark.parametrize("installation_id", [42, 999])
def test_every_installation_route_refuses_an_installation_the_user_may_not_use(
    import_client: TestClient,
    method: str,
    path: str,
    body: dict | None,
    installation_id: int,
) -> None:
    """Another account's (org) installation, or an unknown one, is a 404."""
    github = _sign_in(import_client, _octo())
    url = path.format(id=installation_id)
    if method == "get":
        response = import_client.get(url)
    else:
        response = import_client.post(
            url,
            json={
                "installation_id": installation_id,
                "repository": "acme/x",
                "branch": "main",
                **(body or {}),
            },
        )

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "GitHub installation not found."
    assert github.content_reads == []


def test_github_user_can_browse_and_preview_their_own_installation(
    import_client: TestClient,
) -> None:
    github = _sign_in(import_client, _octo())

    repositories = import_client.get("/github/import/repositories?installation_id=43")
    branches = import_client.get(
        "/github/import/branches?installation_id=43&repository=octo/app"
    )
    preview = import_client.post(
        "/github/import/preview",
        json={"installation_id": 43, "repository": "octo/app", "branch": "main"},
    )

    assert repositories.status_code == 200, repositories.text
    assert repositories.json()[0]["full_name"] == "octo/app"
    assert branches.json() == ["main"]
    assert preview.status_code == 200, preview.text
    assert set(github.content_reads) == {43}


def test_installation_payload_keeps_the_immutable_account_id_and_type() -> None:
    from rudder_cp.services.github_app import _installation

    parsed = _installation(
        {
            "id": 5,
            "repository_selection": "selected",
            "account": {"login": "octo", "id": OCTO_GITHUB_ID, "type": "User"},
        }
    )

    assert (parsed.id, parsed.account_login, parsed.account_id, parsed.account_type) == (
        5,
        "octo",
        OCTO_GITHUB_ID,
        "User",
    )


async def test_app_client_reads_one_installation_and_maps_404_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Served by httpx.MockTransport; nothing reaches GitHub."""
    import httpx

    from rudder_cp.services import github_app

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/app/installations/43":
            return httpx.Response(
                200,
                json={
                    "id": 43,
                    "repository_selection": "all",
                    "account": {"login": "octo", "id": OCTO_GITHUB_ID, "type": "User"},
                },
            )
        return httpx.Response(404, json={"message": "Not Found"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        github_app.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(GitHubAppClient, "_app_jwt", lambda self: "app-jwt")
    client = GitHubAppClient(get_settings())

    found = await client.installation(43)
    assert found is not None
    assert (found.account_id, found.account_type) == (OCTO_GITHUB_ID, "User")
    assert await client.installation(42) is None

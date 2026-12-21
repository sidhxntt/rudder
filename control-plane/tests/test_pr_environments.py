"""Phase 5 pull-request environment lifecycle tests."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    Environment,
    GitHubImport,
    Instance,
    Node,
    Project,
    PullRequestNotification,
    Service,
    User,
    Variable,
)
from rudder_cp.services import environments as environments_service
from rudder_cp.services import pr_notifications
from rudder_cp.services.domains import public_url
from rudder_cp.services.environments import (
    FORK_IGNORED_DETAIL,
    FORK_PR_COMMENT,
    LIMIT_IGNORED_DETAIL,
    NO_TRACKING_PROJECT_DETAIL,
    handle_pull_request,
)
from rudder_cp.services.github_app import GitHubAppError


class FakeGitHub:
    """Records every comment; ``upserts`` holds those that edit in place."""

    def __init__(self) -> None:
        self.comments: list[tuple[object, ...]] = []
        self.upserts: list[tuple[object, ...]] = []

    async def comment_on_pull_request(self, *_args: object) -> None:
        self.comments.append(_args)

    async def upsert_pull_request_comment(self, *_args: object) -> None:
        self.comments.append(_args)
        self.upserts.append(_args)


BASE_REPO = {"id": 1001, "full_name": "acme/shop", "fork": False}
FORK_REPO = {"id": 2002, "full_name": "mallory/shop", "fork": True}
_SAME_REPO = object()


def _payload(
    action: str,
    *,
    number: int = 42,
    branch: str = "feature/login",
    head_repo: object = _SAME_REPO,
    base_ref: str | None = "main",
) -> dict[str, object]:
    return {
        "action": action,
        "number": number,
        "repository": dict(BASE_REPO),
        "pull_request": {
            "head": {
                "ref": branch,
                "sha": "a" * 40,
                "repo": dict(BASE_REPO) if head_repo is _SAME_REPO else head_repo,
            },
            "base": {"ref": base_ref, "repo": dict(BASE_REPO)}
            if base_ref is not None
            else {"repo": dict(BASE_REPO)},
        },
    }


def _enforce_foreign_keys(dbapi_connection: object, _record: object) -> None:
    # SQLite ignores FOREIGN KEY constraints unless asked; PostgreSQL never
    # does. Teardown ordering bugs are only visible with enforcement on.
    cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


@pytest.fixture(params=[False, True], ids=["sqlite", "sqlite-fk-enforced"])
def session(request: pytest.FixtureRequest) -> Session:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    if request.param:
        event.listen(engine, "connect", _enforce_foreign_keys)
    SQLModel.metadata.create_all(engine)
    result = Session(engine)
    user = User(email=f"{uuid.uuid4()}@example.test", password_hash="x")
    result.add(user)
    result.commit()
    project = Project(name="shop", owner_id=user.id)
    result.add(project)
    result.commit()
    environment = Environment(project_id=project.id, name="production", is_production=True)
    result.add(environment)
    result.commit()
    result.add(
        Service(
            environment_id=environment.id,
            name="api",
            source_repo="acme/shop",
            source_branch="main",
            canvas_x=80,
            canvas_y=120,
        )
    )
    result.commit()
    app = result.exec(select(Service).where(Service.environment_id == environment.id)).one()
    # Every service created through the API is given its system domain; the
    # clone copies that routing, so production must carry it here too.
    result.add(
        Domain(
            environment_id=environment.id,
            service_id=app.id,
            hostname="api.production.localhost",
            is_system=True,
        )
    )
    result.commit()
    result.add(
        GitHubImport(
            installation_id=1,
            repository="acme/shop",
            branch="main",
            compose_source="compose.yml",
            compose_manifest="services: {}",
            compose_project_name=f"shop-{uuid.uuid4().hex[:8]}",
            project_id=project.id,
            app_service_id=app.id,
        )
    )
    result.commit()
    yield result
    result.close()
    engine.dispose()


@pytest.mark.asyncio
async def test_pr_open_replay_and_close_are_idempotent(session: Session, tmp_path) -> None:
    settings = Settings(traefik_dynamic_dir=str(tmp_path), runtime="docker", traefik_http_port=8082)
    github = FakeGitHub()
    created = await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),  # no instances exist, so close never calls it
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert created["detail"] == "created"
    preview = session.exec(select(Environment).where(Environment.github_pr_number == 42)).one()
    assert preview.name == f"pr-42-{preview.project_id.hex[:8]}"
    cloned_service = session.exec(select(Service).where(Service.environment_id == preview.id)).one()
    assert cloned_service.source_branch == "feature/login"
    assert cloned_service.canvas_x == 80
    assert (
        session.exec(select(Deployment).where(Deployment.service_id == cloned_service.id))
        .one()
        .commit_sha
        == "a" * 40
    )
    assert github.upserts == github.comments
    assert github.comments[0][3] == (
        f"<!-- rudder:pr-environment:{preview.project_id} -->\n"
        "Rudder PR environment deployment queued for `aaaaaaa`: "
        f"http://api.pr-42-{preview.project_id.hex[:8]}.localhost:8082"
    )

    replayed = await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert replayed["detail"] == "updated"
    # The redelivered commit is already queued: the comment is not rewritten.
    assert len(github.comments) == 1
    assert session.exec(select(Environment).where(Environment.github_pr_number == 42)).all() == [
        preview
    ]
    assert (
        session.exec(select(Deployment).where(Deployment.service_id == cloned_service.id))
        .all()
        .__len__()
        == 1
    )

    closed = await handle_pull_request(
        session,
        payload=_payload("closed"),
        agent=object(),
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert closed["detail"] == "destroyed"
    assert session.exec(select(Environment).where(Environment.github_pr_number == 42)).all() == []
    assert (
        await handle_pull_request(
            session,
            payload=_payload("closed"),
            agent=object(),
            settings=settings,
            github=github,  # type: ignore[arg-type]
        )
    )["detail"] == "already absent"


def test_project_can_have_only_one_environment_for_a_pr(session: Session) -> None:
    project_id = session.exec(select(Project.id)).one()
    session.add(Environment(project_id=project_id, name="pr-99", github_pr_number=99))
    session.commit()
    session.add(Environment(project_id=project_id, name="pr-99-retry", github_pr_number=99))
    with pytest.raises(IntegrityError):
        session.commit()


@pytest.mark.asyncio
async def test_ready_notification_is_persisted_and_retried(
    session: Session, tmp_path, monkeypatch
) -> None:
    """A GitHub outage cannot silently discard the only ready notification."""

    preview = Environment(
        project_id=session.exec(select(Project.id)).one(),
        name="pr-77",
        github_pr_number=77,
    )
    session.add(preview)
    session.commit()
    service = Service(environment_id=preview.id, name="api", source_repo="acme/shop")
    session.add(service)
    session.commit()
    session.add(
        GitHubImport(
            installation_id=7,
            repository="acme/shop",
            branch="feature/retry",
            compose_source="compose.yml",
            compose_manifest="services: {}",
            compose_project_name="retry",
            project_id=preview.project_id,
            app_service_id=service.id,
        )
    )
    deployment = Deployment(service_id=service.id, status=DeploymentStatus.LIVE)
    session.add(deployment)
    session.add(
        Domain(
            environment_id=preview.id,
            service_id=service.id,
            hostname="api.pr-77.localhost",
            is_system=True,
        )
    )
    session.commit()

    queued = pr_notifications.enqueue_ready_notification(
        session,
        deployment=deployment,
        service=service,
        settings=Settings(
            traefik_dynamic_dir=str(tmp_path), runtime="docker", traefik_http_port=8082
        ),
    )
    assert queued is not None
    assert queued.body == (
        f"<!-- rudder:pr-environment:{preview.project_id} -->\n"
        "Rudder PR environment ready: http://api.pr-77.localhost:8082"
    )

    class FailingGitHub:
        async def upsert_pull_request_comment(self, *_args: object) -> None:
            raise pr_notifications.GitHubAppError("temporary outage")

    monkeypatch.setattr(pr_notifications, "GitHubAppClient", lambda _settings: FailingGitHub())
    delivered = await pr_notifications.deliver_due_notifications(
        session, settings=Settings(traefik_dynamic_dir=str(tmp_path))
    )
    assert delivered == 0
    session.refresh(queued)
    assert queued.attempt_count == 1
    assert queued.sent_at is None
    assert queued.last_error == "temporary outage"

    class RecordingGitHub:
        comments: list[tuple[object, ...]] = []

        async def upsert_pull_request_comment(self, *args: object) -> None:
            self.comments.append(args)

    github = RecordingGitHub()
    monkeypatch.setattr(pr_notifications, "GitHubAppClient", lambda _settings: github)
    queued.next_attempt_at = queued.created_at
    session.add(queued)
    session.commit()
    delivered = await pr_notifications.deliver_due_notifications(
        session, settings=Settings(traefik_dynamic_dir=str(tmp_path))
    )
    assert delivered == 1
    session.refresh(queued)
    assert queued.sent_at is not None
    assert len(github.comments) == 1
    assert await pr_notifications.deliver_due_notifications(
        session, settings=Settings(traefik_dynamic_dir=str(tmp_path))
    ) == 0


def _counts(session: Session) -> tuple[int, int, int, int]:
    return (
        len(session.exec(select(Environment)).all()),
        len(session.exec(select(Service)).all()),
        len(session.exec(select(Variable)).all()),
        len(session.exec(select(Deployment)).all()),
    )


def _add_production_secret(session: Session) -> None:
    api = session.exec(
        select(Service)
        .join(Environment, Environment.id == Service.environment_id)  # type: ignore[arg-type]
        .where(Environment.is_production.is_(True))
    ).one()
    session.add(Variable(service_id=api.id, key="STRIPE_KEY", value_encrypted=b"ciphertext"))
    session.commit()


@pytest.mark.asyncio
async def test_same_repo_pr_still_creates_environment_with_variables(
    session: Session, tmp_path
) -> None:
    _add_production_secret(session)
    result = await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),
        settings=Settings(traefik_dynamic_dir=str(tmp_path)),
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert result["detail"] == "created"
    preview = session.exec(select(Environment).where(Environment.github_pr_number == 42)).one()
    cloned = session.exec(select(Service).where(Service.environment_id == preview.id)).one()
    copied = session.exec(select(Variable).where(Variable.service_id == cloned.id)).all()
    assert [variable.key for variable in copied] == ["STRIPE_KEY"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head_repo",
    [
        pytest.param(FORK_REPO, id="fork"),
        pytest.param(None, id="deleted-fork"),
        # Same name but a different repository id: renamed/recreated repo.
        pytest.param({"id": 9999, "full_name": "acme/shop"}, id="id-mismatch"),
    ],
)
@pytest.mark.parametrize("action", ["opened", "reopened", "synchronize"])
async def test_fork_pr_creates_nothing_and_copies_no_variables(
    session: Session, tmp_path, head_repo: object, action: str
) -> None:
    _add_production_secret(session)
    before = _counts(session)
    github = FakeGitHub()
    settings = Settings(traefik_dynamic_dir=str(tmp_path))
    result = await handle_pull_request(
        session,
        payload=_payload(action, head_repo=head_repo),
        agent=object(),
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert result == {"environments": [], "detail": FORK_IGNORED_DETAIL}
    assert _counts(session) == before
    assert session.exec(select(Environment).where(Environment.github_pr_number == 42)).all() == []
    if action == "synchronize":
        # Pushes to a fork PR must not repeat the notice on every commit.
        assert github.comments == []
    else:
        assert github.comments == [(1, "acme/shop", 42, FORK_PR_COMMENT)]
        # The author is told why, and what to do instead.
        assert "fork" in FORK_PR_COMMENT
        assert "variables" in FORK_PR_COMMENT
        assert "push the branch to this repository" in FORK_PR_COMMENT


@pytest.mark.asyncio
async def test_fork_pr_redelivery_is_idempotent(session: Session, tmp_path) -> None:
    _add_production_secret(session)
    before = _counts(session)
    settings = Settings(traefik_dynamic_dir=str(tmp_path))
    results = [
        await handle_pull_request(
            session,
            payload=_payload("opened", head_repo=FORK_REPO),
            agent=object(),
            settings=settings,
            github=FakeGitHub(),  # type: ignore[arg-type]
        )
        for _ in range(3)
    ]
    assert all(result == results[0] for result in results)
    assert results[0]["detail"] == FORK_IGNORED_DETAIL
    assert _counts(session) == before


@pytest.mark.asyncio
async def test_fork_comment_failure_does_not_fail_the_delivery(
    session: Session, tmp_path
) -> None:
    class FailingGitHub:
        async def comment_on_pull_request(self, *_args: object) -> None:
            raise GitHubAppError("GitHub App credentials are not configured.")

    result = await handle_pull_request(
        session,
        payload=_payload("opened", head_repo=FORK_REPO),
        agent=object(),
        settings=Settings(traefik_dynamic_dir=str(tmp_path)),
        github=FailingGitHub(),  # type: ignore[arg-type]
    )
    assert result["detail"] == FORK_IGNORED_DETAIL


@pytest.mark.asyncio
async def test_closed_fork_pr_is_a_no_op(session: Session, tmp_path) -> None:
    before = _counts(session)
    github = FakeGitHub()
    result = await handle_pull_request(
        session,
        payload=_payload("closed", head_repo=None),
        agent=object(),
        settings=Settings(traefik_dynamic_dir=str(tmp_path)),
        github=github,  # type: ignore[arg-type]
    )
    assert result == {"environments": [], "detail": FORK_IGNORED_DETAIL}
    assert _counts(session) == before
    assert github.comments == []


@pytest.mark.asyncio
async def test_closed_fork_pr_still_tears_down_a_pre_existing_environment(
    session: Session, tmp_path
) -> None:
    """An environment created for a fork PR before the fix is not orphaned."""
    settings = Settings(traefik_dynamic_dir=str(tmp_path))
    await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert session.exec(select(Environment).where(Environment.github_pr_number == 42)).one()
    result = await handle_pull_request(
        session,
        payload=_payload("closed", head_repo=FORK_REPO),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert result["detail"] == "destroyed"
    assert session.exec(select(Environment).where(Environment.github_pr_number == 42)).all() == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param(
            {"runtime": "docker", "traefik_http_port": 8082},
            "http://api.pr-1-abcd1234.localhost:8082",
            id="docker-default-port",
        ),
        pytest.param(
            {"runtime": "docker", "traefik_http_port": 9090},
            "http://api.pr-1-abcd1234.localhost:9090",
            id="docker-custom-port",
        ),
        pytest.param(
            {"runtime": "docker", "traefik_http_port": 80},
            "http://api.pr-1-abcd1234.localhost",
            id="docker-port-80",
        ),
        pytest.param(
            {"runtime": "kubernetes", "traefik_http_port": 8082},
            "http://api.pr-1-abcd1234.localhost",
            id="kind-ingress-port-80",
        ),
        pytest.param(
            {"runtime": "docker", "tls_mode": "acme", "traefik_http_port": 8082},
            "https://api.pr-1-abcd1234.localhost",
            id="acme-https",
        ),
    ],
)
def test_public_url_matches_the_runtime_entrypoint(
    overrides: dict[str, object], expected: str
) -> None:
    settings = Settings(**overrides)  # type: ignore[arg-type]
    assert public_url("api.pr-1-abcd1234.localhost", settings) == expected


def test_public_url_uses_http_for_a_domain_that_opted_out_of_tls() -> None:
    settings = Settings(runtime="docker", tls_mode="acme", traefik_http_port=8082)  # type: ignore[arg-type]
    assert public_url("api.example.com", settings, tls_enabled=False) == (
        "http://api.example.com:8082"
    )
    assert public_url("api.example.com", settings) == "https://api.example.com"


@pytest.mark.asyncio
async def test_pr_environment_limit_comments_and_acknowledges(
    session: Session, tmp_path
) -> None:
    """The cap still holds, but GitHub sees success and the author sees why."""
    settings = Settings(traefik_dynamic_dir=str(tmp_path), github_pr_environment_limit=1)
    github = FakeGitHub()
    first = await handle_pull_request(
        session,
        payload=_payload("opened", number=42),
        agent=object(),
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert first["detail"] == "created"
    before = _counts(session)
    github.comments.clear()

    limited = await handle_pull_request(
        session,
        payload=_payload("opened", number=43),
        agent=object(),
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert limited == {"environments": [], "detail": LIMIT_IGNORED_DETAIL, "limit": 1}
    assert _counts(session) == before
    assert session.exec(select(Environment).where(Environment.github_pr_number == 43)).all() == []
    assert len(github.comments) == 1
    installation_id, repo, number, body = github.comments[0]
    assert (installation_id, repo, number) == (1, "acme/shop", 43)
    assert "RUDDER_GITHUB_PR_ENVIRONMENT_LIMIT" in str(body)
    assert "1 PR environments" in str(body)

    # Redelivery and later pushes stay acknowledged; pushes do not re-comment.
    for action in ("opened", "synchronize"):
        again = await handle_pull_request(
            session,
            payload=_payload(action, number=43),
            agent=object(),
            settings=settings,
            github=github,  # type: ignore[arg-type]
        )
        assert again["detail"] == LIMIT_IGNORED_DETAIL
    assert _counts(session) == before
    assert len(github.comments) == 2  # the redelivered opened only

    # The existing PR is unaffected by the cap and still updates.
    updated = await handle_pull_request(
        session,
        payload=_payload("synchronize", number=42),
        agent=object(),
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert updated["detail"] == "updated"


@pytest.mark.asyncio
async def test_pr_environment_limit_comment_failure_does_not_fail_delivery(
    session: Session, tmp_path
) -> None:
    class FailingGitHub:
        async def comment_on_pull_request(self, *_args: object) -> None:
            raise GitHubAppError("temporary outage")

    settings = Settings(traefik_dynamic_dir=str(tmp_path), github_pr_environment_limit=0)
    result = await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),
        settings=settings,
        github=FailingGitHub(),  # type: ignore[arg-type]
    )
    assert result["detail"] == LIMIT_IGNORED_DETAIL
    assert session.exec(select(Environment).where(Environment.github_pr_number == 42)).all() == []


def _push(number: int, sha: str) -> dict[str, object]:
    payload = _payload("synchronize", number=number)
    head = payload["pull_request"]["head"]  # type: ignore[index]
    head["sha"] = sha  # type: ignore[index]
    return payload


@pytest.mark.asyncio
async def test_queued_comment_failure_does_not_fail_the_delivery(
    session: Session, tmp_path
) -> None:
    """The rows are already committed; a GitHub outage must not turn the
    delivery into a 500 that GitHub then retries."""

    class FailingGitHub:
        async def upsert_pull_request_comment(self, *_args: object) -> None:
            raise GitHubAppError("temporary outage")

    result = await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),
        settings=Settings(traefik_dynamic_dir=str(tmp_path)),
        github=FailingGitHub(),  # type: ignore[arg-type]
    )
    assert result["detail"] == "created"
    preview = session.exec(select(Environment).where(Environment.github_pr_number == 42)).one()
    cloned = session.exec(select(Service).where(Service.environment_id == preview.id)).one()
    assert session.exec(select(Deployment).where(Deployment.service_id == cloned.id)).one()


@pytest.mark.asyncio
async def test_each_push_updates_the_one_pr_environment_comment(
    session: Session, tmp_path
) -> None:
    """Every push edits the same marked comment rather than adding another."""
    settings = Settings(traefik_dynamic_dir=str(tmp_path))
    github = FakeGitHub()
    await handle_pull_request(
        session, payload=_payload("opened"), agent=object(), settings=settings, github=github  # type: ignore[arg-type]
    )
    await handle_pull_request(
        session, payload=_push(42, "b" * 40), agent=object(), settings=settings, github=github  # type: ignore[arg-type]
    )
    # A redelivery of the same push queues nothing and leaves the comment alone.
    await handle_pull_request(
        session, payload=_push(42, "b" * 40), agent=object(), settings=settings, github=github  # type: ignore[arg-type]
    )
    assert github.comments == github.upserts
    assert len(github.upserts) == 2
    project_id = session.exec(select(Project.id)).one()
    marker = f"<!-- rudder:pr-environment:{project_id} -->\n"
    assert all(str(body).startswith(marker) for *_, body in github.upserts)
    assert "queued for `bbbbbbb`" in str(github.upserts[1][3])


@pytest.mark.asyncio
async def test_ready_comment_shares_the_queued_comment_marker(
    session: Session, tmp_path
) -> None:
    """Queued and ready are two states of one comment, so they share a marker."""
    settings = Settings(traefik_dynamic_dir=str(tmp_path))
    github = FakeGitHub()
    await handle_pull_request(
        session, payload=_payload("opened"), agent=object(), settings=settings, github=github  # type: ignore[arg-type]
    )
    preview = session.exec(select(Environment).where(Environment.github_pr_number == 42)).one()
    cloned = session.exec(select(Service).where(Service.environment_id == preview.id)).one()
    deployment = session.exec(select(Deployment).where(Deployment.service_id == cloned.id)).one()
    # Cloning copied the import record to the PR service, which is what the
    # ready notification looks up.
    assert session.exec(
        select(GitHubImport).where(GitHubImport.app_service_id == cloned.id)
    ).one()
    ready = pr_notifications.enqueue_ready_notification(
        session, deployment=deployment, service=cloned, settings=settings
    )
    assert ready is not None
    marker = str(github.upserts[0][3]).splitlines()[0]
    assert ready.body.splitlines()[0] == marker
    assert "ready for `aaaaaaa`" in ready.body


def _production(session: Session) -> Environment:
    return session.exec(select(Environment).where(Environment.is_production.is_(True))).one()


async def _open_pr_and_go_live(session: Session, settings: Settings) -> Environment:
    """Open PR 42 and drive its deployment to live with a queued ready comment."""
    await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    preview = session.exec(select(Environment).where(Environment.github_pr_number == 42)).one()
    app = session.exec(
        select(Service).where(Service.environment_id == preview.id, Service.name == "api")
    ).one()
    deployment = session.exec(select(Deployment).where(Deployment.service_id == app.id)).one()
    deployment.status = DeploymentStatus.LIVE
    session.add(deployment)
    session.commit()
    assert (
        pr_notifications.enqueue_ready_notification(
            session, deployment=deployment, service=app, settings=settings
        )
        is not None
    )
    return preview


@pytest.mark.asyncio
async def test_closing_a_pr_whose_environment_went_live_destroys_it(
    session: Session, tmp_path
) -> None:
    """The ready-comment outbox row must not block the deployment delete.

    Live regression: ``pull_request_notification.deployment_id`` has no ON
    DELETE cascade, so PostgreSQL rejected the purge with a ForeignKeyViolation,
    the webhook returned 500 and every redelivery failed the same way.
    """
    settings = Settings(traefik_dynamic_dir=str(tmp_path), runtime="docker")
    preview = await _open_pr_and_go_live(session, settings)
    assert len(session.exec(select(PullRequestNotification)).all()) == 1

    closed = await handle_pull_request(
        session,
        payload=_payload("closed"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )

    assert closed == {"environments": [str(preview.id)], "detail": "destroyed"}
    assert session.get(Environment, preview.id) is None
    assert session.exec(select(Service).where(Service.environment_id == preview.id)).all() == []
    assert session.exec(select(PullRequestNotification)).all() == []
    assert session.exec(select(Deployment)).all() == []
    # Production and its routing are untouched.
    production = _production(session)
    assert session.exec(select(Service).where(Service.environment_id == production.id)).one()
    assert session.exec(select(Domain).where(Domain.environment_id == production.id)).one()


@pytest.mark.asyncio
async def test_closing_a_live_pr_environment_with_instances_and_a_sent_comment(
    session: Session, tmp_path, monkeypatch
) -> None:
    """A delivered comment and a running instance are purged in FK order too."""
    settings = Settings(traefik_dynamic_dir=str(tmp_path), runtime="kubernetes")
    preview = await _open_pr_and_go_live(session, settings)
    notification = session.exec(select(PullRequestNotification)).one()
    notification.sent_at = notification.created_at
    node = Node(hostname="kind", ip_address="127.0.0.1")
    session.add_all([notification, node])
    session.commit()
    session.add(
        Instance(
            deployment_id=notification.deployment_id,
            node_id=node.id,
            container_id="pod-api",
        )
    )
    session.commit()

    removed: list[str] = []

    async def _no_namespace(environment: Environment, _settings: Settings) -> None:
        removed.append(str(environment.id))

    monkeypatch.setattr(environments_service, "remove_environment_namespace", _no_namespace)
    closed = await handle_pull_request(
        session,
        payload=_payload("closed"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )

    assert closed["detail"] == "destroyed"
    assert removed == [str(preview.id)]
    assert session.get(Environment, preview.id) is None
    assert session.exec(select(PullRequestNotification)).all() == []
    assert session.exec(select(Instance)).all() == []


@pytest.mark.asyncio
async def test_pr_environment_routes_only_services_public_in_production(
    session: Session, tmp_path
) -> None:
    """Private databases must not get a system domain in a PR environment."""
    production = _production(session)
    postgres = Service(
        environment_id=production.id,
        name="postgres",
        kind="database",
        source_repo="acme/shop",
        source_branch="main",
    )
    session.add(postgres)
    session.commit()
    imported = session.exec(select(GitHubImport)).one()
    imported.postgres_service_id = postgres.id
    session.add(imported)
    session.commit()

    github = FakeGitHub()
    settings = Settings(traefik_dynamic_dir=str(tmp_path), runtime="docker", traefik_http_port=8082)
    result = await handle_pull_request(
        session,
        payload=_payload("opened"),
        agent=object(),
        settings=settings,
        github=github,  # type: ignore[arg-type]
    )
    assert result["detail"] == "created"
    preview = session.exec(select(Environment).where(Environment.github_pr_number == 42)).one()
    suffix = preview.project_id.hex[:8]
    preview_domains = session.exec(
        select(Domain).where(Domain.environment_id == preview.id)
    ).all()
    assert [(domain.hostname, domain.is_system) for domain in preview_domains] == [
        (f"api.pr-42-{suffix}.localhost", True)
    ]
    cloned_postgres = session.exec(
        select(Service).where(Service.environment_id == preview.id, Service.name == "postgres")
    ).one()
    assert session.exec(select(Domain).where(Domain.service_id == cloned_postgres.id)).all() == []
    # The queued comment still points at the routed app.
    assert github.comments[-1][3].endswith(f"http://api.pr-42-{suffix}.localhost:8082")


# --------------------------------------------------------------------------
# A PR previews only projects whose production tracks the PR's base branch.
# --------------------------------------------------------------------------


def _develop_project(session: Session) -> uuid.UUID:
    """A second project that imported the ``develop`` branch of the same repository."""
    owner = session.exec(select(User)).first()
    assert owner is not None
    project = Project(name="shop-develop", owner_id=owner.id)
    session.add(project)
    session.commit()
    production = Environment(project_id=project.id, name="production", is_production=True)
    session.add(production)
    session.commit()
    service = Service(
        environment_id=production.id,
        name="api",
        source_repo="acme/shop",
        source_branch="develop",
    )
    session.add(service)
    session.commit()
    session.add(
        Domain(
            environment_id=production.id,
            service_id=service.id,
            hostname=f"api.production-{project.id.hex[:8]}.localhost",
            is_system=True,
        )
    )
    session.commit()
    return project.id


def _pr_projects(session: Session, number: int = 42) -> set[uuid.UUID]:
    return set(
        session.exec(
            select(Environment.project_id).where(Environment.github_pr_number == number)
        ).all()
    )


@pytest.mark.asyncio
async def test_a_pr_into_main_previews_only_projects_tracking_main(
    session: Session, tmp_path
) -> None:
    main_project = session.exec(select(Project.id).where(Project.name == "shop")).one()
    develop_project = _develop_project(session)
    settings = Settings(traefik_dynamic_dir=str(tmp_path))

    result = await handle_pull_request(
        session,
        payload=_payload("opened", base_ref="main"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert result["detail"] == "created"
    assert _pr_projects(session) == {main_project}

    into_develop = await handle_pull_request(
        session,
        payload=_payload("opened", number=43, base_ref="develop"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert into_develop["detail"] == "created"
    assert _pr_projects(session, 43) == {develop_project}


@pytest.mark.asyncio
@pytest.mark.parametrize("base_ref", ["release-2026", None])
async def test_a_pr_into_an_untracked_branch_previews_nothing(
    session: Session, tmp_path, base_ref: str | None
) -> None:
    result = await handle_pull_request(
        session,
        payload=_payload("opened", base_ref=base_ref),
        agent=object(),
        settings=Settings(traefik_dynamic_dir=str(tmp_path)),
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert result == {"environments": [], "detail": NO_TRACKING_PROJECT_DETAIL}
    assert _pr_projects(session) == set()
    assert session.exec(select(Deployment)).all() == []


@pytest.mark.asyncio
async def test_an_existing_pr_environment_keeps_updating_whatever_the_base(
    session: Session, tmp_path
) -> None:
    """Redelivery, pushes and a retargeted base keep matching the PR's environment."""
    develop_project = _develop_project(session)
    settings = Settings(traefik_dynamic_dir=str(tmp_path))
    opened = await handle_pull_request(
        session,
        payload=_payload("opened", base_ref="develop"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert opened["detail"] == "created"
    [preview] = session.exec(select(Environment).where(Environment.github_pr_number == 42)).all()
    assert preview.project_id == develop_project

    # The PR's base was changed to main: main's project gets a new preview,
    # and develop's existing preview keeps receiving the new head.
    pushed = _payload("synchronize", base_ref="main")
    pushed["pull_request"]["head"]["sha"] = "c" * 40  # type: ignore[index]
    result = await handle_pull_request(
        session,
        payload=pushed,
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert result["detail"] == "created"
    assert develop_project in _pr_projects(session)
    assert len(_pr_projects(session)) == 2
    cloned = session.exec(select(Service).where(Service.environment_id == preview.id)).one()
    shas = set(
        session.exec(
            select(Deployment.commit_sha).where(Deployment.service_id == cloned.id)
        ).all()
    )
    assert shas == {"a" * 40, "c" * 40}

    closed = await handle_pull_request(
        session,
        payload=_payload("closed", base_ref="main"),
        agent=object(),
        settings=settings,
        github=FakeGitHub(),  # type: ignore[arg-type]
    )
    assert closed["detail"] == "destroyed"
    assert _pr_projects(session) == set()

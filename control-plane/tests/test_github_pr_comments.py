"""One Rudder comment per marker on a pull request, edited in place.

Every GitHub call is served by ``httpx.MockTransport``; nothing reaches GitHub.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from rudder_cp.config import Settings
from rudder_cp.services import github_app
from rudder_cp.services.github_app import GitHubAppClient, GitHubAppError, comment_marker

MARKER = comment_marker("pr-environment", "00000000-0000-0000-0000-000000000001")
BODY = f"{MARKER}\nRudder PR environment ready: http://api.pr-1.localhost"


class FakeGitHubApi:
    """Answers the issue-comment endpoints and records every request."""

    def __init__(
        self,
        comments: list[dict[str, Any]] | None = None,
        *,
        list_status: int = 200,
        patch_status: int = 200,
        post_status: int = 201,
    ) -> None:
        self.comments = comments or []
        self.list_status = list_status
        self.patch_status = patch_status
        self.post_status = post_status
        self.requests: list[tuple[str, str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        if request.method == "GET":
            if self.list_status != 200:
                return httpx.Response(self.list_status, json={"message": "nope"})
            page = int(request.url.params.get("page", "1"))
            per_page = int(request.url.params.get("per_page", "30"))
            start = (page - 1) * per_page
            return httpx.Response(200, json=self.comments[start : start + per_page])
        if request.method == "PATCH":
            return httpx.Response(self.patch_status, json={})
        return httpx.Response(self.post_status, json={})

    def calls(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.requests]


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> GitHubAppClient:
    async def token(_self: GitHubAppClient, _installation_id: int) -> str:
        return "installation-token"

    monkeypatch.setattr(GitHubAppClient, "_installation_token", token)
    return GitHubAppClient(Settings(_env_file=None))  # type: ignore[call-arg]


def _serve(monkeypatch: pytest.MonkeyPatch, api: FakeGitHubApi) -> None:
    real = httpx.AsyncClient

    def mocked(**kwargs: Any) -> httpx.AsyncClient:
        return real(transport=httpx.MockTransport(api.handle), **kwargs)

    monkeypatch.setattr(github_app.httpx, "AsyncClient", mocked)


def _comment(comment_id: int, body: str, user_type: str = "Bot") -> dict[str, Any]:
    return {"id": comment_id, "body": body, "user": {"login": "x", "type": user_type}}


LIST = ("GET", "/repos/acme/shop/issues/7/comments")
POST = ("POST", "/repos/acme/shop/issues/7/comments")


@pytest.mark.asyncio
async def test_posts_a_new_comment_when_none_is_marked(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeGitHubApi([_comment(1, "an unrelated bot comment")])
    _serve(monkeypatch, api)
    await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)
    assert api.calls() == [LIST, POST]
    assert api.requests[-1][2] == {"body": BODY}


@pytest.mark.asyncio
async def test_edits_the_existing_marked_bot_comment(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeGitHubApi(
        [
            _comment(1, "hello"),
            _comment(55, f"{MARKER}\nRudder PR environment deployment queued: ..."),
        ]
    )
    _serve(monkeypatch, api)
    await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)
    assert api.calls() == [LIST, ("PATCH", "/repos/acme/shop/issues/comments/55")]
    assert api.requests[-1][2] == {"body": BODY}


@pytest.mark.asyncio
async def test_never_edits_a_person_s_comment_that_contains_the_marker(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeGitHubApi([_comment(9, f"{MARKER}\nquoted", user_type="User")])
    _serve(monkeypatch, api)
    await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)
    assert api.calls() == [LIST, POST]


@pytest.mark.asyncio
async def test_another_project_s_marker_is_a_different_comment(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = comment_marker("pr-environment", "00000000-0000-0000-0000-000000000002")
    api = FakeGitHubApi([_comment(3, f"{other}\nRudder PR environment ready: ...")])
    _serve(monkeypatch, api)
    await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)
    assert api.calls() == [LIST, POST]


@pytest.mark.asyncio
async def test_finds_the_marked_comment_on_a_later_page(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    comments = [_comment(i, "chatter", user_type="User") for i in range(1, 101)]
    comments.append(_comment(101, f"{MARKER}\nold"))
    api = FakeGitHubApi(comments)
    _serve(monkeypatch, api)
    await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)
    assert api.calls() == [LIST, LIST, ("PATCH", "/repos/acme/shop/issues/comments/101")]


@pytest.mark.asyncio
async def test_a_comment_deleted_since_listing_is_posted_again(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeGitHubApi([_comment(55, f"{MARKER}\nold")], patch_status=404)
    _serve(monkeypatch, api)
    await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)
    assert api.calls() == [LIST, ("PATCH", "/repos/acme/shop/issues/comments/55"), POST]


@pytest.mark.asyncio
async def test_a_body_without_a_marker_is_always_posted(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outbox rows written before comments carried a marker still deliver."""
    api = FakeGitHubApi([_comment(55, "Rudder PR environment ready: old")])
    _serve(monkeypatch, api)
    await client.upsert_pull_request_comment(1, "acme/shop", 7, "Rudder PR environment ready: x")
    assert api.calls() == [POST]


@pytest.mark.asyncio
async def test_a_network_error_is_raised_as_github_app_error(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Callers catch GitHubAppError; a timeout must not escape as a 500."""

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    api = FakeGitHubApi()
    api.handle = unreachable  # type: ignore[method-assign]
    _serve(monkeypatch, api)
    with pytest.raises(GitHubAppError):
        await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "api",
    [
        pytest.param(FakeGitHubApi(list_status=403), id="list-fails"),
        pytest.param(FakeGitHubApi(post_status=500), id="post-fails"),
        pytest.param(
            FakeGitHubApi([_comment(55, f"{MARKER}\nold")], patch_status=403), id="patch-fails"
        ),
    ],
)
async def test_github_failures_raise_github_app_error(
    client: GitHubAppClient, monkeypatch: pytest.MonkeyPatch, api: FakeGitHubApi
) -> None:
    _serve(monkeypatch, api)
    with pytest.raises(GitHubAppError):
        await client.upsert_pull_request_comment(1, "acme/shop", 7, BODY)

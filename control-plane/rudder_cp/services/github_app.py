"""Minimal GitHub App client for installation-scoped repository imports."""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
import jwt

from rudder_cp.config import Settings


class GitHubAppError(RuntimeError):
    pass


INVALID_PACKAGE_JSON_MESSAGE = "Repository package.json on this branch is not a valid JSON object."


# Hidden first line of a comment Rudder keeps up to date instead of reposting.
# HTML comments do not render on GitHub, so the marker is invisible to readers.
_MARKER_RE = re.compile(r"\A<!-- rudder:[a-z0-9:=_.-]+ -->")
# Upper bound on comment pages scanned for an existing marker (100 per page).
_COMMENT_PAGES = 10


def comment_marker(kind: str, key: str) -> str:
    """Hidden marker naming one Rudder comment, for example one per project."""
    return f"<!-- rudder:{kind}:{key} -->"


def _leading_marker(body: str) -> str | None:
    match = _MARKER_RE.match(body)
    return match.group(0) if match else None


async def _find_marked_comment(
    client: httpx.AsyncClient, repo: str, number: int, marker: str
) -> int | None:
    """Return the id of the earliest bot comment whose body starts with ``marker``."""
    for page in range(1, _COMMENT_PAGES + 1):
        response = await client.get(
            f"/repos/{repo}/issues/{number}/comments",
            params={"per_page": 100, "page": page},
        )
        if response.status_code >= 400:
            raise GitHubAppError(
                f"Could not read pull request comments: GitHub returned {response.status_code}."
            )
        comments = response.json()
        for comment in comments:
            user = comment.get("user") or {}
            # Only a bot comment can be ours; a person quoting the marker
            # must never have their comment edited.
            if user.get("type") == "Bot" and str(comment.get("body") or "").startswith(marker):
                return int(comment["id"])
        if len(comments) < 100:
            return None
    return None


@dataclass(frozen=True, slots=True)
class GitHubRepository:
    full_name: str
    default_branch: str
    private: bool


@dataclass(frozen=True, slots=True)
class GitHubInstallation:
    id: int
    account_login: str
    repository_selection: str
    # GitHub's immutable numeric account ID and its type ("User" or
    # "Organization"). Access to an installation is decided on these, never on
    # the mutable login (see services.github_access).
    account_id: int | None = None
    account_type: str | None = None


def _installation(payload: dict[str, Any]) -> GitHubInstallation:
    account = payload.get("account") or {}
    account_id = account.get("id")
    account_type = account.get("type")
    return GitHubInstallation(
        id=int(payload["id"]),
        account_login=str(account.get("login") or ""),
        repository_selection=str(payload.get("repository_selection") or ""),
        account_id=account_id if isinstance(account_id, int) else None,
        account_type=account_type if isinstance(account_type, str) else None,
    )


class GitHubAppClient:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def configured(self) -> bool:
        return self._settings.github_app_configured

    async def repositories(self, installation_id: int) -> list[GitHubRepository]:
        payload = await self._get(installation_id, "/installation/repositories")
        return [
            GitHubRepository(
                full_name=str(repo["full_name"]),
                default_branch=str(repo["default_branch"]),
                private=bool(repo["private"]),
            )
            for repo in payload.get("repositories", [])
        ]

    async def installations(self) -> list[GitHubInstallation]:
        """List accounts where this Rudder App is installed."""
        payload = await self._app_get("/app/installations")
        return [_installation(installation) for installation in payload]

    async def installation(self, installation_id: int) -> GitHubInstallation | None:
        """Return one installation of this App, or ``None`` when it does not exist."""
        headers = {
            "Authorization": f"Bearer {self._app_jwt()}",
            "Accept": "application/vnd.github+json",
        }
        async with httpx.AsyncClient(base_url="https://api.github.com", headers=headers) as client:
            response = await client.get(f"/app/installations/{int(installation_id)}")
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise GitHubAppError("Could not read the GitHub App installation.")
        payload = response.json()
        if not isinstance(payload, dict):
            raise GitHubAppError("Could not read the GitHub App installation.")
        return _installation(payload)

    async def branches(self, installation_id: int, repo: str) -> list[str]:
        payload = await self._get(installation_id, f"/repos/{repo}/branches")
        return [str(branch["name"]) for branch in payload]

    async def package_json(self, installation_id: int, repo: str, branch: str) -> dict[str, Any]:
        """Return the branch's ``package.json``, or ``{}`` when it has none.

        A missing manifest is not an error: a repository can be imported from
        its Compose file alone, and an empty manifest simply proposes no Node
        add-ons or processes. A manifest that exists but is not a JSON object
        is refused, because silently ignoring it would hide a broken branch.
        """
        content = await self.file_at_ref(installation_id, repo, branch, "package.json")
        if content is None:
            return {}
        try:
            manifest = json.loads(content)
        except ValueError as exc:
            raise GitHubAppError(INVALID_PACKAGE_JSON_MESSAGE) from exc
        if not isinstance(manifest, dict):
            raise GitHubAppError(INVALID_PACKAGE_JSON_MESSAGE)
        return manifest

    async def file_at_ref(
        self, installation_id: int, repo: str, branch: str, path: str
    ) -> str | None:
        """Return one UTF-8 repository file, or ``None`` when it is absent."""
        payload = await self._get_optional(
            installation_id, f"/repos/{repo}/contents/{path}?ref={branch}"
        )
        if payload is None:
            return None
        try:
            return base64.b64decode(str(payload["content"])).decode()
        except (KeyError, ValueError, UnicodeDecodeError) as exc:
            raise GitHubAppError(f"Repository file {path} is not valid UTF-8 content.") from exc

    async def installation_token(self, installation_id: int) -> str:
        """Mint a short-lived installation token for a source checkout."""
        return await self._installation_token(installation_id)

    async def comment_on_pull_request(
        self, installation_id: int, repo: str, number: int, body: str
    ) -> None:
        """Post the stable environment URL through the installation token."""
        token = await self._installation_token(installation_id)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        async with httpx.AsyncClient(base_url="https://api.github.com", headers=headers) as client:
            response = await client.post(
                f"/repos/{repo}/issues/{number}/comments", json={"body": body}
            )
        if response.status_code >= 400:
            raise GitHubAppError(
                f"Could not comment on pull request: GitHub returned {response.status_code}."
            )

    async def upsert_pull_request_comment(
        self, installation_id: int, repo: str, number: int, body: str
    ) -> None:
        """Keep one Rudder comment per marker on a pull request, editing it in place.

        ``body`` must start with a marker line built by :func:`comment_marker`.
        The first comment on the pull request whose body starts with that marker
        and was written by a bot is edited; when there is none (or it was
        deleted meanwhile) a new comment is posted. A body without a marker is
        always posted as a new comment.

        Every failure, including a network error or timeout, is raised as
        :class:`GitHubAppError` so callers can log it without failing a webhook.
        """
        try:
            await self._upsert_pull_request_comment(installation_id, repo, number, body)
        except httpx.HTTPError as exc:
            raise GitHubAppError(
                f"Could not comment on pull request: {type(exc).__name__} talking to GitHub."
            ) from exc

    async def _upsert_pull_request_comment(
        self, installation_id: int, repo: str, number: int, body: str
    ) -> None:
        marker = _leading_marker(body)
        token = await self._installation_token(installation_id)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        async with httpx.AsyncClient(base_url="https://api.github.com", headers=headers) as client:
            existing_id = (
                await _find_marked_comment(client, repo, number, marker) if marker else None
            )
            response = None
            if existing_id is not None:
                response = await client.patch(
                    f"/repos/{repo}/issues/comments/{existing_id}", json={"body": body}
                )
                if response.status_code == 404:
                    response = None  # deleted since it was listed: post a fresh one
            if response is None:
                response = await client.post(
                    f"/repos/{repo}/issues/{number}/comments", json={"body": body}
                )
        if response.status_code >= 400:
            raise GitHubAppError(
                f"Could not comment on pull request: GitHub returned {response.status_code}."
            )

    async def _get(self, installation_id: int, path: str) -> Any:
        token = await self._installation_token(installation_id)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        async with httpx.AsyncClient(base_url="https://api.github.com", headers=headers) as client:
            response = await client.get(path)
        if response.status_code >= 400:
            raise GitHubAppError(f"GitHub returned {response.status_code}: {response.text[:200]}")
        return response.json()

    async def _get_optional(self, installation_id: int, path: str) -> Any | None:
        token = await self._installation_token(installation_id)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        async with httpx.AsyncClient(base_url="https://api.github.com", headers=headers) as client:
            response = await client.get(path)
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise GitHubAppError(f"GitHub returned {response.status_code}: {response.text[:200]}")
        return response.json()

    async def _installation_token(self, installation_id: int) -> str:
        if not self.configured:
            raise GitHubAppError("GitHub App credentials are not configured.")
        app_jwt = self._app_jwt()
        async with httpx.AsyncClient(base_url="https://api.github.com") as client:
            response = await client.post(
                f"/app/installations/{installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {app_jwt}",
                    "Accept": "application/vnd.github+json",
                },
            )
        if response.status_code >= 400:
            raise GitHubAppError("Could not authorize this GitHub App installation.")
        return str(response.json()["token"])

    def _app_jwt(self) -> str:
        if not self.configured:
            raise GitHubAppError("GitHub App credentials are not configured.")
        now = int(time.time())
        key = self._settings.resolved_github_app_private_key.replace("\\n", "\n")
        return jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": self._settings.github_app_id},
            key,
            algorithm="RS256",
        )

    async def _app_get(self, path: str) -> Any:
        headers = {
            "Authorization": f"Bearer {self._app_jwt()}",
            "Accept": "application/vnd.github+json",
        }
        async with httpx.AsyncClient(base_url="https://api.github.com", headers=headers) as client:
            response = await client.get(path)
        if response.status_code >= 400:
            raise GitHubAppError("Could not list GitHub App installations.")
        return response.json()

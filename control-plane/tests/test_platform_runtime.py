"""GET /platform/runtime: which runtime target this control plane runs on.

The endpoint is read-only, authenticated, and must never echo a cloud project,
account, region, domain, registry, bucket, or credential: only the target name
and fixed status strings that match docs/multi-cloud.md.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from rudder_cp.config import Settings, get_settings
from rudder_cp.db import get_session
from rudder_cp.models import User
from rudder_cp.routers import auth as auth_router
from rudder_cp.routers import platform as platform_router
from rudder_cp.routers.platform import runtime_target
from rudder_cp.security import issue_token

# Values that identify a real installation. None of them may reach the response.
SENSITIVE = {
    "base_domain": "apps.sensitive-domain.example",
    "kubernetes_public_domain": "apps.sensitive-domain.example",
    "registry": "123456789012.dkr.ecr.eu-west-1.amazonaws.com/rudder",
    "gcp_project_id": "sensitive-gcp-project",
    "aws_region": "eu-west-1",
    "kubernetes_backup_gcs_bucket": "sensitive-backup-bucket",
    "agent_shared_secret": "sensitive-agent-secret",
    "jwt_secret": "sensitive-jwt-secret",
}


def _settings(**values: Any) -> Settings:
    """Settings without validation, so a managed target needs no cluster."""
    return Settings.model_construct(**values)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            {"runtime": "docker"},
            ("docker", "docker", "Local Docker", "verified", "Verified locally"),
        ),
        (
            # The Kubernetes target is irrelevant while the Docker runtime runs.
            {"runtime": "docker", "kubernetes_target": "gke"},
            ("docker", "docker", "Local Docker", "verified", "Verified locally"),
        ),
        (
            {"runtime": "kubernetes", "kubernetes_target": "kind"},
            ("kubernetes", "kind", "Kind", "verified", "Verified locally"),
        ),
        (
            {"runtime": "kubernetes", "kubernetes_target": "gke"},
            (
                "kubernetes",
                "gke",
                "GKE",
                "verified_historical",
                "Verified through 2026-08-15; paused for cost since 2026-12-20",
            ),
        ),
        (
            {"runtime": "kubernetes", "kubernetes_target": "eks"},
            (
                "kubernetes",
                "eks",
                "EKS",
                "not_verified",
                "Implemented and contract-tested; never run on a real EKS cluster",
            ),
        ),
        (
            {"runtime": "kubernetes", "kubernetes_target": "aks"},
            (
                "kubernetes",
                "aks",
                "AKS",
                "not_verified",
                "Implemented and contract-tested; never run on a real AKS cluster",
            ),
        ),
    ],
)
def test_each_target_has_an_honest_label(
    values: dict[str, Any], expected: tuple[str, str, str, str, str]
) -> None:
    read = runtime_target(_settings(**values))

    assert (read.runtime, read.target, read.label, read.status, read.status_label) == expected


@pytest.mark.parametrize("target", ["eks", "aks"])
def test_aws_and_azure_are_never_called_verified(target: str) -> None:
    read = runtime_target(_settings(runtime="kubernetes", kubernetes_target=target))

    assert read.status == "not_verified"
    assert "verified" not in read.status_label.lower()
    assert "available" not in read.status_label.lower()


@pytest.fixture(name="engine")
def engine_fixture() -> Iterator[Engine]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    yield engine
    SQLModel.metadata.drop_all(engine)


@pytest.fixture(name="token")
def token_fixture(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("RUDDER_JWT_SECRET", "platform-runtime-test-secret")
    get_settings.cache_clear()
    with Session(engine) as session:
        user = User(email="owner@example.com", password_hash="x")
        session.add(user)
        session.commit()
        token = issue_token(user.id).token
    try:
        yield token
    finally:
        get_settings.cache_clear()


def _client(engine: Engine, settings: Settings) -> TestClient:
    app = FastAPI()
    # Mounted exactly as main.py mounts every protected router.
    app.include_router(platform_router.router, dependencies=[Depends(auth_router.get_current_user)])
    app.add_exception_handler(auth_router.ApiError, auth_router.api_error_handler)

    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app)


def test_runtime_target_requires_a_session(engine: Engine, token: str) -> None:
    del token
    client = _client(engine, _settings(runtime="docker"))

    assert client.get("/platform/runtime").status_code == 401


def test_runtime_target_reports_the_configured_target(engine: Engine, token: str) -> None:
    client = _client(engine, _settings(runtime="kubernetes", kubernetes_target="kind"))

    response = client.get("/platform/runtime", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.json() == {
        "runtime": "kubernetes",
        "target": "kind",
        "label": "Kind",
        "status": "verified",
        "status_label": "Verified locally",
    }


@pytest.mark.parametrize("target", ["gke", "eks", "aks"])
def test_runtime_target_never_exposes_installation_details(
    engine: Engine, token: str, target: str
) -> None:
    settings = _settings(runtime="kubernetes", kubernetes_target=target, **SENSITIVE)
    client = _client(engine, settings)

    response = client.get("/platform/runtime", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"runtime", "target", "label", "status", "status_label"}
    raw = json.dumps(body)
    for value in SENSITIVE.values():
        assert value not in raw

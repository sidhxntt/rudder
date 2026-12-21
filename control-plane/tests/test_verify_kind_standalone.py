"""Unit coverage for the standalone-services Kind verifier's setup."""

import importlib.util
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings, get_settings
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    GitHubImport,
    GitHubImportService,
    Service,
    ServiceManagedCapabilities,
)

SCRIPTS = Path(__file__).parents[1] / "scripts"


def _verifier():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "verify_kind_standalone", SCRIPTS / "verify_kind_standalone.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("RUDDER_SECRET_KEYS", Fernet.generate_key().decode())
    get_settings.cache_clear()
    engine = create_engine(f"sqlite:///{tmp_path / 'verifier.db'}")
    SQLModel.metadata.create_all(engine)
    yield engine
    SQLModel.metadata.drop_all(engine)
    get_settings.cache_clear()


async def test_verifier_creates_direct_services_without_any_github_import(engine) -> None:
    verifier = _verifier()
    settings = Settings(runtime="kubernetes", secret_keys="")

    created = await verifier.create_standalone_services(engine, settings, "abc12345")

    assert created.namespace == f"rudder-{created.environment_id.hex[:12]}"
    assert created.host == "whoami.standalone-abc12345.localhost"
    with Session(engine) as session:
        assert session.exec(select(GitHubImport)).all() == []
        assert session.exec(select(GitHubImportService)).all() == []
        whoami = session.get(Service, created.whoami_id)
        assert whoami.build_config == {"managed_image": verifier.WHOAMI_IMAGE}
        capability = session.exec(
            select(ServiceManagedCapabilities).where(
                ServiceManagedCapabilities.service_id == created.postgres_id
            )
        ).one()
        assert (capability.source, capability.database_engine) == ("catalog", "postgres")

    deployment_id = verifier.queue_deploy(engine, settings, created.whoami_id)
    with Session(engine) as session:
        queued = session.get(Deployment, deployment_id)
        assert queued.status is DeploymentStatus.QUEUED
        assert queued.service_id == created.whoami_id


def test_verifier_never_hands_a_release_to_a_docker_agent() -> None:
    source = (SCRIPTS / "verify_kind_standalone.py").read_text()
    assert "agent=object()" in source
    assert "GitHubImport" not in source


def test_verifier_writes_only_inside_its_scratch_directory(tmp_path) -> None:
    """Regression: service deletion rendered Traefik files to /traefik/dynamic."""
    settings = _verifier().verifier_settings(tmp_path, 300)

    assert settings.runtime == "kubernetes"
    assert settings.kubernetes_postgres_operator == "cloudnativepg"
    assert Path(settings.traefik_dynamic_dir).is_relative_to(tmp_path)
    assert Path(settings.build_log_dir).is_relative_to(tmp_path)

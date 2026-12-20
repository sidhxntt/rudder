"""The startup guard against shipped placeholder secrets on public installs."""

from __future__ import annotations

from typing import Any

import pytest

from rudder_cp.config import Settings
from rudder_cp.security import (
    InsecureConfiguration,
    UnsafeDefaultSecrets,
    verify_deployment_secrets,
)

# Distinctive so a leak into the error message is unambiguous. These are test
# fixtures, not real secrets, hence the gitleaks:allow markers.
AGENT_SECRET = "agent-secret-0f3c9e1d7b2a4c6e8f0a1b3c5d7e9f11"  # gitleaks:allow
ADMIN_PASSWORD = "admin-password-6a8c0e2f4b6d8f0a"  # gitleaks:allow
JWT_SECRET = "jwt-secret-9e7c5a3b1d0f2e4c6a8b0d2f4e6a8c0b"  # gitleaks:allow

SAFE_SECRETS = {
    "agent_shared_secret": AGENT_SECRET,
    "admin_password": ADMIN_PASSWORD,
    "jwt_secret": JWT_SECRET,
}

# The exact shape infra/kubernetes/platform/control-plane.yaml gives the Pod
# (minus secrets, which come from Secret Manager).
GKE = {
    "runtime": "kubernetes",
    "kubernetes_target": "gke",
    "base_domain": "rudder.example.com",
    "kubernetes_public_domain": "rudder.example.com",
    "kubernetes_certificate_issuer": "rudder-letsencrypt-prod",
    "registry": "asia-south1-docker.pkg.dev/project/rudder",
}
# Docker runtime behind Traefik with Let's Encrypt.
DOCKER_ACME = {"tls_mode": "acme", "base_domain": "rudder.example.com"}
# A public Docker install that forgot ACME is still public.
DOCKER_PUBLIC_HTTP = {"base_domain": "rudder.example.com"}

PUBLIC_MODES = pytest.mark.parametrize(
    "mode",
    [GKE, DOCKER_ACME, DOCKER_PUBLIC_HTTP],
    ids=["gke", "docker-acme", "docker-public-http"],
)

_ISOLATED_ENV = (
    "RUDDER_AGENT_SHARED_SECRET",
    "RUDDER_ADMIN_PASSWORD",
    "RUDDER_JWT_SECRET",
    "RUDDER_BASE_DOMAIN",
    "RUDDER_TLS_MODE",
    "RUDDER_RUNTIME",
    "RUDDER_KUBERNETES_TARGET",
    "RUDDER_KUBERNETES_PUBLIC_DOMAIN",
    "RUDDER_KUBERNETES_CERTIFICATE_ISSUER",
    "RUDDER_REGISTRY",
    "RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT",
    "RUDDER_KUBERNETES_BACKUP_S3_BUCKET",
    "RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY",
    "RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY",
)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shipped defaults only: no developer shell or CI value may leak in."""
    for name in _ISOLATED_ENV:
        monkeypatch.delenv(name, raising=False)


def make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[call-arg]


# --- local development stays zero-config -------------------------------------


def test_shipped_defaults_are_local_and_pass() -> None:
    settings = make_settings()

    assert settings.is_public_deployment is False
    # The defaults really are unsafe; the guard simply does not apply locally.
    assert settings.unsafe_default_secrets == [
        "RUDDER_AGENT_SHARED_SECRET",
        "RUDDER_ADMIN_PASSWORD",
        "RUDDER_JWT_SECRET",
    ]
    verify_deployment_secrets(settings)


def test_env_example_local_values_pass() -> None:
    """`.env.example` leaves the agent secret and JWT secret blank."""
    verify_deployment_secrets(
        make_settings(
            agent_shared_secret="",
            jwt_secret="",
            admin_password="change-me",
            tls_mode="off",
            base_domain="localhost",
        )
    )


def test_kind_flow_passes_with_default_secrets() -> None:
    """docker-compose.kind.yml switches the runtime but not the domain or TLS."""
    settings = make_settings(
        runtime="kubernetes",
        kubernetes_target="kind",
        registry="kind-registry:5000",
        kubernetes_backup_s3_endpoint="http://minio:9000",
        kubernetes_backup_s3_bucket="rudder-backups",
        kubernetes_backup_s3_access_key="rudder-local",
        kubernetes_backup_s3_secret_key="rudder-local-backup-password",
    )
    assert settings.is_public_deployment is False
    verify_deployment_secrets(settings)


@pytest.mark.parametrize("domain", ["localhost", "LOCALHOST", "rudder.localhost", "localhost."])
def test_localhost_names_are_local(domain: str) -> None:
    assert make_settings(base_domain=domain).is_public_deployment is False


# --- public deployments must set every secret --------------------------------


@PUBLIC_MODES
def test_public_modes_are_detected(mode: dict[str, str]) -> None:
    assert make_settings(**mode).is_public_deployment is True


def test_acme_alone_counts_as_public() -> None:
    """ACME is an explicit public opt-in even before the domain is changed."""
    assert make_settings(tls_mode="acme").public_deployment_reasons == ["RUDDER_TLS_MODE=acme"]


@PUBLIC_MODES
def test_public_deployment_with_every_secret_set_passes(mode: dict[str, str]) -> None:
    verify_deployment_secrets(make_settings(**mode, **SAFE_SECRETS))


@PUBLIC_MODES
@pytest.mark.parametrize(
    ("field", "unsafe_value", "env_var"),
    [
        ("agent_shared_secret", "secret", "RUDDER_AGENT_SHARED_SECRET"),
        ("agent_shared_secret", "", "RUDDER_AGENT_SHARED_SECRET"),
        ("agent_shared_secret", "   ", "RUDDER_AGENT_SHARED_SECRET"),
        ("admin_password", "change-me", "RUDDER_ADMIN_PASSWORD"),
        ("admin_password", "", "RUDDER_ADMIN_PASSWORD"),
        ("jwt_secret", "", "RUDDER_JWT_SECRET"),
        ("jwt_secret", "   ", "RUDDER_JWT_SECRET"),
    ],
)
def test_each_unsafe_secret_refuses_to_start(
    mode: dict[str, str], field: str, unsafe_value: str, env_var: str
) -> None:
    settings = make_settings(**mode, **{**SAFE_SECRETS, field: unsafe_value})

    with pytest.raises(UnsafeDefaultSecrets) as caught:
        verify_deployment_secrets(settings)

    assert env_var in str(caught.value)
    # Only the offending variable is flagged, so the operator fixes the right one.
    assert settings.unsafe_default_secrets == [env_var]


@PUBLIC_MODES
def test_error_lists_every_unsafe_setting_and_never_a_value(mode: dict[str, str]) -> None:
    settings = make_settings(**mode)  # all three secrets at shipped defaults

    with pytest.raises(UnsafeDefaultSecrets) as caught:
        verify_deployment_secrets(settings)

    message = str(caught.value)
    for env_var in ("RUDDER_AGENT_SHARED_SECRET", "RUDDER_ADMIN_PASSWORD", "RUDDER_JWT_SECRET"):
        assert env_var in message
    assert "change-me" not in message
    assert "'secret'" not in message and '"secret"' not in message


def test_error_never_contains_configured_values() -> None:
    """A real (if partial) configuration must not be echoed into logs."""
    settings = make_settings(
        **GKE, agent_shared_secret=AGENT_SECRET, admin_password=ADMIN_PASSWORD, jwt_secret=""
    )

    with pytest.raises(UnsafeDefaultSecrets) as caught:
        verify_deployment_secrets(settings)

    message = str(caught.value)
    assert AGENT_SECRET not in message
    assert ADMIN_PASSWORD not in message
    assert "RUDDER_KUBERNETES_TARGET=gke" in message


def test_unsafe_default_secrets_is_an_insecure_configuration() -> None:
    """Existing handlers for InsecureConfiguration also catch the new error."""
    assert issubclass(UnsafeDefaultSecrets, InsecureConfiguration)


# --- startup wiring ----------------------------------------------------------


def test_lifespan_refuses_to_start_a_public_install_with_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from rudder_cp import main
    from rudder_cp.config import get_settings

    # Set explicitly: environment variables outrank any local .env file.
    monkeypatch.setenv("RUDDER_ADMIN_PASSWORD", "change-me")
    monkeypatch.setenv("RUDDER_TLS_MODE", "acme")
    monkeypatch.setenv("RUDDER_BASE_DOMAIN", "rudder.example.com")
    # Keep the earlier Fernet check green so this test isolates the new guard.
    monkeypatch.setattr(main, "verify_secret_keys", lambda: None)
    get_settings.cache_clear()
    try:
        app = main.create_app()
        with pytest.raises(UnsafeDefaultSecrets), TestClient(app):
            pass
    finally:
        get_settings.cache_clear()

"""The BuildKit build path for a managed registry: push credentials, mTLS, digests."""

from __future__ import annotations

import base64
import json
import os
import stat
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID, uuid4

import pytest

from rudder_cp.config import Settings
from rudder_cp.logs.store import BuildLogStore
from rudder_cp.runtime.providers.base import (
    BackupObjectStore,
    CloudProvider,
    ImageBuilder,
    RegistryCredentials,
    WorkloadPlacement,
)
from rudder_cp.services import builder
from rudder_cp.services.builder import BuildRequest

REGISTRY = "123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder"
SERVICE_ID = UUID("11111111-2222-3333-4444-555555555555")
DIGEST = "sha256:" + "d" * 64
PASSWORD = "short-lived-registry-password"


class FakeDigestProvider(CloudProvider):
    """A BuildKit provider that pushes with credentials and pins digests."""

    name: ClassVar[Any] = "eks"
    display_name: ClassVar[str] = "Fake"
    image_builder: ClassVar[ImageBuilder] = "buildkit"
    requires_immutable_digest: ClassVar[bool] = True
    registry_insecure: ClassVar[bool] = False

    def __init__(self, settings: Settings, events: list[object]) -> None:
        super().__init__(settings)
        self.events = events

    def workload_placement(self) -> WorkloadPlacement:
        return WorkloadPlacement()

    def certificate_issuer(self) -> str:
        return "issuer"

    def validate_image_reference(self, image: str) -> str:
        self.events.append(("validate", image))
        if "@sha256:" not in image:
            raise ValueError("Fake releases require a digest.")
        return image

    async def ensure_image_repository(self, repository: str) -> None:
        self.events.append(("ensure-repository", repository))

    async def registry_credentials(self) -> RegistryCredentials | None:
        self.events.append("credentials")
        return RegistryCredentials(
            registry_host="123456789012.dkr.ecr.ap-south-1.amazonaws.com",
            username="AWS",
            password=PASSWORD,
        )

    def backup_store(self) -> BackupObjectStore | None:
        return None

    def accounting_node_hostname(self) -> str | None:
        return "fake-runtime"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "registry": REGISTRY,
        "secret_keys": "",
        "buildkit_addr": "tcp://buildkitd.rudder-build.svc.cluster.local:1234",
        "buildkit_tls_ca_file": "/var/run/rudder/buildkit-tls/ca.crt",
        "buildkit_tls_cert_file": "/var/run/rudder/buildkit-tls/tls.crt",
        "buildkit_tls_key_file": "/var/run/rudder/buildkit-tls/tls.key",
        "buildkit_tls_server_name": "buildkitd.rudder-build.svc.cluster.local",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def _request() -> BuildRequest:
    return BuildRequest(
        deployment_id=uuid4(),
        service_id=SERVICE_ID,
        source_repo="acme/shop",
        source_branch="main",
        commit_sha="a" * 40,
        dockerfile_path=None,
        container_port=3000,
        start_command=None,
    )


async def _fake_clone(_request, _sha, repo_dir, _store, _settings) -> None:
    repo_dir.mkdir(parents=True)
    (repo_dir / "package.json").write_text(
        '{"scripts":{"start":"node index.js"}}', encoding="utf-8"
    )
    (repo_dir / "index.js").write_text("console.log('ready')\n", encoding="utf-8")


def _install(
    monkeypatch: pytest.MonkeyPatch, events: list[object], *, exit_code: int = 0
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def provider_for(settings: Settings) -> FakeDigestProvider:
        return FakeDigestProvider(settings, events)

    def inspect_and_write_metadata(command: list[str], env: dict[str, str]) -> None:
        captured["command"] = command
        captured["env"] = env
        config_dir = Path(env["DOCKER_CONFIG"])
        captured["config_dir"] = config_dir
        captured["dir_mode"] = stat.S_IMODE(config_dir.stat().st_mode)
        config_file = config_dir / "config.json"
        captured["file_mode"] = stat.S_IMODE(config_file.stat().st_mode)
        captured["config"] = json.loads(config_file.read_text(encoding="utf-8"))
        metadata_file = Path(command[command.index("--metadata-file") + 1])
        metadata_file.write_text(json.dumps({"containerimage.digest": DIGEST}), encoding="utf-8")

    async def fake_stream(command, request, store, settings, *, env=None, secrets=(), **_kwargs):
        events.append("buildctl")
        inspect_and_write_metadata(command, env)
        # buildctl echoing a credential must never reach the build log.
        await builder._log(
            store,
            request,
            builder._scrub(
                f"pushing with {PASSWORD} and {captured['config']['auths']}",
                settings,
                request.git_token,
                secrets=secrets,
            ),
        )
        return exit_code

    monkeypatch.setattr(builder, "cloud_provider", provider_for)
    monkeypatch.setattr(builder, "_clone_at_sha", _fake_clone)
    monkeypatch.setattr(builder, "_stream", fake_stream)
    return captured


@pytest.mark.asyncio
async def test_buildkit_push_uses_a_private_docker_config_and_returns_a_digest(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[object] = []
    captured = _install(monkeypatch, events)
    store = BuildLogStore(tmp_path / "logs")
    request = _request()

    result = await builder.build_image(request, store, _settings())

    repository = f"{REGISTRY}/{SERVICE_ID}"
    assert result.image_tag == f"{repository}@{DIGEST}"
    assert result.commit_sha == "a" * 40
    # The repository exists and the credential is fetched before buildctl runs.
    assert events == [
        ("ensure-repository", repository),
        "credentials",
        "buildctl",
        ("validate", f"{repository}@{DIGEST}"),
    ]

    expected_auth = base64.b64encode(f"AWS:{PASSWORD}".encode()).decode()
    assert captured["config"] == {
        "auths": {"123456789012.dkr.ecr.ap-south-1.amazonaws.com": {"auth": expected_auth}}
    }
    assert captured["dir_mode"] == 0o700
    assert captured["file_mode"] == 0o600
    # Only the buildctl subprocess sees the config; nothing leaks globally.
    assert captured["env"]["DOCKER_CONFIG"] == str(captured["config_dir"])
    assert captured["env"].get("PATH") == os.environ.get("PATH")
    assert "DOCKER_CONFIG" not in os.environ or os.environ["DOCKER_CONFIG"] != str(
        captured["config_dir"]
    )
    assert not captured["config_dir"].exists()

    log = (tmp_path / "logs" / f"{request.deployment_id}.log").read_text(encoding="utf-8")
    assert PASSWORD not in log
    assert expected_auth not in log
    assert "***" in log


@pytest.mark.asyncio
async def test_buildkit_command_carries_mtls_metadata_and_tls_registry(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _install(monkeypatch, [])

    await builder.build_image(_request(), BuildLogStore(tmp_path / "logs"), _settings())

    command = captured["command"]
    assert command[:12] == [
        "buildctl",
        "--addr",
        "tcp://buildkitd.rudder-build.svc.cluster.local:1234",
        "--tlscacert",
        "/var/run/rudder/buildkit-tls/ca.crt",
        "--tlscert",
        "/var/run/rudder/buildkit-tls/tls.crt",
        "--tlskey",
        "/var/run/rudder/buildkit-tls/tls.key",
        "--tlsservername",
        "buildkitd.rudder-build.svc.cluster.local",
        "build",
    ]
    output = command[command.index("--output") + 1]
    assert output == f"type=image,name={REGISTRY}/{SERVICE_ID}:{'a' * 40},push=true"
    assert "registry.insecure=true" not in output
    assert command[command.index("--metadata-file") + 1].endswith("/buildkit-metadata.json")


@pytest.mark.asyncio
async def test_server_name_is_optional(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _install(monkeypatch, [])

    await builder.build_image(
        _request(), BuildLogStore(tmp_path / "logs"), _settings(buildkit_tls_server_name="")
    )

    assert "--tlsservername" not in captured["command"]
    assert "--tlskey" in captured["command"]


@pytest.mark.asyncio
async def test_docker_config_is_removed_when_the_build_fails(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _install(monkeypatch, [], exit_code=1)

    with pytest.raises(builder.BuildFailed, match="Image build failed"):
        await builder.build_image(_request(), BuildLogStore(tmp_path / "logs"), _settings())

    assert not captured["config_dir"].exists()


def test_tls_flags_need_all_three_files() -> None:
    assert builder._buildkit_tls_flags(_settings(buildkit_tls_key_file="")) == []
    assert builder._buildkit_tls_flags(Settings(_env_file=None, secret_keys="")) == []  # type: ignore[call-arg]


def test_scrub_removes_per_build_secrets() -> None:
    settings = Settings(_env_file=None, secret_keys="", github_token="git-token")  # type: ignore[call-arg]

    assert (
        builder._scrub("git-token registry-password", settings, secrets=("registry-password",))
        == "*** ***"
    )

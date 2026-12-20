"""The read-only GKE preflight check of the control-plane runtime secret.

Everything here runs against a fake ``gcloud`` on ``PATH``. No test talks to
Google Cloud. The fixture values are distinctive so a leak into the output is
unambiguous; they are test fixtures, not real secrets.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from rudder_cp.config import UNSAFE_SECRET_VALUES, Settings

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECKER = REPOSITORY_ROOT / "control-plane/scripts/check_runtime_secret.py"
PREFLIGHT = REPOSITORY_ROOT / "infra/gcp/scripts/preflight-gke.sh"

AGENT_SECRET = "agent-secret-preflight-4b1d9e2c7a"  # gitleaks:allow
ADMIN_PASSWORD = "admin-password-preflight-8c3f0a6d"  # gitleaks:allow
JWT_SECRET = "jwt-secret-preflight-2e9a7c5b1d3f"  # gitleaks:allow
FERNET_KEY = Fernet.generate_key().decode()

GOOD_PAYLOAD: dict[str, object] = {
    "RUDDER_AGENT_SHARED_SECRET": AGENT_SECRET,
    "RUDDER_ADMIN_PASSWORD": ADMIN_PASSWORD,
    "RUDDER_JWT_SECRET": JWT_SECRET,
    "RUDDER_SECRET_KEYS": FERNET_KEY,
    "RUDDER_GITHUB_APP_ID": "12345",
}
SECRET_VALUES = (AGENT_SECRET, ADMIN_PASSWORD, JWT_SECRET, FERNET_KEY)
CHECKED = (
    "RUDDER_AGENT_SHARED_SECRET",
    "RUDDER_ADMIN_PASSWORD",
    "RUDDER_JWT_SECRET",
    "RUDDER_SECRET_KEYS",
)


def _payload(**changes: object) -> dict[str, object]:
    payload = dict(GOOD_PAYLOAD)
    for key, value in changes.items():
        if value is None:
            payload.pop(key)
        else:
            payload[key] = value
    return payload


def _run_checker(stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER)],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_no_values(output: str) -> None:
    for value in SECRET_VALUES:
        assert value not in output


# --- one source of truth -------------------------------------------------------


def test_unsafe_values_cover_the_shipped_placeholders() -> None:
    assert UNSAFE_SECRET_VALUES == {
        "RUDDER_AGENT_SHARED_SECRET": frozenset({"", "secret"}),
        "RUDDER_ADMIN_PASSWORD": frozenset({"", "change-me"}),
        "RUDDER_JWT_SECRET": frozenset({""}),
    }


def test_startup_guard_and_preflight_share_the_same_rule() -> None:
    """The startup guard flags exactly the keys the shared mapping names."""

    shipped = Settings(_env_file=None, agent_shared_secret="secret", jwt_secret="")
    assert shipped.unsafe_default_secrets == list(UNSAFE_SECRET_VALUES)

    checker = CHECKER.read_text(encoding="utf-8")
    assert "from rudder_cp.config import UNSAFE_SECRET_VALUES" in checker
    assert "build_fernet" in checker


# --- checker -------------------------------------------------------------------


def test_good_payload_reports_every_key_ok() -> None:
    result = _run_checker(json.dumps(GOOD_PAYLOAD))

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [f"{name}: OK" for name in CHECKED]
    _assert_no_values(result.stdout + result.stderr)


@pytest.mark.parametrize(
    ("changes", "name", "status"),
    [
        ({"RUDDER_JWT_SECRET": None}, "RUDDER_JWT_SECRET", "MISSING"),
        ({"RUDDER_SECRET_KEYS": None}, "RUDDER_SECRET_KEYS", "MISSING"),
        ({"RUDDER_ADMIN_PASSWORD": "change-me"}, "RUDDER_ADMIN_PASSWORD", "UNSAFE"),
        ({"RUDDER_AGENT_SHARED_SECRET": "secret"}, "RUDDER_AGENT_SHARED_SECRET", "UNSAFE"),
        ({"RUDDER_AGENT_SHARED_SECRET": " secret "}, "RUDDER_AGENT_SHARED_SECRET", "UNSAFE"),
        ({"RUDDER_JWT_SECRET": ""}, "RUDDER_JWT_SECRET", "UNSAFE"),
        ({"RUDDER_JWT_SECRET": "   "}, "RUDDER_JWT_SECRET", "UNSAFE"),
        ({"RUDDER_ADMIN_PASSWORD": 42}, "RUDDER_ADMIN_PASSWORD", "UNSAFE"),
        ({"RUDDER_SECRET_KEYS": ""}, "RUDDER_SECRET_KEYS", "UNSAFE"),
        ({"RUDDER_SECRET_KEYS": "not-a-fernet-key"}, "RUDDER_SECRET_KEYS", "UNSAFE"),
        (
            {"RUDDER_SECRET_KEYS": f"{FERNET_KEY},not-a-fernet-key"},
            "RUDDER_SECRET_KEYS",
            "UNSAFE",
        ),
    ],
)
def test_bad_key_is_reported_by_name_only(
    changes: dict[str, object], name: str, status: str
) -> None:
    result = _run_checker(json.dumps(_payload(**changes)))

    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert f"{name}: {status}" in lines
    assert [line for line in lines if not line.endswith(": OK")] == [f"{name}: {status}"]
    _assert_no_values(result.stdout + result.stderr)
    assert "not-a-fernet-key" not in result.stdout + result.stderr


@pytest.mark.parametrize("stdin", ["", "not json " + JWT_SECRET, '["a", "list"]'])
def test_payload_that_is_not_a_json_object_fails_without_echoing_it(stdin: str) -> None:
    result = _run_checker(stdin)

    assert result.returncode == 1
    assert result.stdout.startswith("runtime secret payload: not ")
    _assert_no_values(result.stdout + result.stderr)


# --- preflight script against a fake gcloud --------------------------------------

FAKE_GCLOUD = r"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$FAKE_GCLOUD_LOG"
case "$*" in
  "auth application-default print-access-token")
    echo fake-token ;;
  "compute project-info describe "*)
    echo '{"quotas":[{"metric":"CPUS_ALL_REGIONS","limit":12.0,"usage":12.0}]}' ;;
  "container clusters describe "*)
    cat <<'JSON'
{"status":"RUNNING",
 "workloadIdentityConfig":{"workloadPool":"fake-project.svc.id.goog"},
 "nodePools":[{"name":"platform","config":{"labels":{"rudder.pool":"platform"},
   "taints":[{"key":"rudder.pool","value":"platform","effect":"NO_SCHEDULE"}]}}]}
JSON
    ;;
  "secrets versions access latest --secret rudder-control-plane-runtime --project fake-project")
    cat "$FAKE_SECRET_PAYLOAD" ;;
  *)
    echo "fake gcloud: unexpected call: $*" >&2
    exit 64 ;;
esac
"""

READ_ONLY_PREFIXES = (
    "auth application-default print-access-token",
    "compute project-info describe ",
    "container clusters describe ",
    "secrets versions access latest ",
)


def _run_preflight(tmp_path: Path, payload: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(FAKE_GCLOUD, encoding="utf-8")
    gcloud.chmod(gcloud.stat().st_mode | stat.S_IXUSR)
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(payload, encoding="utf-8")
    log = tmp_path / "gcloud.log"

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RUDDER_", "CLOUDSDK_", "GOOGLE_"))
    }
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        RUDDER_GCP_PROJECT="fake-project",
        RUDDER_GCP_REGION="asia-south1",
        RUDDER_GKE_CLUSTER="rudder-gke",
        RUDDER_KUBERNETES_WORKLOAD_POOL="platform",
        FAKE_GCLOUD_LOG=str(log),
        FAKE_SECRET_PAYLOAD=str(payload_file),
    )
    result = subprocess.run(
        ["bash", str(PREFLIGHT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    return result, log


needs_tools = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("uv") is None,
    reason="the preflight script needs jq and uv on PATH",
)


@needs_tools
@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, None),
        ({"RUDDER_JWT_SECRET": None}, "RUDDER_JWT_SECRET: MISSING"),
        ({"RUDDER_ADMIN_PASSWORD": "change-me"}, "RUDDER_ADMIN_PASSWORD: UNSAFE"),
        ({"RUDDER_AGENT_SHARED_SECRET": ""}, "RUDDER_AGENT_SHARED_SECRET: UNSAFE"),
    ],
    ids=["good", "missing-key", "change-me", "empty"],
)
def test_preflight_checks_runtime_secret_with_fake_gcloud(
    tmp_path: Path, changes: dict[str, object], expected: str | None
) -> None:
    result, log = _run_preflight(tmp_path, json.dumps(_payload(**changes)))
    output = result.stdout + result.stderr

    _assert_no_values(output)
    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls, output
    assert all(call.startswith(READ_ONLY_PREFIXES) for call in calls), calls
    assert "secrets versions access latest --secret rudder-control-plane-runtime" in "\n".join(
        calls
    )

    if expected is None:
        assert result.returncode == 0, output
        for name in CHECKED:
            assert f"{name}: OK" in result.stdout
        assert "GKE preflight passed" in result.stdout
    else:
        assert result.returncode == 1, output
        assert expected in result.stdout
        assert "is not ready for the control plane" in result.stderr
        assert "GKE preflight passed" not in result.stdout

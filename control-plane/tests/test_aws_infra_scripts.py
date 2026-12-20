"""Contracts for the EKS operator scripts in ``infra/aws/scripts``.

``preflight-eks.sh`` and ``verify-eks.sh`` must be read-only. The three
scripts that change a cloud or a cluster (``bootstrap-state.sh``,
``configure-kubectl.sh`` and ``bootstrap-platform.sh``) must say that only the
owner runs them. The preflight is also exercised against a fake ``aws`` on
``PATH``; nothing here talks to AWS.
"""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPOSITORY_ROOT / "infra/aws/scripts"
READ_ONLY = ("preflight-eks.sh", "verify-eks.sh")
OWNER_RUN = ("bootstrap-state.sh", "configure-kubectl.sh", "bootstrap-platform.sh")

# aws CLI operations whose verb changes something.
MUTATING_AWS_VERB = re.compile(
    r"\b(create|delete|update|put|tag|untag|modify|run|terminate|start|stop|reboot|"
    r"attach|detach|associate|disassociate|register|deregister|allocate|release|"
    r"authorize|revoke|restore|rotate|cancel|enable|disable|import|copy|upload|"
    r"set|replace|reset|accept|reject)-[a-z0-9-]+\b"
)
MUTATING_TOOL_COMMAND = re.compile(
    r"\b(helm\s+(install|upgrade|uninstall|rollback)\b|"
    r"terraform\s+(apply|destroy|import|state)\b|aws\s+s3\s+(cp|mv|rm|sync|mb|rb)\b)"
)
MUTATING_KUBECTL_VERB = re.compile(
    r"\s(apply|create|delete|patch|replace|scale|edit|label|annotate|drain|cordon|"
    r"uncordon|taint|set|expose|run)\s|\srollout\s+(restart|undo|pause|resume)\b"
)


def _mutating_kubectl_lines(code: str) -> list[str]:
    """kubectl lines with a mutating verb. `auth can-i delete ...` only asks."""

    return [
        line
        for line in code.splitlines()
        if "kubectl" in line
        and "auth can-i" not in line
        and MUTATING_KUBECTL_VERB.search(f" {line} ")
    ]


def _code(name: str) -> str:
    """The script without comment lines, so prose cannot hide or fake a verb."""

    lines = (SCRIPTS_DIR / name).read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def test_scripts_exist_and_are_strict_and_executable() -> None:
    for name in READ_ONLY + OWNER_RUN:
        path = SCRIPTS_DIR / name
        text = path.read_text(encoding="utf-8")
        assert text.startswith("#!/usr/bin/env bash\n"), name
        assert "set -euo pipefail" in text, name
        assert path.stat().st_mode & stat.S_IXUSR, name


@pytest.mark.parametrize("name", READ_ONLY)
def test_read_only_scripts_contain_no_mutating_verbs(name: str) -> None:
    code = _code(name)

    assert not MUTATING_AWS_VERB.search(code), MUTATING_AWS_VERB.search(code)
    assert not MUTATING_TOOL_COMMAND.search(code), MUTATING_TOOL_COMMAND.search(code)
    assert _mutating_kubectl_lines(code) == []
    assert "update-kubeconfig" not in code
    # It may tell the operator to run configure-kubectl.sh, but never runs it.
    assert '/configure-kubectl.sh"' not in code
    # aws CLI operations are hyphenated (describe-cluster); this skips prose
    # such as "for tool in aws kubectl python3".
    operations = re.findall(r"\baws\s+[a-z0-9-]+\s+([a-z0-9]+-[a-z0-9-]+)", code)
    assert operations
    for operation in operations:
        assert operation.split("-")[0] in {"get", "describe", "list"}, operation


@pytest.mark.parametrize("name", OWNER_RUN)
def test_mutating_scripts_have_an_owner_only_header(name: str) -> None:
    header = (SCRIPTS_DIR / name).read_text(encoding="utf-8").split("set -euo pipefail")[0]
    assert "OWNER-RUN ONLY" in header
    assert "Agents and CI never run it" in header


def test_preflight_requires_the_vcpu_target_and_reads_the_standard_quota() -> None:
    preflight = (SCRIPTS_DIR / "preflight-eks.sh").read_text(encoding="utf-8")

    assert ': "${RUDDER_REQUIRED_EKS_VCPUS:?' in preflight
    assert "aws sts get-caller-identity" in preflight
    assert "--quota-code L-1216C47A" in preflight
    assert "aws eks list-addons" in preflight
    assert "check_runtime_secret.py" in preflight


def test_bootstrap_sets_the_api_cidr_to_control_plane_subnets_not_a_host() -> None:
    bootstrap = (SCRIPTS_DIR / "bootstrap-platform.sh").read_text(encoding="utf-8")

    assert "control_plane_endpoint_cidr" in bootstrap
    assert "!= */32" in bootstrap
    # GKE derives a /32 from the private endpoint; EKS must not.
    assert '"${api_endpoint}/32"' not in bootstrap
    verify = (SCRIPTS_DIR / "verify-eks.sh").read_text(encoding="utf-8")
    assert "!= */32" in verify
    assert "kubectl get endpoints kubernetes" in verify


def test_bootstrap_validates_ecr_and_digest_inputs() -> None:
    bootstrap = (SCRIPTS_DIR / "bootstrap-platform.sh").read_text(encoding="utf-8")

    assert r"\.dkr\.ecr\.${RUDDER_AWS_REGION}\.amazonaws\.com/" in bootstrap
    assert '"$RUDDER_REGISTRY/"*"@sha256:"*' in bootstrap
    assert "aws-load-balancer-type=nlb" in bootstrap


def test_state_bootstrap_makes_a_private_versioned_encrypted_bucket() -> None:
    state = (SCRIPTS_DIR / "bootstrap-state.sh").read_text(encoding="utf-8")

    assert "put-bucket-versioning" in state and "Status=Enabled" in state
    assert "put-public-access-block" in state
    assert "put-bucket-encryption" in state
    assert "aws:SecureTransport" in state
    assert "head-bucket" in state  # idempotent: create only when missing
    assert "use_lockfile=true" in state


# --- preflight against a fake aws ------------------------------------------------

FAKE_AWS = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_AWS_DIR/calls.log"
key="$1.$2"
if [[ -f "$FAKE_AWS_DIR/$key.fail" ]]; then
  cat "$FAKE_AWS_DIR/$key.fail" >&2
  exit 254
fi
if [[ -f "$FAKE_AWS_DIR/$key.out" ]]; then
  cat "$FAKE_AWS_DIR/$key.out"
fi
"""


@pytest.fixture
def fake_aws(tmp_path: Path) -> Path:
    if shutil.which("jq") is None:
        pytest.skip("jq is required by preflight-eks.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text(FAKE_AWS, encoding="utf-8")
    aws.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    (state / "sts.get-caller-identity.out").write_text(
        "arn:aws:iam::111122223333:role/operator\n", encoding="utf-8"
    )
    (state / "service-quotas.get-service-quota.out").write_text("32.0\n", encoding="utf-8")
    (state / "ec2.describe-instances.out").write_text(
        '[{"type": "t3.large", "cores": 1, "threads": 2}]\n', encoding="utf-8"
    )
    (state / "eks.describe-cluster.fail").write_text(
        "An error occurred (ResourceNotFoundException) when calling the DescribeCluster "
        "operation: No cluster found for name: rudder-eks.\n",
        encoding="utf-8",
    )
    return tmp_path


def _run_preflight(root: Path, required: str) -> subprocess.CompletedProcess[str]:
    jq_dir = str(Path(shutil.which("jq") or "/usr/bin/jq").parent)
    env = {
        "PATH": f"{root / 'bin'}:{jq_dir}:/usr/bin:/bin",
        "HOME": str(root),
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        "FAKE_AWS_DIR": str(root / "state"),
        "RUDDER_AWS_REGION": "ap-south-1",
        "RUDDER_EKS_CLUSTER": "rudder-eks",
        "RUDDER_REQUIRED_EKS_VCPUS": required,
    }
    return subprocess.run(
        ["bash", str(SCRIPTS_DIR / "preflight-eks.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_preflight_passes_before_apply_when_quota_fits(fake_aws: Path) -> None:
    result = _run_preflight(fake_aws, "6")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "2 used / 32 limit (30 available)" in result.stdout
    assert "does not exist yet" in result.stdout
    calls = (fake_aws / "state/calls.log").read_text(encoding="utf-8").split()
    operations = [word for word in calls if re.fullmatch(r"(get|describe|list)-[a-z-]+", word)]
    assert operations
    assert not [word for word in calls if MUTATING_AWS_VERB.fullmatch(word)]


def test_preflight_fails_before_apply_when_quota_is_short(fake_aws: Path) -> None:
    result = _run_preflight(fake_aws, "31")

    assert result.returncode == 1
    assert "only 30 standard vCPUs are free" in result.stderr


def test_preflight_fails_without_credentials(fake_aws: Path) -> None:
    (fake_aws / "state/sts.get-caller-identity.out").unlink()
    (fake_aws / "state/sts.get-caller-identity.fail").write_text(
        "Unable to locate credentials.\n", encoding="utf-8"
    )
    result = _run_preflight(fake_aws, "6")

    assert result.returncode == 1
    assert "no usable AWS credentials" in result.stderr


def test_kubectl_guard_catches_verbs_after_flags() -> None:
    """Guard the guard: the read-only check must see `kubectl -n x delete`."""

    assert _mutating_kubectl_lines("kubectl -n rudder-system delete pod x")
    assert _mutating_kubectl_lines("kubectl -n rudder-build rollout restart deployment/buildkitd")
    assert not _mutating_kubectl_lines("kubectl auth can-i delete pvc --as=x")
    assert not _mutating_kubectl_lines("kubectl -n kube-system rollout status deployment/coredns")

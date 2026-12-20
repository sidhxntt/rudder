"""The read-only AWS leftovers check, ``scripts/aws-leftovers.sh``.

A static allow-list proves the script only names describe-, list- and get-
operations. The script is then run against a fake ``aws`` placed first on a
minimal ``PATH``, with ``AWS_CONFIG_FILE`` and ``AWS_SHARED_CREDENTIALS_FILE``
pointing at ``/dev/null``, so no real credential or account is ever reachable.
The fake returns canned text per ``<service> <operation>`` and logs every call.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPOSITORY_ROOT / "scripts/aws-leftovers.sh"
READ_ONLY_OPERATION = re.compile(r"^(describe|list|get)-[a-z0-9-]+$")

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


def _code() -> str:
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


# --- static ---------------------------------------------------------------------


def test_script_is_strict_executable_and_never_pages() -> None:
    text = SCRIPT.read_text(encoding="utf-8")

    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    assert 'export AWS_PAGER=""' in text
    assert "export AWS_CLI_AUTO_PROMPT=off" in text
    assert SCRIPT.stat().st_mode & 0o100


def test_every_named_operation_is_read_only() -> None:
    code = _code()
    via_wrapper = re.findall(
        r"(?:aws_query|rows_section '[^']*' \\\n)\s*([a-z0-9]+) ([a-z0-9-]+)", code
    )
    direct = re.findall(r"\baws ([a-z0-9]+) ([a-z0-9-]+)", code)
    assert ("sts", "get-caller-identity") in direct
    operations = via_wrapper + direct

    assert len(operations) >= 15
    for service, operation in operations:
        assert READ_ONLY_OPERATION.match(operation), f"{service} {operation}"
    # Every rows_section and aws_query call goes through the wrapper's
    # runtime allow-list too.
    assert "describe-* | list-* | get-*) ;;" in code


def test_every_planned_section_is_checked() -> None:
    code = _code()
    for service, operation in (
        ("eks", "list-clusters"),
        ("eks", "list-nodegroups"),
        ("ec2", "describe-instances"),
        ("ec2", "describe-nat-gateways"),
        ("ec2", "describe-addresses"),
        ("elbv2", "describe-load-balancers"),
        ("elb", "describe-load-balancers"),
        ("ec2", "describe-volumes"),
        ("ec2", "describe-snapshots"),
        ("ec2", "describe-vpc-endpoints"),
        ("ecr", "describe-repositories"),
        ("ecr", "describe-images"),
        ("s3api", "list-buckets"),
        ("route53", "list-hosted-zones"),
        ("secretsmanager", "list-secrets"),
        ("logs", "describe-log-groups"),
    ):
        assert re.search(rf"\b{service} {operation}\b", code), f"{service} {operation}"


# --- behaviour against a fake aws ---------------------------------------------------


@pytest.fixture
def fake(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text(FAKE_AWS, encoding="utf-8")
    aws.chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    _out(
        tmp_path,
        "sts",
        "get-caller-identity",
        "111122223333\tarn:aws:iam::111122223333:role/operator",
    )
    return tmp_path


def _out(root: Path, service: str, operation: str, text: str) -> None:
    (root / "state" / f"{service}.{operation}.out").write_text(text + "\n", encoding="utf-8")


def _fail(root: Path, service: str, operation: str, text: str) -> None:
    out = root / "state" / f"{service}.{operation}.out"
    if out.exists():
        out.unlink()
    (root / "state" / f"{service}.{operation}.fail").write_text(text + "\n", encoding="utf-8")


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": f"{root / 'bin'}:/usr/bin:/bin",
        "HOME": str(root),
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        "FAKE_AWS_DIR": str(root / "state"),
    }
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _calls(root: Path) -> list[list[str]]:
    log = root / "state/calls.log"
    if not log.exists():
        return []
    return [line.split() for line in log.read_text(encoding="utf-8").splitlines() if line]


def _assert_only_read_only_calls(root: Path) -> None:
    calls = _calls(root)
    assert calls
    for call in calls:
        assert READ_ONLY_OPERATION.match(call[1]), call


def test_clean_account_exits_zero(fake: Path) -> None:
    result = _run(fake, "ap-south-1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "CLEAN: no billable leftovers found in ap-south-1" in result.stdout
    assert "billable findings: 0" in result.stdout
    _assert_only_read_only_calls(fake)
    regional = [call for call in _calls(fake) if call[0] not in {"sts"}]
    assert all("--region" in call and "ap-south-1" in call for call in regional)


def test_one_nat_gateway_is_a_finding(fake: Path) -> None:
    _out(fake, "ec2", "describe-nat-gateways", "nat-0abc123\tvpc-0def456\tavailable")
    result = _run(fake, "ap-south-1")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "nat-0abc123" in result.stdout
    assert "NOT CLEAN: 1 resource(s)" in result.stdout
    _assert_only_read_only_calls(fake)


def test_an_unkept_bucket_is_a_finding(fake: Path) -> None:
    _out(fake, "s3api", "list-buckets", "rudder-backups-111122223333-ap-south-1")
    _out(fake, "s3api", "get-bucket-location", "ap-south-1")
    result = _run(fake, "ap-south-1", "--keep-bucket", "rudder-tf-state")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "s3://rudder-backups-111122223333-ap-south-1  ap-south-1" in result.stdout
    assert "kept buckets (listed, not counted): 0" in result.stdout


def test_only_the_kept_bucket_is_clean(fake: Path) -> None:
    _out(fake, "s3api", "list-buckets", "rudder-tf-state")
    _out(fake, "s3api", "get-bucket-location", "None")
    result = _run(fake, "ap-south-1", "--keep-bucket", "s3://rudder-tf-state/")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "s3://rudder-tf-state  us-east-1  (kept by --keep-bucket; not counted)" in result.stdout
    assert "kept buckets (listed, not counted): 1" in result.stdout


def test_failed_authentication_exits_two(fake: Path) -> None:
    _fail(fake, "sts", "get-caller-identity", "Unable to locate credentials.")
    result = _run(fake, "ap-south-1")

    assert result.returncode == 2
    assert "No usable AWS credentials" in result.stderr
    # Nothing else is queried without an identity.
    assert [call[:2] for call in _calls(fake)] == [["sts", "get-caller-identity"]]


def test_a_failed_check_makes_the_run_incomplete(fake: Path) -> None:
    _fail(fake, "ec2", "describe-volumes", "An error occurred (UnauthorizedOperation)")
    result = _run(fake, "ap-south-1")

    assert result.returncode == 2
    assert "checks that could not run: 1" in result.stdout
    assert "UnauthorizedOperation" in result.stderr
    assert "INCOMPLETE" in result.stderr


def test_clusters_and_node_groups_are_counted(fake: Path) -> None:
    _out(fake, "eks", "list-clusters", "rudder-eks")
    _out(fake, "eks", "list-nodegroups", "system\tplatform\tworkloads")
    result = _run(fake, "ap-south-1")

    assert result.returncode == 1
    assert "cluster rudder-eks" in result.stdout
    assert "node group workloads" in result.stdout
    assert "billable findings: 4" in result.stdout


def test_ecr_repositories_are_listed_with_size(fake: Path) -> None:
    _out(fake, "ecr", "describe-repositories", "rudder/control-plane\trudder/svc-1")
    _out(fake, "ecr", "describe-images", str(3 * 1048576))
    result = _run(fake, "ap-south-1")

    assert result.returncode == 1
    assert "rudder/control-plane  3 MiB" in result.stdout
    assert "billable findings: 2" in result.stdout


def test_none_placeholders_are_not_findings(fake: Path) -> None:
    _out(fake, "elb", "describe-load-balancers", "None")
    result = _run(fake, "ap-south-1")

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("ap-south-1", "eu-west-1"),
        ("ap-south-1", "--keep-bucket"),
        ("--bogus",),
        ("not a region",),
    ],
)
def test_usage_errors_exit_two(fake: Path, args: tuple[str, ...]) -> None:
    result = _run(fake, *args)

    assert result.returncode == 2
    assert "Usage: scripts/aws-leftovers.sh REGION" in result.stderr
    assert _calls(fake) == []


def test_profile_option_selects_the_aws_profile(fake: Path) -> None:
    (fake / "bin/aws").write_text(
        FAKE_AWS.replace(
            'key="$1.$2"', 'printf \'%s\\n\' "$AWS_PROFILE" > "$FAKE_AWS_DIR/profile"\nkey="$1.$2"'
        ),
        encoding="utf-8",
    )
    result = _run(fake, "ap-south-1", "--profile", "rudder-owner")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (fake / "state/profile").read_text(encoding="utf-8").strip() == "rudder-owner"


def test_help_exits_zero_without_calling_aws(fake: Path) -> None:
    result = _run(fake, "--help")

    assert result.returncode == 0
    assert "--keep-bucket NAME" in result.stdout
    assert _calls(fake) == []

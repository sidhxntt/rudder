"""GKE image architecture guard: amd64 nodes must never receive an arm64 image.

``infra/gcp/scripts/check-image-arch.sh`` runs against fake ``gcloud`` and
``curl`` executables on ``PATH``. No test talks to Google Cloud or a registry.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECK = REPOSITORY_ROOT / "infra/gcp/scripts/check-image-arch.sh"
BOOTSTRAP = REPOSITORY_ROOT / "infra/gcp/scripts/bootstrap-platform.sh"
VARIABLES = REPOSITORY_ROOT / "infra/gcp/terraform/variables.tf"
CLUSTER = REPOSITORY_ROOT / "infra/gcp/terraform/cluster.tf"

FAKE_TOKEN = "fake-access-token-7d2c9b"  # gitleaks:allow
IMAGE_DIGEST = "sha256:" + "a" * 64
CONFIG_DIGEST = "sha256:" + "c" * 64
IMAGE = f"asia-south1-docker.pkg.dev/fake-project/rudder/rudder-control-plane@{IMAGE_DIGEST}"

FAKE_GCLOUD = f"""#!/usr/bin/env bash
printf 'gcloud %s\\n' "$*" >> "$FAKE_LOG"
[[ "$*" == "auth print-access-token" ]] || {{ echo "unexpected gcloud $*" >&2; exit 64; }}
echo {FAKE_TOKEN}
"""

# Serves manifests/<digest> and blobs/<digest> from $FAKE_REGISTRY. It also
# records argv (which must never contain the token) and checks that the token
# arrived as a header on stdin.
FAKE_CURL = r"""#!/usr/bin/env bash
printf 'curl %s\n' "$*" >> "$FAKE_LOG"
headers="$(cat)"
grep -q "^Authorization: Bearer FAKE_TOKEN$" <<<"$headers" || {
  echo "fake curl: missing bearer header on stdin" >&2; exit 65; }
url="${@: -1}"
case "$url" in
  https://asia-south1-docker.pkg.dev/v2/fake-project/rudder/rudder-control-plane/*) ;;
  *) echo "fake curl: unexpected URL $url" >&2; exit 66 ;;
esac
file="$FAKE_REGISTRY/$(basename "$(dirname "$url")")/$(basename "$url")"
[[ -f "$file" ]] || { echo "fake curl: 404 $url" >&2; exit 22; }
cat "$file"
""".replace("FAKE_TOKEN", FAKE_TOKEN)


def _single(arch: str) -> dict[str, object]:
    return {
        "manifests/" + IMAGE_DIGEST: {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"digest": CONFIG_DIGEST},
        },
        "blobs/" + CONFIG_DIGEST: {"os": "linux", "architecture": arch},
    }


def _index(*platforms: tuple[str, str]) -> dict[str, object]:
    return {
        "manifests/" + IMAGE_DIGEST: {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {"digest": "sha256:" + str(i) * 64, "platform": {"os": os_, "architecture": arch}}
                for i, (os_, arch) in enumerate(platforms, start=1)
            ],
        }
    }


def _run(
    tmp_path: Path, registry: dict[str, object], *, image: str = IMAGE
) -> tuple[subprocess.CompletedProcess[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("gcloud", FAKE_GCLOUD), ("curl", FAKE_CURL)):
        tool = bin_dir / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    store = tmp_path / "registry"
    for key, document in registry.items():
        path = store / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")
    log = tmp_path / "calls.log"
    log.touch()

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RUDDER_", "CLOUDSDK_", "GOOGLE_"))
    }
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        FAKE_LOG=str(log),
        FAKE_REGISTRY=str(store),
    )
    result = subprocess.run(
        ["bash", str(CHECK), image],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result, log.read_text(encoding="utf-8")


needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq on PATH")


@needs_jq
@pytest.mark.parametrize(
    "registry",
    [
        _single("amd64"),
        _index(("linux", "amd64"), ("linux", "arm64"), ("unknown", "unknown")),
        _index(("linux", "amd64")),
    ],
    ids=["single-amd64", "multi-arch-index", "index-amd64-only"],
)
def test_amd64_image_passes(tmp_path: Path, registry: dict[str, object]) -> None:
    result, calls = _run(tmp_path, registry)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "provides linux/amd64" in result.stdout
    assert FAKE_TOKEN not in result.stdout + result.stderr + calls
    assert all(line.split()[0] in {"gcloud", "curl"} for line in calls.splitlines())


@needs_jq
@pytest.mark.parametrize(
    ("registry", "reported"),
    [
        (_single("arm64"), "is linux/arm64"),
        (_index(("linux", "arm64"), ("unknown", "unknown")), "provides [linux/arm64]"),
    ],
    ids=["single-arm64-from-a-mac", "index-arm64-only"],
)
def test_arm64_image_is_refused(
    tmp_path: Path, registry: dict[str, object], reported: str
) -> None:
    result, calls = _run(tmp_path, registry)

    assert result.returncode == 1
    assert reported in result.stderr
    assert "GKE nodes need linux/amd64" in result.stderr
    assert FAKE_TOKEN not in result.stdout + result.stderr + calls


@needs_jq
@pytest.mark.parametrize(
    "image",
    [
        "asia-south1-docker.pkg.dev/fake-project/rudder/rudder-control-plane:latest",
        "docker.io/library/python@" + IMAGE_DIGEST,
    ],
    ids=["mutable-tag", "not-artifact-registry"],
)
def test_non_digest_or_foreign_image_is_refused(tmp_path: Path, image: str) -> None:
    result, calls = _run(tmp_path, _single("amd64"), image=image)

    assert result.returncode == 1
    assert "Image architecture check failed" in result.stderr
    assert calls == ""


@needs_jq
def test_unreadable_manifest_fails_closed(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, {})

    assert result.returncode == 1
    assert "could not read the manifest" in result.stderr


# --- contract ------------------------------------------------------------------


def test_bootstrap_refuses_a_control_plane_image_for_the_wrong_architecture() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")

    check_call = bootstrap.index('"$script_dir/check-image-arch.sh" "$RUDDER_CONTROL_PLANE_IMAGE"')
    # The guard must run before the first change to the cluster.
    assert check_call < bootstrap.index('"$script_dir/configure-kubectl.sh"')
    assert check_call < bootstrap.index("helm ")


def test_node_pools_stay_on_x86_machine_families() -> None:
    variables = VARIABLES.read_text(encoding="utf-8")
    cluster = CLUSTER.read_text(encoding="utf-8")

    default = re.search(
        r'variable "node_machine_type" \{.*?default\s*=\s*"([^"]+)"', variables, re.DOTALL
    )
    assert default is not None
    assert not re.match(r"^(t2a|c4a|n4a|a4x)-", default.group(1))
    assert 'regex("^(t2a|c4a|n4a|a4x)-", var.node_machine_type)' in variables
    machine_types = re.findall(r"machine_type\s*=\s*(\S+)", cluster)
    assert machine_types
    assert set(machine_types) == {"var.node_machine_type"}

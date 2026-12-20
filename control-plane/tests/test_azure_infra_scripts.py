"""Contracts for the AKS operator scripts in ``infra/azure/scripts``.

``preflight-aks.sh`` and ``verify-aks.sh`` must stay read-only. The scripts
that change Azure or the cluster carry an owner-only header. The preflight is
also run against a fake ``az`` on PATH; nothing here talks to Azure.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPOSITORY_ROOT / "infra/azure/scripts"
SUBSCRIPTION = "11111111-2222-3333-4444-555555555555"

READ_ONLY_AZ_VERBS = {"show", "list", "list-usage"}
MUTATING_KUBECTL = re.compile(
    r"\bkubectl\b.*\b(apply|create|delete|patch|edit|replace|scale|label|annotate|drain|cordon)\b"
)


def _script(name: str) -> str:
    return (SCRIPTS / name).read_text(encoding="utf-8")


def _code_lines(text: str) -> list[str]:
    text = re.sub(r"<<'?EOF'?.*?\nEOF\n", "", text, flags=re.S)
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def _az_commands(text: str) -> list[str]:
    # Join continuation lines so "az aks show \\\n --name" reads as one call.
    joined = "\n".join(_code_lines(text)).replace("\\\n", " ")
    return [
        match.group(1).strip()
        for match in re.finditer(
            r"\baz\s+((?:[a-z][a-z-]*\s+){1,4})(?:--|\"|$)", joined, flags=re.M
        )
    ]


@pytest.mark.parametrize("name", ["preflight-aks.sh", "verify-aks.sh"])
def test_read_only_scripts_never_mutate(name: str) -> None:
    text = _script(name)
    commands = _az_commands(text)
    for command in commands:
        assert command.split()[-1] in READ_ONLY_AZ_VERBS, command
    for line in _code_lines(text):
        # `kubectl auth can-i delete ...` only asks the API server a question.
        if "kubectl auth can-i" not in line:
            assert not MUTATING_KUBECTL.search(line), line
        assert not re.match(r"\s*(terraform|helm|kubelogin)\b", line), line


def test_preflight_reads_account_quota_cluster_and_secret() -> None:
    text = _script("preflight-aks.sh")
    assert '"${RUDDER_REQUIRED_AKS_VCPUS:?' in text
    assert "az account show" in text
    assert 'az vm list-usage --location "$RUDDER_AZURE_LOCATION"' in text
    assert "az aks show" in text
    assert ".securityProfile.workloadIdentity.enabled" in text
    assert ".disableLocalAccounts" in text
    assert "rudder.pool=platform:NoSchedule" in text
    # The runtime secret only travels through a pipe into the shared checker.
    assert "--query value -o tsv |" in text
    assert "control-plane/scripts/check_runtime_secret.py" in text.replace(
        "${control_plane_dir}", "control-plane"
    )


@pytest.mark.parametrize(
    "name", ["bootstrap-state.sh", "configure-kubectl.sh", "bootstrap-platform.sh"]
)
def test_owner_run_scripts_say_so_in_their_header(name: str) -> None:
    header = "\n".join(_script(name).splitlines()[:4])
    assert "OWNER-RUN ONLY" in header


def test_configure_kubectl_uses_entra_login_not_an_admin_kubeconfig() -> None:
    text = _script("configure-kubectl.sh")
    assert "az aks get-credentials" in text
    assert "kubelogin convert-kubeconfig -l azurecli" in text
    assert "--admin" not in text


def test_bootstrap_state_creates_a_keyless_versioned_backend() -> None:
    text = _script("bootstrap-state.sh")
    assert "--allow-shared-key-access false" in text
    assert "--enable-versioning true" in text
    assert "--allow-blob-public-access false" in text
    assert "use_azuread_auth=true" in text
    # Idempotent: each create is behind an existence check.
    assert text.count("az storage account create") == 1
    assert "az storage account show" in text


def test_bootstrap_refuses_mutable_images_and_non_acr_registries() -> None:
    text = _script("bootstrap-platform.sh")
    assert r"\.azurecr\.io/" in text
    assert "@sha256:[0-9a-f]{64}$" in text
    assert 'RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="${api_endpoint}/32"' in text
    assert "azure-load-balancer-health-probe-request-path" in text


def test_scripts_are_executable_and_parse() -> None:
    for path in sorted(SCRIPTS.glob("*.sh")):
        assert os.access(path, os.X_OK), path.name
        subprocess.run(["bash", "-n", str(path)], check=True)


# ---- preflight against a fake az ----------------------------------------------------

FAKE_AZ = r"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$FAKE_AZ_LOG"
words=()
for arg in "$@"; do
  case "$arg" in
    --*) break ;;
  esac
  words+=("$arg")
done
key="$(IFS=_; printf '%s' "${words[*]}")"
key="${key//-/_}"
if [[ -f "$FAKE_AZ_FIXTURES/$key.err" ]]; then
  cat "$FAKE_AZ_FIXTURES/$key.err" >&2
  exit 1
fi
if [[ -f "$FAKE_AZ_FIXTURES/$key.out" ]]; then
  cat "$FAKE_AZ_FIXTURES/$key.out"
fi
exit 0
"""

ACCOUNT = {"id": SUBSCRIPTION, "name": "Fake subscription", "tenantId": "tenant-0000"}


def _usage(regional_used: int, family_used: int, limit: int = 20) -> list[dict[str, Any]]:
    return [
        {"currentValue": str(regional_used), "limit": str(limit), "name": {"value": "cores"}},
        {"currentValue": family_used, "limit": limit, "name": {"value": "standardDSv5Family"}},
    ]


def _cluster(**changes: Any) -> dict[str, Any]:
    cluster: dict[str, Any] = {
        "provisioningState": "Succeeded",
        "powerState": {"code": "Running"},
        "oidcIssuerProfile": {"enabled": True},
        "securityProfile": {"workloadIdentity": {"enabled": True}},
        "disableLocalAccounts": True,
        "networkProfile": {"networkPolicy": "cilium", "networkDataplane": "cilium"},
        "agentPoolProfiles": [
            {"name": "system", "nodeLabels": {"rudder.pool": "system"}, "nodeTaints": None},
            {
                "name": "platform",
                "nodeLabels": {"rudder.pool": "platform"},
                "nodeTaints": ["rudder.pool=platform:NoSchedule"],
            },
            {"name": "workloads", "nodeLabels": {"rudder.pool": "workloads"}, "nodeTaints": None},
        ],
    }
    cluster.update(changes)
    return cluster


def _run_preflight(
    tmp_path: Path, fixtures: dict[str, str], **env_extra: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("jq is not installed")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    az = bin_dir / "az"
    az.write_text(FAKE_AZ, encoding="utf-8")
    az.chmod(az.stat().st_mode | stat.S_IXUSR)
    fixture_dir = tmp_path / "fixtures"
    fixture_dir.mkdir()
    for name, content in fixtures.items():
        (fixture_dir / name).write_text(content, encoding="utf-8")
    log = tmp_path / "az.log"
    log.touch()

    env = {
        "PATH": os.pathsep.join([str(bin_dir), str(Path(jq).parent), "/usr/bin", "/bin"]),
        "HOME": str(tmp_path),
        "AZURE_CONFIG_DIR": str(tmp_path / "azure-config"),
        "FAKE_AZ_LOG": str(log),
        "FAKE_AZ_FIXTURES": str(fixture_dir),
        "RUDDER_AZURE_SUBSCRIPTION_ID": SUBSCRIPTION,
        "RUDDER_AZURE_LOCATION": "centralindia",
        "RUDDER_REQUIRED_AKS_VCPUS": "8",
        "LC_ALL": "C",
        **env_extra,
    }
    result = subprocess.run(
        [str(SCRIPTS / "preflight-aks.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    calls = log.read_text(encoding="utf-8").splitlines()
    for call in calls:
        verb = [word for word in call.split() if not word.startswith("-")]
        assert call.split()[0] in {"account", "vm", "aks", "keyvault"}, call
        assert any(word in READ_ONLY_AZ_VERBS for word in verb[:3]), call
    return result, calls


def _base_fixtures(regional_used: int = 4, family_used: int = 4) -> dict[str, str]:
    return {
        "account_show.out": json.dumps(ACCOUNT),
        "vm_list_usage.out": json.dumps(_usage(regional_used, family_used)),
    }


def test_preflight_passes_before_apply_with_enough_quota(tmp_path: Path) -> None:
    result, calls = _run_preflight(tmp_path, _base_fixtures())

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Total Regional vCPUs in centralindia: 4 used / 20 limit (16 available)" in result.stdout
    assert "runtime-secret check skipped" in result.stdout
    assert "AKS preflight passed." in result.stdout
    assert not any(call.startswith("aks ") for call in calls)


@pytest.mark.parametrize(("regional", "family"), [(14, 4), (4, 14)])
def test_preflight_fails_when_either_quota_is_short(
    tmp_path: Path, regional: int, family: int
) -> None:
    result, _ = _run_preflight(tmp_path, _base_fixtures(regional, family))

    assert result.returncode == 1
    assert "Request a quota increase" in result.stderr


def test_preflight_fails_when_not_logged_in(tmp_path: Path) -> None:
    result, calls = _run_preflight(tmp_path, {"account_show.err": "Please run 'az login'.\n"})

    assert result.returncode == 1
    assert "Run `az login`" in result.stderr
    assert len(calls) == 1


def test_preflight_accepts_the_expected_cluster_shape(tmp_path: Path) -> None:
    fixtures = _base_fixtures() | {"aks_show.out": json.dumps(_cluster())}
    result, _ = _run_preflight(
        tmp_path,
        fixtures,
        RUDDER_AZURE_RESOURCE_GROUP="rudder-aks-rg",
        RUDDER_AKS_CLUSTER="rudder-aks",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Running with OIDC, Workload ID and Cilium policy" in result.stdout


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"securityProfile": {"workloadIdentity": {"enabled": False}}},
            "workload identity enabled",
        ),
        ({"disableLocalAccounts": False}, "local accounts disabled"),
        (
            {"networkProfile": {"networkPolicy": "azure", "networkDataplane": "azure"}},
            "NetworkPolicy engine",
        ),
        (
            {
                "agentPoolProfiles": [
                    {
                        "name": "system",
                        "nodeLabels": {"rudder.pool": "system"},
                        "nodeTaints": ["CriticalAddonsOnly=true:NoSchedule"],
                    },
                    {
                        "name": "platform",
                        "nodeLabels": {"rudder.pool": "platform"},
                        "nodeTaints": ["rudder.pool=platform:NoSchedule"],
                    },
                    {"name": "workloads", "nodeLabels": {"rudder.pool": "workloads"}},
                ]
            },
            "system pool is untainted",
        ),
    ],
)
def test_preflight_rejects_a_wrong_cluster_shape(
    tmp_path: Path, changes: dict[str, Any], message: str
) -> None:
    fixtures = _base_fixtures() | {"aks_show.out": json.dumps(_cluster(**changes))}
    result, _ = _run_preflight(
        tmp_path,
        fixtures,
        RUDDER_AZURE_RESOURCE_GROUP="rudder-aks-rg",
        RUDDER_AKS_CLUSTER="rudder-aks",
    )

    assert result.returncode == 1
    assert message in result.stderr


def test_preflight_skips_cluster_checks_before_the_cluster_exists(tmp_path: Path) -> None:
    fixtures = _base_fixtures() | {"aks_show.err": "(ResourceNotFound) not found\n"}
    result, _ = _run_preflight(
        tmp_path,
        fixtures,
        RUDDER_AZURE_RESOURCE_GROUP="rudder-aks-rg",
        RUDDER_AKS_CLUSTER="rudder-aks",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "cluster checks skipped" in result.stdout

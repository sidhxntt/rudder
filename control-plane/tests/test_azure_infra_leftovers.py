"""The read-only Azure leftovers check, run against a fake ``az`` on PATH.

No test talks to Azure. The fake ``az`` logs every call and answers from
fixture files, so the exit-code contract (0 clean, 1 billable, 2 incomplete)
and the read-only verb list are checked without an account.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPOSITORY_ROOT / "scripts/azure-leftovers.sh"
SUBSCRIPTION = "11111111-2222-3333-4444-555555555555"
BACKUP_ACCOUNT_ROW = "rudderbkabc12345\trudder-aks-rg\tcentralindia\tStandard_LRS\n"
STATE_ACCOUNT_ROW = "ruddertfstate\trudder-tfstate-rg\tcentralindia\tStandard_LRS\n"

# The fake turns the sub-command words before the first --option into a
# fixture key: "network nat gateway list" -> network_nat_gateway_list.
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

READ_ONLY_VERBS = {"list", "show", "list-deleted", "show-usage"}
MUTATING_WORDS = re.compile(
    r"\b(create|delete|update|purge|recover|deallocate|start|stop|restart|import|login|logout|"
    r"assign|remove|add|set|scale|upgrade|register|unregister)\b"
)


def _run(
    tmp_path: Path, fixtures: dict[str, str], *args: str, logged_in: bool = True
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    az = bin_dir / "az"
    az.write_text(FAKE_AZ, encoding="utf-8")
    az.chmod(az.stat().st_mode | stat.S_IXUSR)

    fixture_dir = tmp_path / "fixtures"
    fixture_dir.mkdir()
    if logged_in:
        (fixture_dir / "account_show.out").write_text("Fake subscription\n", encoding="utf-8")
    for name, content in fixtures.items():
        (fixture_dir / name).write_text(content, encoding="utf-8")
    log = tmp_path / "az.log"
    log.touch()

    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(tmp_path),
        "AZURE_CONFIG_DIR": str(tmp_path / "azure-config"),
        "FAKE_AZ_LOG": str(log),
        "FAKE_AZ_FIXTURES": str(fixture_dir),
        "LC_ALL": "C",
    }
    result = subprocess.run(
        [str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result, log.read_text(encoding="utf-8").splitlines()


def _verb(call: str) -> str:
    words = []
    for word in call.split():
        if word.startswith("--"):
            break
        words.append(word)
    return words[-1]


# ---- static contract -------------------------------------------------------------


def _code_lines() -> list[str]:
    text = SCRIPT.read_text(encoding="utf-8")
    # Drop the usage heredoc and comments: only executable lines matter.
    text = re.sub(r"cat <<'EOF'.*?\nEOF\n", "", text, flags=re.S)
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


AZ_COMMAND = re.compile(r"(?:\baz|\bquery|^)\s+((?:[a-z][a-z-]*\s+){1,4})--[a-z]")


def _az_commands() -> list[str]:
    return [match.group(1).strip() for line in _code_lines() for match in AZ_COMMAND.finditer(line)]


def test_script_only_uses_read_only_az_verbs() -> None:
    commands = _az_commands()
    assert len(commands) >= 17, commands
    for command in commands:
        assert command.split()[-1] in READ_ONLY_VERBS, command
        assert not MUTATING_WORDS.search(command), command


def test_script_passes_bash_syntax_check_and_never_prompts() -> None:
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    text = SCRIPT.read_text(encoding="utf-8")
    assert "export AZURE_CORE_ONLY_SHOW_ERRORS=true" in text
    assert "export AZURE_EXTENSION_USE_DYNAMIC_INSTALL=no" in text
    assert "</dev/null" in text
    assert os.access(SCRIPT, os.X_OK)


def test_script_covers_every_billable_resource_type() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    for command in (
        "aks list",
        "vm list",
        "vmss list",
        "disk list",
        "snapshot list",
        "network public-ip list",
        "network lb list",
        "network nat gateway list",
        "network application-gateway list",
        "acr list",
        "acr show-usage",
        "storage account list",
        "network dns zone list",
        "keyvault list",
        "keyvault list-deleted",
        "monitor log-analytics workspace list",
        "group list",
    ):
        assert command in text, command


# ---- behaviour against a fake az ------------------------------------------------------


def test_clean_subscription_exits_zero_and_only_reads(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, {}, SUBSCRIPTION)

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"CLEAN: no billable leftovers found in subscription {SUBSCRIPTION}." in result.stdout
    assert calls, "the fake az was never called"
    for call in calls:
        assert _verb(call) in READ_ONLY_VERBS, call
        assert f"--subscription {SUBSCRIPTION}" in call, call


def test_nat_gateway_is_a_finding(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {"network_nat_gateway_list.out": "rudder-aks-nat\trudder-aks-rg\tcentralindia\n"},
        SUBSCRIPTION,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "rudder-aks-nat" in result.stdout
    assert "billable findings: 1" in result.stdout
    assert "NOT CLEAN" in result.stdout


def test_unkept_storage_account_is_a_finding(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {"storage_account_list.out": BACKUP_ACCOUNT_ROW},
        SUBSCRIPTION,
    )

    assert result.returncode == 1
    assert "rudderbkabc12345" in result.stdout
    assert "billable findings: 1" in result.stdout


def test_only_the_kept_storage_account_is_clean(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {"storage_account_list.out": STATE_ACCOUNT_ROW},
        SUBSCRIPTION,
        "--keep-storage-account",
        "ruddertfstate",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "(kept by --keep-storage-account; not counted)" in result.stdout
    assert "kept storage accounts (listed, not counted): 1" in result.stdout


def test_registry_is_counted_and_shows_its_size(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        {
            "acr_list.out": "rudderabc12345\trudder-aks-rg\tcentralindia\tBasic\n",
            "acr_show_usage.out": "52428800\n",
        },
        SUBSCRIPTION,
    )

    assert result.returncode == 1
    assert "rudderabc12345  rudder-aks-rg  centralindia  Basic  50 MiB" in result.stdout
    assert any(call.startswith("acr show-usage --name rudderabc12345") for call in calls)


def test_rudder_and_node_resource_groups_are_findings(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {
            "group_list.out": (
                "rudder-aks-rg\tcentralindia\trudder\n"
                "MC_rudder-aks-rg_rudder-aks_centralindia\tcentralindia\t\n"
                "rudder-tfstate-rg\tcentralindia\t\n"
                "unrelated\twesteurope\t\n"
            )
        },
        SUBSCRIPTION,
    )

    assert result.returncode == 1
    assert "billable findings: 2" in result.stdout
    assert "rudder-tfstate-rg" not in result.stdout
    assert "unrelated" not in result.stdout


def test_named_resource_group_is_counted_without_a_tag(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {"group_list.out": "rudder-aks-rg\tcentralindia\t\n"},
        SUBSCRIPTION,
        "--resource-group=rudder-aks-rg",
    )

    assert result.returncode == 1
    assert "billable findings: 1" in result.stdout


def test_soft_deleted_vault_is_only_a_note(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {"keyvault_list_deleted.out": "rudder-kv-abc12345\tcentralindia\t2027-01-01T00:00:00Z\n"},
        SUBSCRIPTION,
    )

    assert result.returncode == 0
    assert "rudder-kv-abc12345" in result.stdout


def test_unregistered_provider_is_a_note_not_an_error(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {
            "monitor_log_analytics_workspace_list.err": (
                "(MissingSubscriptionRegistration) The subscription is not registered to use "
                "namespace 'Microsoft.OperationalInsights'.\n"
            )
        },
        SUBSCRIPTION,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "is not registered; nothing of this type can exist" in result.stdout


def test_failed_check_makes_the_run_incomplete(tmp_path: Path) -> None:
    result, _ = _run(
        tmp_path,
        {
            "network_nat_gateway_list.out": "rudder-aks-nat\trudder-aks-rg\tcentralindia\n",
            "disk_list.err": "(AuthorizationFailed) The client does not have authorization.\n",
        },
        SUBSCRIPTION,
    )

    assert result.returncode == 2
    assert "INCOMPLETE" in result.stderr
    assert "AuthorizationFailed" in result.stderr


def test_unauthenticated_az_exits_two(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path,
        {"account_show.err": "Please run 'az login' to setup account.\n"},
        SUBSCRIPTION,
        logged_in=False,
    )

    assert result.returncode == 2
    assert 'Run "az login"' in result.stderr
    assert len(calls) == 1


@pytest.mark.parametrize(
    "args",
    [
        (),
        (SUBSCRIPTION, "extra"),
        (SUBSCRIPTION, "--keep-storage-account"),
        (SUBSCRIPTION, "--bogus"),
    ],
)
def test_usage_errors_exit_two_without_calling_az(tmp_path: Path, args: tuple[str, ...]) -> None:
    result, calls = _run(tmp_path, {}, *args)

    assert result.returncode == 2
    assert "Usage: scripts/azure-leftovers.sh" in result.stderr
    assert calls == []

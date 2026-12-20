"""Unit coverage for the local-only GCS-emulator Kind drill."""

import importlib.util
import sys
from pathlib import Path

from rudder_cp.config import Settings

SCRIPTS = Path(__file__).parents[1] / "scripts"


def _drill_module():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("verify_kind_gcs", SCRIPTS / "verify_kind_gcs.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_emulator_drill_renders_only_the_gcs_branch() -> None:
    drill = _drill_module()
    settings = Settings(
        runtime="kubernetes",
        secret_keys="",
        kubernetes_backup_s3_endpoint="http://minio:9000",
        kubernetes_backup_s3_bucket="rudder-backups",
        kubernetes_backup_s3_access_key="rudder-local",
        kubernetes_backup_s3_secret_key="not-in-logs",
        kubernetes_api_server_endpoint_cidr="172.20.0.6/32",
    )

    runtime = drill.emulator_runtime_settings(settings)

    # S3 would win over GCS in the runtime; the drill must clear it.
    assert not runtime.s3_backup_configured
    assert runtime.gcs_backup_configured
    assert runtime.backup_gcs_bucket == drill.GCS_BUCKET
    assert runtime.backup_gcp_project_id == drill.GCP_PROJECT
    # Everything else is the control plane's own Kind translation.
    assert runtime.kubernetes_api_server_endpoint_cidr == "172.20.0.6/32"
    assert runtime.workload_node_selector == {}


def test_emulator_env_is_appended_only_to_cnpg_clusters() -> None:
    drill = _drill_module()
    emulator = {"name": "STORAGE_EMULATOR_HOST", "value": "http://fake-gcs:443"}
    cluster = {
        "kind": "Cluster",
        "spec": {"env": [{"name": "GOOGLE_CLOUD_PROJECT", "value": "rudder-local"}]},
    }

    rendered = drill.with_cluster_env(cluster, emulator)

    assert rendered["spec"]["env"] == [
        {"name": "GOOGLE_CLOUD_PROJECT", "value": "rudder-local"},
        emulator,
    ]
    # Idempotent: re-applying does not duplicate the variable.
    assert drill.with_cluster_env(rendered, emulator)["spec"]["env"].count(emulator) == 1
    backup = {"kind": "Backup", "spec": {"cluster": {"name": "postgres"}}}
    assert drill.with_cluster_env(backup, emulator) == {
        "kind": "Backup",
        "spec": {"cluster": {"name": "postgres"}},
    }

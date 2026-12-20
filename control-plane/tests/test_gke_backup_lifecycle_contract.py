"""The GCS backup lifecycle rule must cover the prefix CloudNativePG writes to.

The GCS destination root comes from the GKE provider
(``rudder_cp/runtime/providers/gke.py``) and the shared renderer appends the
per-cluster path, so the prefix is taken from the rendered ``destinationPath``
rather than from source text.
"""

from __future__ import annotations

from pathlib import Path

from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, RuntimeSettings
from rudder_cp.runtime.providers.gke import gcs_backup_store

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BUCKET = "rudder-backups"


def test_backup_lifecycle_prefix_matches_the_cnpg_destination_path() -> None:
    store = gcs_backup_store(
        bucket=BUCKET,
        service_account="rudder-backups@project.iam.gserviceaccount.com",
        project_id="project",
    )
    api = object.__new__(AsyncKubernetesApi)
    api.settings = RuntimeSettings(backup_store=store)

    rendered = api.cloudnative_postgres_object_store("rudder-env", "postgres")
    assert rendered is not None
    destination = rendered["destinationPath"]
    bucket_root = f"gs://{BUCKET}/"
    assert isinstance(destination, str) and destination.startswith(bucket_root)
    written_prefix = destination.removeprefix(bucket_root).split("/", 1)[0] + "/"

    storage = (REPOSITORY_ROOT / "infra/gcp/terraform/storage.tf").read_text(encoding="utf-8")
    start = storage.index('resource "google_storage_bucket" "backups"')
    backups = storage[start : storage.index("\nresource ", start + 1)]

    assert f'matches_prefix = ["{written_prefix}"]' in backups

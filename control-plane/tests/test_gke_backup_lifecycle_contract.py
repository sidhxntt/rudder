"""The GCS backup lifecycle rule must cover the prefix CloudNativePG writes to."""

from __future__ import annotations

import re
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def test_backup_lifecycle_prefix_matches_the_cnpg_destination_path() -> None:
    runtime = (REPOSITORY_ROOT / "control-plane/rudder_cp/runtime/kubernetes.py").read_text(
        encoding="utf-8"
    )
    destination = re.search(r'f"gs://\{[^}]+\}/([a-z0-9-]+/)', runtime)
    assert destination is not None
    written_prefix = destination.group(1)

    storage = (REPOSITORY_ROOT / "infra/gcp/terraform/storage.tf").read_text(encoding="utf-8")
    start = storage.index('resource "google_storage_bucket" "backups"')
    backups = storage[start : storage.index("\nresource ", start + 1)]

    assert f'matches_prefix = ["{written_prefix}"]' in backups

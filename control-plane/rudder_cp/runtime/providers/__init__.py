"""Cloud providers: one plain module per Kubernetes target.

There is no dynamic loading. ``rudder_cp.runtime.targets.cloud_provider`` is
the only place a target name becomes a provider; this package also owns the
broker-side dispatch for the private backup identity broker app.

Imports stay inside functions so that importing this package never pulls in
``rudder_cp.config`` or the Kubernetes runtime as a side effect.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rudder_cp.runtime.backup_identity import GoogleIamPolicyApi
    from rudder_cp.runtime.providers.base import BackupIdentityBinder


def broker_for_target(
    target: str,
    *,
    project_id: str,
    backup_service_account: str,
    iam_factory: Callable[[], GoogleIamPolicyApi],
) -> BackupIdentityBinder | None:
    """The broker-side binder for one target, or None when unconfigured.

    The backup identity broker runs as its own Pod with its own cloud
    permission. ``None`` makes the broker app answer 503.

    The broker is deployed only on a managed cluster. Every target without a
    broker of its own keeps the historical GKE broker, so an unset or
    unexpected ``RUDDER_KUBERNETES_TARGET`` behaves exactly as before.
    """

    if not project_id or not backup_service_account:
        return None
    from rudder_cp.runtime.backup_identity import GkeBackupIdentityBroker

    return GkeBackupIdentityBroker(
        project_id=project_id,
        backup_service_account=backup_service_account,
        iam=iam_factory(),
    )

"""Cloud providers: one plain module per Kubernetes target.

There is no dynamic loading. ``rudder_cp.runtime.targets.cloud_provider`` is
the only place a target name becomes a provider. This package also owns the
two other per-target dispatches, both static:

* ``validate_target_settings`` runs the selected module's
  ``validate_settings(settings)`` from ``Settings`` validation;
* ``broker_for_target`` builds the broker-side binder for the private backup
  identity broker app.

Each provider module exposes the same three names: its ``CloudProvider``
subclass, ``validate_settings(settings)`` and, for a managed cloud,
``broker_from_environment()``.

Imports stay inside functions so that importing this package never pulls in
``rudder_cp.config`` or the Kubernetes runtime as a side effect, and so that
``config.py`` can call in without an import cycle.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rudder_cp.config import Settings
    from rudder_cp.runtime.backup_identity import GoogleIamPolicyApi
    from rudder_cp.runtime.providers.base import BackupIdentityBinder


def validate_target_settings(settings: Settings) -> None:
    """Apply the selected provider's settings rules; raise ValueError."""

    match settings.kubernetes_target:
        case "kind":
            # Kind is the unrestricted local developer target.
            return
        case "gke":
            from rudder_cp.runtime.providers.gke import validate_settings
        case "eks":
            from rudder_cp.runtime.providers.eks import validate_settings
        case "aks":
            from rudder_cp.runtime.providers.aks import validate_settings
        case _:
            raise ValueError(f"Unsupported RUDDER_KUBERNETES_TARGET={settings.kubernetes_target}.")
    validate_settings(settings)


def broker_for_target(
    target: str,
    *,
    project_id: str,
    backup_service_account: str,
    iam_factory: Callable[[], GoogleIamPolicyApi],
) -> BackupIdentityBinder | None:
    """The broker-side binder for one target, or None when unconfigured.

    The backup identity broker runs as its own Pod with its own cloud
    permission. ``None`` makes the broker app answer 503. An EKS or AKS
    broker reads its own environment and raises ``ValueError`` when it cannot
    run (the app answers 503 with that message).

    The broker is deployed only on a managed cluster. Every other target keeps
    the historical GKE broker, so an unset or unexpected
    ``RUDDER_KUBERNETES_TARGET`` behaves exactly as before. The keyword
    arguments are the GKE broker's.
    """

    match target:
        case "eks":
            from rudder_cp.runtime.providers.eks import broker_from_environment

            return broker_from_environment()
        case "aks":
            from rudder_cp.runtime.providers.aks import broker_from_environment

            return broker_from_environment()
    if not project_id or not backup_service_account:
        return None
    from rudder_cp.runtime.backup_identity import GkeBackupIdentityBroker

    return GkeBackupIdentityBroker(
        project_id=project_id,
        backup_service_account=backup_service_account,
        iam=iam_factory(),
    )

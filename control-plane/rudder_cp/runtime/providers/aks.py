# Stub owned by WP3 (AKS). Replace wholesale.
"""AKS: scaffolding only. This build refuses ``RUDDER_KUBERNETES_TARGET=aks``.

The class flags are final (the design fixes them). Every method raises until
the AKS provider lands, and ``validate_settings`` fails closed so an AKS
control plane cannot start from this build.

Module contract (``rudder_cp.runtime.providers``): ``AksProvider``,
``validate_settings(settings)`` and ``broker_from_environment()``.
"""

from __future__ import annotations

from typing import ClassVar

from rudder_cp.config import KubernetesTarget, Settings
from rudder_cp.runtime.providers.base import (
    BackupIdentityBinder,
    BackupObjectStore,
    CloudProvider,
    ImageBuilder,
    WorkloadPlacement,
)

UNAVAILABLE = "RUDDER_KUBERNETES_TARGET=aks is not available in this build yet."


def validate_settings(settings: Settings) -> None:
    raise ValueError(UNAVAILABLE)


def broker_from_environment() -> BackupIdentityBinder:
    """The AKS backup identity broker, configured from its own environment."""
    raise ValueError(UNAVAILABLE)


class AksProvider(CloudProvider):
    name: ClassVar[KubernetesTarget] = "aks"
    display_name: ClassVar[str] = "AKS"
    image_builder: ClassVar[ImageBuilder] = "buildkit"
    requires_immutable_digest: ClassVar[bool] = True
    registry_insecure: ClassVar[bool] = False

    def workload_placement(self) -> WorkloadPlacement:
        raise NotImplementedError(UNAVAILABLE)

    def certificate_issuer(self) -> str:
        raise NotImplementedError(UNAVAILABLE)

    def validate_image_reference(self, image: str) -> str:
        raise NotImplementedError(UNAVAILABLE)

    def backup_store(self) -> BackupObjectStore | None:
        raise NotImplementedError(UNAVAILABLE)

    def accounting_node_hostname(self) -> str | None:
        raise NotImplementedError(UNAVAILABLE)

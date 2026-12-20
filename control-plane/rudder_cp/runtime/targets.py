"""Select the cloud provider for a Rudder control plane.

``cloud_provider`` is the single place a ``RUDDER_KUBERNETES_TARGET`` name
becomes behaviour. The other functions keep their historical signatures and
delegate to the selected provider.
"""

from __future__ import annotations

from rudder_cp.config import Settings
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, RuntimeSettings
from rudder_cp.runtime.providers.aks import AksProvider
from rudder_cp.runtime.providers.base import BackupIdentityBinder, CloudProvider
from rudder_cp.runtime.providers.eks import EksProvider
from rudder_cp.runtime.providers.gke import GkeProvider
from rudder_cp.runtime.providers.kind import KindProvider

__all__ = [
    "AsyncKubernetesApi",
    "backup_identity_broker_from",
    "cloud_provider",
    "load_kubernetes_client",
    "runtime_settings_from",
]


def cloud_provider(settings: Settings) -> CloudProvider:
    """The single place a target name becomes behaviour."""

    match settings.kubernetes_target:
        case "kind":
            return KindProvider(settings)
        case "gke":
            return GkeProvider(settings)
        case "eks":
            return EksProvider(settings)
        case "aks":
            return AksProvider(settings)
    # Settings validation makes this unreachable; a hand-built settings
    # object must still never fall back to some other target.
    raise ValueError(f"Unsupported RUDDER_KUBERNETES_TARGET={settings.kubernetes_target}.")


def runtime_settings_from(settings: Settings) -> RuntimeSettings:
    """Translate global settings once so every target behaves identically."""

    return cloud_provider(settings).runtime_settings()


def backup_identity_broker_from(settings: Settings) -> BackupIdentityBinder | None:
    """The private broker client, only for a verified backup integration."""

    return cloud_provider(settings).backup_identity_binder()


async def load_kubernetes_client(settings: Settings) -> AsyncKubernetesApi:
    """Authenticate the way the selected target requires (kubeconfig on Kind,
    the mounted ServiceAccount on a managed cluster)."""

    provider = cloud_provider(settings)
    return await provider.kubernetes_client(provider.runtime_settings())

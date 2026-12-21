"""Read-only facts about where this control plane runs.

``GET /platform/runtime`` tells a signed-in user which runtime target the
control plane drives (local Docker, Kind, GKE, EKS or AKS) and how far that
target has been verified. It returns names and fixed status strings only:
never a cloud project or account ID, a region, a domain, a registry, a bucket,
a cluster endpoint, or any credential. The verification wording is the same as
``docs/multi-cloud.md``; change both together.
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from rudder_cp.config import Settings, get_settings
from rudder_cp.runtime.targets import cloud_provider

router = APIRouter(prefix="/platform", tags=["platform"])

RuntimeTargetName = Literal["docker", "kind", "gke", "eks", "aks"]
VerificationStatus = Literal["verified", "verified_historical", "not_verified"]

# One row per target: (status, status label). Kept here, beside the endpoint,
# so the UI never invents a claim the documentation does not make.
_VERIFICATION: dict[RuntimeTargetName, tuple[VerificationStatus, str]] = {
    "docker": ("verified", "Verified locally"),
    "kind": ("verified", "Verified locally"),
    "gke": (
        "verified_historical",
        "Verified through 2026-08-15; paused for cost since 2026-12-20",
    ),
    "eks": (
        "not_verified",
        "Implemented and contract-tested; never run on a real EKS cluster",
    ),
    "aks": (
        "not_verified",
        "Implemented and contract-tested; never run on a real AKS cluster",
    ),
}


class RuntimeTargetRead(BaseModel):
    runtime: Literal["docker", "kubernetes"] = Field(
        description="The execution backend: the Docker node agent or a Kubernetes cluster."
    )
    target: RuntimeTargetName = Field(
        description="`docker` on the Docker runtime, otherwise RUDDER_KUBERNETES_TARGET."
    )
    label: str = Field(description="A display name, for example `Kind` or `GKE`.")
    status: VerificationStatus = Field(
        description="How far Rudder has verified this target (see docs/multi-cloud.md)."
    )
    status_label: str = Field(description="A one-line, human-readable form of `status`.")


def runtime_target(settings: Settings) -> RuntimeTargetRead:
    """Describe the configured target without reading any secret or cloud ID."""

    if settings.runtime == "docker":
        target: RuntimeTargetName = "docker"
        label = "Local Docker"
    else:
        provider = cloud_provider(settings)
        target = provider.name
        label = provider.display_name
    status, status_label = _VERIFICATION[target]
    return RuntimeTargetRead(
        runtime=settings.runtime,
        target=target,
        label=label,
        status=status,
        status_label=status_label,
    )


@router.get(
    "/runtime",
    response_model=RuntimeTargetRead,
    operation_id="get_runtime_target",
    summary="The runtime target this control plane runs on",
)
async def get_runtime_target(
    settings: Annotated[Settings, Depends(get_settings)],
) -> RuntimeTargetRead:
    return runtime_target(settings)

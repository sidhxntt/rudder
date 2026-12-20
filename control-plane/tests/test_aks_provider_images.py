"""AKS releases accept only immutable ACR digests under RUDDER_REGISTRY."""

from __future__ import annotations

import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime.providers.aks import AksProvider, validate_acr_image

DIGEST = "sha256:" + "a" * 64
REGISTRY = "rudderexample.azurecr.io/rudder"
MESSAGE = "AKS releases require an Azure Container Registry immutable digest reference."


def _provider() -> AksProvider:
    return AksProvider(Settings.model_construct(kubernetes_target="aks", registry=REGISTRY))


@pytest.mark.parametrize(
    "image",
    [
        f"{REGISTRY}/svc-1234@{DIGEST}",
        f"{REGISTRY}/team/api.v2_x-y@{DIGEST}",
    ],
)
def test_accepts_an_acr_digest_under_the_configured_repository(image: str) -> None:
    assert _provider().validate_image_reference(image) == image


@pytest.mark.parametrize(
    "image",
    [
        f"{REGISTRY}/svc:abc123",  # a tag
        f"{REGISTRY}/svc@sha256:{'a' * 63}",  # a short digest
        f"{REGISTRY}/svc@sha256:{'A' * 64}",  # an upper-case digest
        f"{REGISTRY}/svc@sha512:{'a' * 128}",
        f"otherregistry.azurecr.io/rudder/svc@{DIGEST}",  # another registry
        f"rudderexample.azurecr.io/other/svc@{DIGEST}",  # outside the prefix
        f"rudderexample.azurecr.io/rudderevil/svc@{DIGEST}",  # prefix lookalike
        f"{REGISTRY}@{DIGEST}",  # the prefix itself
        f"asia-south1-docker.pkg.dev/project/rudder/svc@{DIGEST}",
        f"123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder/svc@{DIGEST}",
        f"rudderexample.azurecr.io.evil.example/rudder/svc@{DIGEST}",
        f"{REGISTRY}/Svc@{DIGEST}",  # repositories are lower case
        "",
    ],
)
def test_rejects_everything_else(image: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        _provider().validate_image_reference(image)
    assert str(excinfo.value) == MESSAGE


def test_an_empty_registry_setting_accepts_nothing() -> None:
    with pytest.raises(ValueError, match="immutable digest reference"):
        validate_acr_image(f"{REGISTRY}/svc@{DIGEST}", registry="")


def test_a_trailing_slash_in_the_registry_setting_is_tolerated() -> None:
    image = f"{REGISTRY}/svc@{DIGEST}"
    assert validate_acr_image(image, registry=f"{REGISTRY}/") == image

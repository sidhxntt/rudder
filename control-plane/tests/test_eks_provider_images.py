"""EKS releases accept only an immutable digest in the configured ECR prefix."""

from __future__ import annotations

import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime import targets
from rudder_cp.runtime.providers.eks import IMAGE_REFERENCE_MESSAGE, EksProvider

REGISTRY = "123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder"
DIGEST = "sha256:" + "0123456789abcdef" * 4


def _provider() -> EksProvider:
    settings = Settings.model_construct(
        kubernetes_target="eks", registry=REGISTRY, aws_region="ap-south-1"
    )
    provider = targets.cloud_provider(settings)
    assert isinstance(provider, EksProvider)
    return provider


@pytest.mark.parametrize(
    "image",
    [
        f"{REGISTRY}/0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0@{DIGEST}",
        f"{REGISTRY}/team/web.api_v2@{DIGEST}",
    ],
)
def test_accepts_an_ecr_digest_in_the_configured_prefix(image: str) -> None:
    assert _provider().validate_image_reference(image) == image


@pytest.mark.parametrize(
    "image",
    [
        pytest.param(f"{REGISTRY}/svc:abc123", id="tag"),
        pytest.param(f"{REGISTRY}/svc:abc123@{DIGEST}", id="tag-and-digest"),
        pytest.param(f"{REGISTRY}/svc@sha256:{'a' * 63}", id="short-digest"),
        pytest.param(f"{REGISTRY}/svc@sha256:{'A' * 64}", id="uppercase-digest"),
        pytest.param(f"{REGISTRY}/svc@sha512:{'a' * 64}", id="other-algorithm"),
        pytest.param(
            f"210987654321.dkr.ecr.ap-south-1.amazonaws.com/rudder/svc@{DIGEST}",
            id="another-account",
        ),
        pytest.param(
            f"123456789012.dkr.ecr.us-east-1.amazonaws.com/rudder/svc@{DIGEST}",
            id="another-region",
        ),
        pytest.param(
            f"asia-south1-docker.pkg.dev/project/rudder/svc@{DIGEST}", id="artifact-registry"
        ),
        pytest.param(f"rudderacr.azurecr.io/rudder/svc@{DIGEST}", id="acr"),
        pytest.param(
            f"123456789012.dkr.ecr.ap-south-1.amazonaws.com/other/svc@{DIGEST}",
            id="missing-prefix",
        ),
        pytest.param(f"{REGISTRY}-evil/svc@{DIGEST}", id="prefix-lookalike"),
        pytest.param(f"{REGISTRY}@{DIGEST}", id="prefix-itself"),
        pytest.param(f"docker.io/library/postgres@{DIGEST}", id="docker-hub"),
    ],
)
def test_rejects_everything_else(image: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        _provider().validate_image_reference(image)
    assert str(excinfo.value) == IMAGE_REFERENCE_MESSAGE

"""ECR push credentials and repository creation, against mocked HTTP only.

The credentials are the AWS documentation example key pair; the clock is
fixed. No test here opens a socket: the default HTTP client is replaced by
one that fails.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime.providers import aws_api
from rudder_cp.runtime.providers.aws_api import AwsApiError, AwsCredentials, sign_v4
from rudder_cp.runtime.providers.eks import EksProvider

ACCESS_KEY = "AKIAIOSFODNN7EXAMPLE"  # gitleaks:allow
SECRET_KEY = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"  # gitleaks:allow
SESSION_TOKEN = "example-session-token"  # gitleaks:allow
NOW = datetime(2026, 12, 21, 10, 30, 0, tzinfo=UTC)
REGISTRY_HOST = "123456789012.dkr.ecr.ap-south-1.amazonaws.com"
REGISTRY = f"{REGISTRY_HOST}/rudder"
AGENT_URI = "http://169.254.170.23/v1/credentials"
ECR_HOST = "api.ecr.ap-south-1.amazonaws.com"
SIGNATURE = re.compile(
    rf"^AWS4-HMAC-SHA256 Credential={ACCESS_KEY}/20261221/ap-south-1/ecr/aws4_request, "
    r"SignedHeaders=content-type;host;x-amz-date;x-amz-security-token;x-amz-target, "
    r"Signature=[0-9a-f]{64}$"
)


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> httpx.AsyncClient:
        raise AssertionError("a test reached for a real HTTP client")

    monkeypatch.setattr(aws_api, "new_http_client", refuse)


@pytest.fixture
def token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "eks-pod-identity-token"
    path.write_text("projected-token-1\n", encoding="utf-8")
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", AGENT_URI)
    monkeypatch.setenv("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", str(path))
    return path


def _rotate(path: Path, token: str) -> None:
    """What kubelet does to the projected token."""
    path.write_text(token, encoding="utf-8")


class _Aws:
    """The Pod Identity agent plus ECR, recording every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.ecr_responses: list[httpx.Response] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "169.254.170.23":
            return httpx.Response(
                200,
                json={
                    "AccessKeyId": ACCESS_KEY,
                    "SecretAccessKey": SECRET_KEY,
                    "Token": SESSION_TOKEN,
                    "AccountId": "123456789012",
                    "Expiration": "2026-12-21T16:30:00Z",
                },
            )
        assert request.url.host == ECR_HOST
        return self.ecr_responses.pop(0)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def ecr_requests(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.host == ECR_HOST]


def _provider(http: httpx.AsyncClient) -> EksProvider:
    settings = Settings.model_construct(
        kubernetes_target="eks", registry=REGISTRY, aws_region="ap-south-1"
    )
    return EksProvider(settings, http=http)


def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(aws_api, "_utc_now", lambda: NOW)


def _assert_signed(request: httpx.Request, target: str) -> None:
    assert request.method == "POST"
    assert request.url.path == "/"
    assert request.headers["content-type"] == "application/x-amz-json-1.1"
    assert request.headers["x-amz-target"] == f"AmazonEC2ContainerRegistry_V20150921.{target}"
    assert request.headers["x-amz-date"] == "20261221T103000Z"
    assert request.headers["x-amz-security-token"] == SESSION_TOKEN
    assert SIGNATURE.fullmatch(request.headers["authorization"])
    # The signature is exactly SigV4 over what went on the wire.
    expected = sign_v4(
        method="POST",
        url=str(request.url),
        headers={
            "Host": request.headers["host"],
            "Content-Type": request.headers["content-type"],
            "X-Amz-Target": request.headers["x-amz-target"],
        },
        body=request.content,
        credentials=AwsCredentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN),
        region="ap-south-1",
        service="ecr",
        now=NOW,
    )
    assert request.headers["authorization"] == expected["Authorization"]


def _token_response(user: str = "AWS", host: str = REGISTRY_HOST) -> httpx.Response:
    token = base64.b64encode(f"{user}:ecr-password-example".encode()).decode()
    return httpx.Response(
        200,
        json={
            "authorizationData": [
                {
                    "authorizationToken": token,
                    "expiresAt": 1798000000.0,
                    "proxyEndpoint": f"https://{host}",
                }
            ]
        },
        headers={"content-type": "application/x-amz-json-1.1"},
    )


@pytest.mark.asyncio
async def test_registry_credentials_come_from_get_authorization_token(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_clock(monkeypatch)
    aws = _Aws()
    aws.ecr_responses.append(_token_response())

    async with aws.client() as http:
        credentials = await _provider(http).registry_credentials()

    assert credentials is not None
    assert (credentials.registry_host, credentials.username, credentials.password) == (
        REGISTRY_HOST,
        "AWS",
        "ecr-password-example",
    )
    assert "ecr-password-example" not in repr(credentials)

    agent, ecr = aws.requests
    assert str(agent.url) == AGENT_URI
    assert agent.method == "GET"
    assert agent.headers["authorization"] == "projected-token-1"  # gitleaks:allow
    _assert_signed(ecr, "GetAuthorizationToken")
    assert json.loads(ecr.content) == {}


@pytest.mark.asyncio
async def test_the_rotating_token_file_is_reread_for_every_call(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_clock(monkeypatch)
    aws = _Aws()
    aws.ecr_responses.extend([_token_response(), _token_response()])

    async with aws.client() as http:
        provider = _provider(http)
        await provider.registry_credentials()
        _rotate(token_file, "projected-token-2")  # gitleaks:allow
        await provider.registry_credentials()

    agent_tokens = [
        request.headers["authorization"]
        for request in aws.requests
        if request.url.host == "169.254.170.23"
    ]
    assert agent_tokens == ["projected-token-1", "projected-token-2"]  # gitleaks:allow


@pytest.mark.asyncio
async def test_a_token_for_another_registry_is_refused(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_clock(monkeypatch)
    aws = _Aws()
    aws.ecr_responses.append(_token_response(host="210987654321.dkr.ecr.ap-south-1.amazonaws.com"))

    async with aws.client() as http:
        with pytest.raises(RuntimeError, match="not for RUDDER_REGISTRY host"):
            await _provider(http).registry_credentials()


@pytest.mark.asyncio
async def test_create_repository_request(token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixed_clock(monkeypatch)
    aws = _Aws()
    aws.ecr_responses.append(
        httpx.Response(200, json={"repository": {"repositoryName": "rudder/svc-1"}})
    )

    async with aws.client() as http:
        await _provider(http).ensure_image_repository(f"{REGISTRY}/svc-1")

    (ecr,) = aws.ecr_requests()
    _assert_signed(ecr, "CreateRepository")
    assert json.loads(ecr.content) == {
        "repositoryName": "rudder/svc-1",
        "imageTagMutability": "MUTABLE",
        "imageScanningConfiguration": {"scanOnPush": True},
    }


@pytest.mark.parametrize(
    "error_type",
    ["RepositoryAlreadyExistsException", "com.amazonaws.ecr#RepositoryAlreadyExistsException"],
)
@pytest.mark.asyncio
async def test_an_existing_repository_is_success(
    token_file: Path, monkeypatch: pytest.MonkeyPatch, error_type: str
) -> None:
    _fixed_clock(monkeypatch)
    aws = _Aws()
    aws.ecr_responses.extend(
        [
            httpx.Response(400, json={"__type": error_type, "message": "exists"}),
            httpx.Response(400, json={"__type": error_type, "message": "exists"}),
        ]
    )

    async with aws.client() as http:
        await _provider(http).ensure_image_repository(f"{REGISTRY}/svc-1")
        created = await aws_api.ecr_create_repository("ap-south-1", "rudder/svc-1", http=http)

    assert created is False


@pytest.mark.asyncio
async def test_other_ecr_errors_surface_with_their_code(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixed_clock(monkeypatch)
    aws = _Aws()
    aws.ecr_responses.append(
        httpx.Response(400, json={"__type": "AccessDeniedException", "message": "denied"})
    )

    async with aws.client() as http:
        with pytest.raises(AwsApiError) as excinfo:
            await _provider(http).ensure_image_repository(f"{REGISTRY}/svc-1")

    assert excinfo.value.code == "AccessDeniedException"
    assert excinfo.value.status == 400
    assert SECRET_KEY not in str(excinfo.value)
    assert SESSION_TOKEN not in str(excinfo.value)


@pytest.mark.parametrize(
    "repository",
    [
        "210987654321.dkr.ecr.ap-south-1.amazonaws.com/rudder/svc-1",
        f"{REGISTRY_HOST}/other/svc-1",
        f"{REGISTRY}-evil/svc-1",
    ],
)
@pytest.mark.asyncio
async def test_repositories_outside_the_registry_are_refused_before_any_call(
    token_file: Path, repository: str
) -> None:
    aws = _Aws()
    async with aws.client() as http:
        with pytest.raises(ValueError, match="outside RUDDER_REGISTRY"):
            await _provider(http).ensure_image_repository(repository)
    assert aws.requests == []


@pytest.mark.asyncio
async def test_an_invalid_repository_name_is_refused_before_any_call(token_file: Path) -> None:
    aws = _Aws()
    async with aws.client() as http:
        with pytest.raises(ValueError, match="not a valid ECR repository name"):
            await _provider(http).ensure_image_repository(f"{REGISTRY}/Upper_Case")
    assert aws.requests == []


@pytest.mark.asyncio
async def test_missing_pod_identity_environment_fails_clearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", raising=False)
    monkeypatch.delenv("AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE", raising=False)
    aws = _Aws()

    async with aws.client() as http:
        with pytest.raises(RuntimeError, match="EKS Pod Identity credentials are unavailable"):
            await _provider(http).registry_credentials()
    assert aws.requests == []


@pytest.mark.parametrize(
    "uri",
    ["http://metadata.example.com/creds", "http://169.254.169.254/latest", "ftp://127.0.0.1/"],
)
@pytest.mark.asyncio
async def test_the_token_is_never_sent_to_an_unexpected_host(
    token_file: Path, monkeypatch: pytest.MonkeyPatch, uri: str
) -> None:
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", uri)
    aws = _Aws()

    async with aws.client() as http:
        with pytest.raises(RuntimeError, match="must name the EKS Pod Identity agent"):
            await aws_api.pod_identity_credentials(http)
    assert aws.requests == []


@pytest.mark.parametrize(
    ("status", "payload", "message"),
    [
        (401, {}, "refused the credential request"),
        (200, {"AccessKeyId": ACCESS_KEY}, "incomplete credentials"),
        (200, [], "invalid credentials"),
    ],
)
@pytest.mark.asyncio
async def test_bad_agent_answers_fail_closed(
    token_file: Path, status: int, payload: Any, message: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(RuntimeError, match=message):
            await aws_api.pod_identity_credentials(http)


@pytest.mark.asyncio
async def test_an_empty_token_file_fails_closed(token_file: Path) -> None:
    _rotate(token_file, "  \n")
    aws = _Aws()
    async with aws.client() as http:
        with pytest.raises(RuntimeError, match="empty or malformed"):
            await aws_api.pod_identity_credentials(http)
    assert aws.requests == []


@pytest.mark.parametrize("token", ["bm9jb2xvbg==", "!!!"])  # gitleaks:allow
@pytest.mark.asyncio
async def test_a_malformed_ecr_token_fails_closed(
    token_file: Path, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    _fixed_clock(monkeypatch)
    aws = _Aws()
    aws.ecr_responses.append(
        httpx.Response(200, json={"authorizationData": [{"authorizationToken": token}]})
    )
    async with aws.client() as http:
        with pytest.raises(RuntimeError, match="malformed authorization token"):
            await _provider(http).registry_credentials()

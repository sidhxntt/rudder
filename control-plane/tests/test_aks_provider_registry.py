"""Workload ID token and ACR exchange, against mocked HTTP only."""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime.providers import azure_api
from rudder_cp.runtime.providers.aks import AksProvider

TENANT = "00000000-0000-0000-0000-00000000aaaa"
CLIENT = "00000000-0000-0000-0000-00000000cccc"
# Obviously fake token material; never a real credential.
PROJECTED = "fake-projected-sa-token"  # gitleaks:allow
ENTRA = "fake-entra-access-token"  # gitleaks:allow
REFRESH = "fake-acr-refresh-token"  # gitleaks:allow


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "azure-identity-token"
    path.write_text(PROJECTED + "\n", encoding="utf-8")
    return path


@pytest.fixture
def workload_env(monkeypatch: pytest.MonkeyPatch, token_file: Path) -> dict[str, str]:
    env = {
        "AZURE_CLIENT_ID": CLIENT,
        "AZURE_TENANT_ID": TENANT,
        "AZURE_AUTHORITY_HOST": "https://login.microsoftonline.com/",
        "AZURE_FEDERATED_TOKEN_FILE": str(token_file),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return env


def _form(request: httpx.Request) -> dict[str, str]:
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


def _handler(requests: list[httpx.Request]):
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"token_type": "Bearer", "access_token": ENTRA})
        if request.url.host == "rudderexample.azurecr.io":
            return httpx.Response(200, json={"refresh_token": REFRESH})
        return httpx.Response(599)

    return handle


@pytest.mark.asyncio
async def test_token_request_uses_the_projected_token_as_client_assertion(
    workload_env: dict[str, str], token_file: Path
) -> None:
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler(requests))) as http:
        token = await azure_api.workload_identity_token(azure_api.ACR_SCOPE, http=http)
        # kubelet rotates the projected token; the next call must see the new one.
        await asyncio.to_thread(token_file.write_text, "fake-rotated-sa-token", "utf-8")
        await azure_api.workload_identity_token(azure_api.ARM_SCOPE, http=http)

    assert token == ENTRA
    first, second = requests
    assert first.method == "POST"
    assert str(first.url) == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    assert _form(first) == {
        "client_id": CLIENT,
        "scope": "https://containerregistry.azure.net/.default",
        "grant_type": "client_credentials",
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": PROJECTED,
    }
    assert "authorization" not in first.headers
    assert _form(second)["client_assertion"] == "fake-rotated-sa-token"
    assert _form(second)["scope"] == "https://management.azure.com/.default"


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["https://login.example.test", "https://login.example.test/"])
async def test_authority_host_with_or_without_a_trailing_slash(
    authority: str, token_file: Path
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"access_token": ENTRA})

    environ = {
        "AZURE_CLIENT_ID": CLIENT,
        "AZURE_TENANT_ID": TENANT,
        "AZURE_AUTHORITY_HOST": authority,
        "AZURE_FEDERATED_TOKEN_FILE": str(token_file),
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        await azure_api.workload_identity_token("scope", http=http, environ=environ)
    assert str(requests[0].url) == f"https://login.example.test/{TENANT}/oauth2/v2.0/token"


@pytest.mark.asyncio
async def test_authority_defaults_to_the_public_cloud(token_file: Path) -> None:
    identity = azure_api.WorkloadIdentityEnvironment.from_environ(
        {
            "AZURE_CLIENT_ID": CLIENT,
            "AZURE_TENANT_ID": TENANT,
            "AZURE_FEDERATED_TOKEN_FILE": str(token_file),
        }
    )
    assert identity.token_url == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"


def test_missing_workload_identity_is_a_clear_error() -> None:
    with pytest.raises(RuntimeError, match="AZURE_CLIENT_ID, AZURE_FEDERATED_TOKEN_FILE missing"):
        azure_api.WorkloadIdentityEnvironment.from_environ({"AZURE_TENANT_ID": TENANT})


@pytest.mark.asyncio
async def test_entra_errors_name_the_problem_but_never_the_assertion(
    workload_env: dict[str, str],
) -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": "invalid_client", "error_description": "AADSTS70021: no match"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(azure_api.AzureApiError) as excinfo:
            await azure_api.workload_identity_token(azure_api.ACR_SCOPE, http=http)

    assert excinfo.value.status_code == 401
    assert "invalid_client" in str(excinfo.value)
    assert "AADSTS70021" in str(excinfo.value)
    assert PROJECTED not in str(excinfo.value)


@pytest.mark.asyncio
async def test_acr_exchange_form() -> None:
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler(requests))) as http:
        refresh = await azure_api.acr_refresh_token(
            "rudderexample.azurecr.io", access_token=ENTRA, tenant_id=TENANT, http=http
        )

    assert refresh == REFRESH
    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "https://rudderexample.azurecr.io/oauth2/exchange"
    assert _form(request) == {
        "grant_type": "access_token",
        "service": "rudderexample.azurecr.io",
        "tenant": TENANT,
        "access_token": ENTRA,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host",
    [
        "registry.example.com",
        "rudderexample.azurecr.io.evil.example",
        "localhost:5000",
        "abcd.azurecr.io",
    ],
)
async def test_an_entra_token_is_never_sent_to_a_non_acr_host(host: str) -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        pytest.fail("no request may leave for a non-ACR host")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(ValueError, match="not an Azure Container Registry login server"):
            await azure_api.acr_refresh_token(host, access_token=ENTRA, tenant_id=TENANT, http=http)


@pytest.mark.asyncio
async def test_acr_errors_never_echo_the_access_token() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"errors": [{"code": "UNAUTHORIZED", "message": "no"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        with pytest.raises(azure_api.AzureApiError) as excinfo:
            await azure_api.acr_refresh_token(
                "rudderexample.azurecr.io", access_token=ENTRA, tenant_id=TENANT, http=http
            )
    assert "UNAUTHORIZED" in str(excinfo.value)
    assert ENTRA not in str(excinfo.value)


@pytest.mark.asyncio
async def test_registry_credentials_end_to_end(workload_env: dict[str, str]) -> None:
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler(requests))) as http:
        provider = AksProvider(
            Settings.model_construct(
                kubernetes_target="aks", registry="rudderexample.azurecr.io/rudder"
            ),
            http=http,
        )
        credentials = await provider.registry_credentials()

    assert credentials is not None
    assert credentials.registry_host == "rudderexample.azurecr.io"
    assert credentials.username == "00000000-0000-0000-0000-000000000000"
    assert credentials.password == REFRESH
    assert REFRESH not in repr(credentials)
    assert [request.url.host for request in requests] == [
        "login.microsoftonline.com",
        "rudderexample.azurecr.io",
    ]
    # The ACR audience works whether or not the registry accepts ARM tokens.
    assert _form(requests[0])["scope"] == "https://containerregistry.azure.net/.default"
    assert _form(requests[1])["access_token"] == ENTRA

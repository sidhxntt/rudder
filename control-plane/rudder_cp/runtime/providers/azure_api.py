"""The few Azure REST calls the AKS provider and its backup broker make.

Raw ``httpx`` keeps the image small and matches the GCP code. Every
network-touching function takes an optional ``http`` client so that tests can
inject ``httpx.MockTransport``; nothing here reads a static credential.

Vendor facts this module depends on (checked against the public docs, 2026-12):

* Microsoft Entra client-credentials flow with a federated assertion:
  ``POST {authority}/{tenant}/oauth2/v2.0/token`` with ``client_id``,
  ``scope``, ``grant_type=client_credentials``,
  ``client_assertion_type=urn:ietf:params:oauth:client-assertion-type:jwt-bearer``
  and ``client_assertion``.
  https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow
* The Workload ID webhook injects ``AZURE_CLIENT_ID``, ``AZURE_TENANT_ID``,
  ``AZURE_AUTHORITY_HOST`` and ``AZURE_FEDERATED_TOKEN_FILE`` into Pods
  labelled ``azure.workload.identity/use: "true"``. The projected token
  rotates, so the file is re-read for every exchange.
  https://azure.github.io/azure-workload-identity/docs/installation/mutating-admission-webhook.html
* ACR exchange: ``POST https://<registry>/oauth2/exchange`` with
  ``grant_type=access_token``, ``service``, ``tenant`` and ``access_token``
  returns ``{"refresh_token": ...}``; ``docker login`` then uses the null GUID
  as the user name. An Entra token for ``https://containerregistry.azure.net``
  is accepted whether or not the registry's "authentication-as-arm" policy is
  enabled; an ARM-audience token is rejected when that policy is disabled.
  https://github.com/Azure/acr/blob/main/docs/AAD-OAuth.md
  https://learn.microsoft.com/en-us/azure/container-registry/container-registry-disable-authentication-as-arm
* Federated identity credentials (FICs) on a user-assigned managed identity:
  ``api-version=2023-01-31`` is the first GA version and is still listed as
  supported; PUT returns 200/201, list returns ``value`` plus ``nextLink``,
  DELETE returns 200, or 204 when the credential does not exist. At most 20
  FICs per identity; concurrent writes on one identity fail with 409.
  https://learn.microsoft.com/en-us/rest/api/managedidentity/federated-identity-credentials/create-or-update
  https://learn.microsoft.com/en-us/entra/workload-id/workload-identity-federation-considerations
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

ENTRA_DEFAULT_AUTHORITY = "https://login.microsoftonline.com/"
ARM_ENDPOINT = "https://management.azure.com"
ARM_SCOPE = "https://management.azure.com/.default"
ACR_SCOPE = "https://containerregistry.azure.net/.default"
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
# The fixed audience Workload ID projects into Pods and FICs must trust.
WORKLOAD_IDENTITY_AUDIENCE = "api://AzureADTokenExchange"
# Pinned GA api-version for Microsoft.ManagedIdentity FIC calls.
MANAGED_IDENTITY_API_VERSION = "2023-01-31"
# The user name ``docker login`` uses with an ACR refresh token.
ACR_REFRESH_TOKEN_USERNAME = "00000000-0000-0000-0000-000000000000"
# Azure's hard limit of FICs on one user-assigned managed identity.
MAX_FEDERATED_CREDENTIALS = 20

# An ACR login server in the public cloud. A token is only ever sent to a host
# that matches, so a mistyped registry cannot leak an Entra token elsewhere.
ACR_LOGIN_SERVER = re.compile(r"^[a-z0-9]{5,50}\.azurecr\.io$")
_MAX_LIST_PAGES = 10
_ERROR_TEXT_LIMIT = 300


class AzureApiError(RuntimeError):
    """An Azure call failed. The message never contains a token."""

    def __init__(self, message: str, *, status_code: int | None = None, code: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


@dataclass(frozen=True, slots=True)
class WorkloadIdentityEnvironment:
    """What the Workload ID webhook injected into this Pod."""

    client_id: str
    tenant_id: str
    authority_host: str
    token_file: str

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> WorkloadIdentityEnvironment:
        env = os.environ if environ is None else environ
        missing = [
            name
            for name in ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_FEDERATED_TOKEN_FILE")
            if not env.get(name)
        ]
        if missing:
            raise RuntimeError(
                "Microsoft Entra Workload ID is not configured for this Pod: "
                + ", ".join(missing)
                + ' missing. Label the Pod azure.workload.identity/use="true" and '
                "annotate its ServiceAccount with azure.workload.identity/client-id."
            )
        return cls(
            client_id=env["AZURE_CLIENT_ID"],
            tenant_id=env["AZURE_TENANT_ID"],
            authority_host=env.get("AZURE_AUTHORITY_HOST") or ENTRA_DEFAULT_AUTHORITY,
            token_file=env["AZURE_FEDERATED_TOKEN_FILE"],
        )

    @property
    def token_url(self) -> str:
        authority = self.authority_host.rstrip("/")
        return f"{authority}/{quote(self.tenant_id, safe='')}/oauth2/v2.0/token"


def _read_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


@asynccontextmanager
async def _client(http: httpx.AsyncClient | None) -> AsyncIterator[httpx.AsyncClient]:
    if http is not None:
        yield http
        return
    async with httpx.AsyncClient(timeout=10.0) as owned:
        yield owned


def _error_detail(response: httpx.Response) -> tuple[str, str]:
    """(code, message) from an Entra, ACR or ARM error body; never a token."""

    try:
        payload = response.json()
    except ValueError:
        return "", ""
    if not isinstance(payload, dict):
        return "", ""
    error = payload.get("error")
    if isinstance(error, dict):  # ARM: {"error": {"code": ..., "message": ...}}
        code, message = error.get("code", ""), error.get("message", "")
    else:  # Entra: {"error": "invalid_client", "error_description": ...}
        code, message = error or "", payload.get("error_description", "")
        if not code and isinstance(payload.get("errors"), list) and payload["errors"]:
            first = payload["errors"][0]  # ACR: {"errors": [{"code", "message"}]}
            if isinstance(first, dict):
                code, message = first.get("code", ""), first.get("message", "")
    return str(code)[:_ERROR_TEXT_LIMIT], str(message)[:_ERROR_TEXT_LIMIT]


def _raise_for(response: httpx.Response, what: str) -> None:
    if response.is_success:
        return
    code, message = _error_detail(response)
    detail = ": ".join(part for part in (code, message) if part)
    raise AzureApiError(
        f"{what} failed with HTTP {response.status_code}" + (f" ({detail})" if detail else ""),
        status_code=response.status_code,
        code=code,
    )


async def workload_identity_token(
    scope: str,
    *,
    http: httpx.AsyncClient | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Exchange this Pod's projected ServiceAccount token for an Entra token."""

    identity = WorkloadIdentityEnvironment.from_environ(environ)
    # Re-read on every call: kubelet rotates the projected token.
    assertion = (await asyncio.to_thread(_read_text, identity.token_file)).strip()
    if not assertion:
        raise RuntimeError("the Workload ID federated token file is empty")
    async with _client(http) as client:
        response = await client.post(
            identity.token_url,
            data={
                "client_id": identity.client_id,
                "scope": scope,
                "grant_type": "client_credentials",
                "client_assertion_type": CLIENT_ASSERTION_TYPE,
                "client_assertion": assertion,
            },
        )
    _raise_for(response, "Microsoft Entra token request")
    token = response.json().get("access_token")
    if not isinstance(token, str) or not token:
        raise AzureApiError("Microsoft Entra did not return an access token")
    return token


async def acr_refresh_token(
    registry_host: str,
    *,
    access_token: str,
    tenant_id: str,
    http: httpx.AsyncClient | None = None,
) -> str:
    """Exchange an Entra token for an ACR refresh token (a push credential)."""

    if not ACR_LOGIN_SERVER.fullmatch(registry_host):
        raise ValueError(f"{registry_host!r} is not an Azure Container Registry login server")
    async with _client(http) as client:
        response = await client.post(
            f"https://{registry_host}/oauth2/exchange",
            data={
                "grant_type": "access_token",
                "service": registry_host,
                "tenant": tenant_id,
                "access_token": access_token,
            },
        )
    _raise_for(response, "Azure Container Registry token exchange")
    token = response.json().get("refresh_token")
    if not isinstance(token, str) or not token:
        raise AzureApiError("Azure Container Registry did not return a refresh token")
    return token


# ---- managed identity federated credentials (ARM) --------------------------


@dataclass(frozen=True, slots=True)
class UserAssignedIdentity:
    subscription_id: str
    resource_group: str
    name: str

    @property
    def credentials_url(self) -> str:
        return (
            f"{ARM_ENDPOINT}/subscriptions/{quote(self.subscription_id, safe='')}"
            f"/resourceGroups/{quote(self.resource_group, safe='')}"
            "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/"
            f"{quote(self.name, safe='')}/federatedIdentityCredentials"
        )

    def credential_url(self, credential_name: str) -> str:
        return f"{self.credentials_url}/{quote(credential_name, safe='')}"


@dataclass(frozen=True, slots=True)
class FederatedCredential:
    name: str
    issuer: str
    subject: str
    audiences: tuple[str, ...] = field(default=())

    @classmethod
    def from_arm(cls, item: Mapping[str, Any]) -> FederatedCredential:
        properties = item.get("properties") or {}
        audiences = properties.get("audiences") or ()
        return cls(
            name=str(item.get("name", "")),
            issuer=str(properties.get("issuer", "")),
            subject=str(properties.get("subject", "")),
            audiences=tuple(str(audience) for audience in audiences),
        )


def _arm_headers(access_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {access_token}"}


async def list_federated_credentials(
    identity: UserAssignedIdentity,
    *,
    access_token: str,
    http: httpx.AsyncClient | None = None,
) -> list[FederatedCredential]:
    """Every FIC on the identity, following ``nextLink`` within ARM only."""

    credentials: list[FederatedCredential] = []
    url: str | None = identity.credentials_url
    params: dict[str, str] | None = {"api-version": MANAGED_IDENTITY_API_VERSION}
    async with _client(http) as client:
        for _page in range(_MAX_LIST_PAGES):
            assert url is not None
            response = await client.get(url, params=params, headers=_arm_headers(access_token))
            _raise_for(response, "Listing federated identity credentials")
            payload = response.json()
            credentials.extend(
                FederatedCredential.from_arm(item)
                for item in payload.get("value", [])
                if isinstance(item, Mapping)
            )
            url = payload.get("nextLink")
            if not url:
                return credentials
            # The bearer token goes to Azure Resource Manager and nowhere else.
            if not url.startswith(f"{ARM_ENDPOINT}/"):
                raise AzureApiError("Azure returned a nextLink outside Azure Resource Manager")
            params = None  # nextLink already carries api-version and $skiptoken
    raise AzureApiError("Listing federated identity credentials did not finish")


async def put_federated_credential(
    identity: UserAssignedIdentity,
    credential: FederatedCredential,
    *,
    access_token: str,
    http: httpx.AsyncClient | None = None,
) -> None:
    """Create or update one FIC (idempotent by name)."""

    async with _client(http) as client:
        response = await client.put(
            identity.credential_url(credential.name),
            params={"api-version": MANAGED_IDENTITY_API_VERSION},
            headers=_arm_headers(access_token),
            json={
                "properties": {
                    "issuer": credential.issuer,
                    "subject": credential.subject,
                    "audiences": list(credential.audiences),
                }
            },
        )
    _raise_for(response, f"Writing federated identity credential {credential.name}")


async def delete_federated_credential(
    identity: UserAssignedIdentity,
    credential_name: str,
    *,
    access_token: str,
    http: httpx.AsyncClient | None = None,
) -> None:
    """Delete one FIC. A credential that is already gone counts as deleted."""

    async with _client(http) as client:
        response = await client.delete(
            identity.credential_url(credential_name),
            params={"api-version": MANAGED_IDENTITY_API_VERSION},
            headers=_arm_headers(access_token),
        )
    if response.status_code == 404:
        return
    _raise_for(response, f"Deleting federated identity credential {credential_name}")

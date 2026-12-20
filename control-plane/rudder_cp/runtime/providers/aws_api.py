"""The small AWS surface the EKS provider needs, over raw httpx.

There is no boto3 here, on purpose: the control-plane image stays small and
the code matches the raw-httpx style of the GCP paths. The surface is
deliberately tiny:

* EKS Pod Identity credentials from the node-local agent
  (``AWS_CONTAINER_CREDENTIALS_FULL_URI`` plus the rotating token in
  ``AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE``), the same container credential
  provider every AWS SDK uses;
* Signature Version 4 request signing, pinned by the AWS published test
  vectors in ``tests/test_eks_sigv4.py``;
* ECR (JSON 1.1): ``GetAuthorizationToken`` and ``CreateRepository``;
* EKS (REST JSON): list, describe, create and delete Pod Identity
  associations.

Every network-touching function takes an optional ``http`` client so tests
can inject ``httpx.MockTransport``, an optional ``credentials`` value and an
optional ``clock``. Without ``credentials`` the call first fetches fresh Pod
Identity credentials. Nothing is cached, so a rotated token or role session
is always picked up; each call costs one extra node-local HTTP request.

Implemented and contract-tested against mocked HTTP only. Not verified
against a real AWS account.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

Clock = Callable[[], datetime]

ALGORITHM = "AWS4-HMAC-SHA256"
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

# The container credential provider variables EKS injects into a Pod whose
# ServiceAccount has a Pod Identity association.
CREDENTIALS_FULL_URI_ENV = "AWS_CONTAINER_CREDENTIALS_FULL_URI"
AUTHORIZATION_TOKEN_FILE_ENV = "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE"

# The EKS Pod Identity agent (IPv4 and IPv6) and the ECS agent. Like the AWS
# SDKs, refuse to send the projected ServiceAccount token anywhere else over
# plain HTTP.
_ALLOWED_CREDENTIAL_HOSTS = frozenset({"169.254.170.23", "fd00:ec2::23", "169.254.170.2"})

ECR_TARGET_PREFIX = "AmazonEC2ContainerRegistry_V20150921"
ECR_CONTENT_TYPE = "application/x-amz-json-1.1"

_REGION = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d+$")
_ECR_REPOSITORY_NAME = re.compile(
    r"^(?:[a-z0-9]+(?:[._-][a-z0-9]+)*/)*[a-z0-9]+(?:[._-][a-z0-9]+)*$"
)
_TIMEOUT_SECONDS = 15.0


def new_http_client() -> httpx.AsyncClient:
    """The client used when a caller passes none (tests patch this)."""
    return httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)


@asynccontextmanager
async def client_scope(http: httpx.AsyncClient | None) -> AsyncIterator[httpx.AsyncClient]:
    if http is not None:
        yield http
        return
    async with new_http_client() as owned:
        yield owned


def _utc_now() -> datetime:
    return datetime.now(UTC)


def is_aws_region(value: str) -> bool:
    return bool(_REGION.fullmatch(value))


# ------------------------------------------------------------ credentials


@dataclass(frozen=True, slots=True)
class AwsCredentials:
    """One short-lived role session. Never logged."""

    access_key_id: str
    secret_access_key: str = field(repr=False)
    session_token: str = field(default="", repr=False)
    expiration: str = ""


class AwsApiError(RuntimeError):
    """An AWS API call failed. Carries the AWS error code, never a credential."""

    def __init__(self, operation: str, status: int, code: str, message: str) -> None:
        self.operation = operation
        self.status = status
        self.code = code
        self.aws_message = message
        super().__init__(
            f"AWS {operation} failed: HTTP {status} {code or 'UnknownError'}"
            + (f": {message}" if message else "")
        )


def _credentials_uri(environ: Mapping[str, str]) -> str:
    uri = environ.get(CREDENTIALS_FULL_URI_ENV, "")
    token_file = environ.get(AUTHORIZATION_TOKEN_FILE_ENV, "")
    if not uri or not token_file:
        raise RuntimeError(
            "EKS Pod Identity credentials are unavailable: "
            f"{CREDENTIALS_FULL_URI_ENV} and {AUTHORIZATION_TOKEN_FILE_ENV} are not set. "
            "Create the Pod Identity association for this ServiceAccount and restart the Pod."
        )
    parts = urlsplit(uri)
    host = parts.hostname or ""
    if parts.scheme == "https":
        return uri
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parts.scheme != "http" or not (loopback or host in _ALLOWED_CREDENTIAL_HOSTS):
        raise RuntimeError(
            f"{CREDENTIALS_FULL_URI_ENV} must name the EKS Pod Identity agent, "
            "a loopback address, or an HTTPS endpoint."
        )
    return uri


def _read_authorization_token(token_path: Path) -> str:
    """A few hundred bytes from a projected volume; read synchronously."""

    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"EKS Pod Identity token file {token_path} could not be read.") from exc
    if not token or "\r" in token or "\n" in token:
        raise RuntimeError(f"EKS Pod Identity token file {token_path} is empty or malformed.")
    return token


async def pod_identity_credentials(
    http: httpx.AsyncClient | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> AwsCredentials:
    """Fetch this Pod's role session from the EKS Pod Identity agent.

    The token file is re-read on every call because kubelet rotates the
    projected ServiceAccount token. The token is sent as the raw
    ``Authorization`` header value, as the AWS SDK container provider does.
    """

    env = os.environ if environ is None else environ
    uri = _credentials_uri(env)
    token = _read_authorization_token(Path(env[AUTHORIZATION_TOKEN_FILE_ENV]))

    async with client_scope(http) as client:
        try:
            response = await client.get(uri, headers={"Authorization": token})
        except httpx.HTTPError as exc:
            raise RuntimeError("EKS Pod Identity agent could not be reached.") from exc
    if response.status_code != 200:
        raise RuntimeError(
            f"EKS Pod Identity agent refused the credential request (HTTP {response.status_code})."
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("EKS Pod Identity agent returned invalid JSON.") from exc
    if not isinstance(payload, Mapping):
        raise RuntimeError("EKS Pod Identity agent returned invalid credentials.")
    access_key = payload.get("AccessKeyId")
    secret_key = payload.get("SecretAccessKey")
    session_token = payload.get("Token", "")
    if not (
        isinstance(access_key, str)
        and access_key
        and isinstance(secret_key, str)
        and secret_key
        and isinstance(session_token, str)
    ):
        raise RuntimeError("EKS Pod Identity agent returned incomplete credentials.")
    expiration = payload.get("Expiration", "")
    return AwsCredentials(
        access_key_id=access_key,
        secret_access_key=secret_key,
        session_token=session_token,
        expiration=expiration if isinstance(expiration, str) else "",
    )


# ------------------------------------------------------------ SigV4


def _uri_encode(value: str, *, keep_slash: bool = False) -> str:
    return quote(value, safe="/-_.~" if keep_slash else "-_.~")


def _canonical_header_value(value: str) -> str:
    return " ".join(value.strip().split())


def _amz_date(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def canonical_request(
    *, method: str, url: str, headers: Mapping[str, str], body: bytes
) -> tuple[str, str]:
    """Return (canonical request, signed header names) for non-S3 services.

    Every header passed in is signed. The path is the one sent on the wire,
    URI-encoded once more as SigV4 requires for every service except S3.
    """

    parts = urlsplit(url)
    path = parts.path or "/"
    canonical_uri = _uri_encode(path, keep_slash=True)
    query = sorted(
        (_uri_encode(key), _uri_encode(value))
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
    )
    canonical_query = "&".join(f"{key}={value}" for key, value in query)
    lowered: dict[str, str] = {}
    for name, value in headers.items():
        key = name.lower().strip()
        # Repeated headers are joined with commas, in order.
        normalised = _canonical_header_value(value)
        lowered[key] = f"{lowered[key]},{normalised}" if key in lowered else normalised
    names = sorted(lowered)
    canonical_headers = "".join(f"{name}:{lowered[name]}\n" for name in names)
    signed_headers = ";".join(names)
    return (
        "\n".join(
            (
                method.upper(),
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                hashlib.sha256(body).hexdigest(),
            )
        ),
        signed_headers,
    )


def credential_scope(now: datetime, region: str, service: str) -> str:
    return f"{now.astimezone(UTC):%Y%m%d}/{region}/{service}/aws4_request"


def string_to_sign(*, canonical: str, now: datetime, region: str, service: str) -> str:
    return "\n".join(
        (
            ALGORITHM,
            _amz_date(now),
            credential_scope(now, region, service),
            hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        )
    )


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def signing_key(secret_access_key: str, now: datetime, region: str, service: str) -> bytes:
    date_key = _hmac(f"AWS4{secret_access_key}".encode(), f"{now.astimezone(UTC):%Y%m%d}")
    return _hmac(_hmac(_hmac(date_key, region), service), "aws4_request")


def sign_v4(
    *,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    credentials: AwsCredentials,
    region: str,
    service: str,
    now: datetime,
) -> dict[str, str]:
    """Return ``headers`` plus every header SigV4 adds, signed.

    ``host`` comes from the URL when it is missing, ``x-amz-date`` from
    ``now``, and ``x-amz-security-token`` from a session credential. All of
    them are signed. The result includes ``Authorization``.
    """

    signed = dict(headers)
    present = {name.lower() for name in signed}
    if "host" not in present:
        signed["Host"] = urlsplit(url).netloc
    if "x-amz-date" not in present:
        signed["X-Amz-Date"] = _amz_date(now)
    if credentials.session_token and "x-amz-security-token" not in present:
        signed["X-Amz-Security-Token"] = credentials.session_token
    canonical, signed_headers = canonical_request(method=method, url=url, headers=signed, body=body)
    to_sign = string_to_sign(canonical=canonical, now=now, region=region, service=service)
    signature = hmac.new(
        signing_key(credentials.secret_access_key, now, region, service),
        to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    signed["Authorization"] = (
        f"{ALGORITHM} Credential={credentials.access_key_id}/"
        f"{credential_scope(now, region, service)}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return signed


# ------------------------------------------------------------ transport


def _error_code(response: httpx.Response, payload: object) -> str:
    raw = response.headers.get("x-amzn-errortype", "")
    if not raw and isinstance(payload, Mapping):
        raw = str(payload.get("__type") or payload.get("code") or "")
    # "ResourceInUseException:http://..." or "com.amazonaws.ecr#RepositoryAlreadyExists..."
    return raw.split(":", 1)[0].rsplit("#", 1)[-1]


async def _signed_call(
    *,
    operation: str,
    service: str,
    region: str,
    method: str,
    url: str,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, str] | None = None,
    body: bytes = b"",
    http: httpx.AsyncClient | None,
    credentials: AwsCredentials | None,
    clock: Clock | None,
) -> Any:
    if not is_aws_region(region):
        raise ValueError(f"{region!r} is not an AWS region name.")
    async with client_scope(http) as client:
        creds = credentials or await pod_identity_credentials(client)
        request = client.build_request(method, url, params=params, content=body or None)
        to_sign = {"Host": request.headers["host"], **(headers or {})}
        signed = sign_v4(
            method=method,
            url=str(request.url),
            headers=to_sign,
            body=body,
            credentials=creds,
            region=region,
            service=service,
            now=(clock or _utc_now)(),
        )
        for name, value in signed.items():
            request.headers[name] = value
        try:
            response = await client.send(request)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"AWS {operation} could not be reached.") from exc
    try:
        payload: object = response.json() if response.content else {}
    except ValueError:
        payload = {}
    if response.status_code >= 400:
        message = ""
        if isinstance(payload, Mapping):
            message = str(payload.get("message") or payload.get("Message") or "")
        raise AwsApiError(operation, response.status_code, _error_code(response, payload), message)
    return payload


# ------------------------------------------------------------ ECR


@dataclass(frozen=True, slots=True)
class EcrAuthorization:
    username: str
    password: str = field(repr=False)
    registry_host: str = ""
    expires_at: object = None


def _ecr_endpoint(region: str) -> str:
    return f"https://api.ecr.{region}.amazonaws.com/"


async def _ecr_call(
    region: str,
    action: str,
    payload: Mapping[str, object],
    *,
    http: httpx.AsyncClient | None,
    credentials: AwsCredentials | None,
    clock: Clock | None,
) -> Any:
    return await _signed_call(
        operation=f"ecr:{action}",
        service="ecr",
        region=region,
        method="POST",
        url=_ecr_endpoint(region),
        headers={
            "Content-Type": ECR_CONTENT_TYPE,
            "X-Amz-Target": f"{ECR_TARGET_PREFIX}.{action}",
        },
        body=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        http=http,
        credentials=credentials,
        clock=clock,
    )


async def ecr_get_authorization_token(
    region: str,
    *,
    http: httpx.AsyncClient | None = None,
    credentials: AwsCredentials | None = None,
    clock: Clock | None = None,
) -> EcrAuthorization:
    """A 12-hour push/pull credential for this account's private registry."""

    payload = await _ecr_call(
        region,
        "GetAuthorizationToken",
        {},
        http=http,
        credentials=credentials,
        clock=clock,
    )
    data = payload.get("authorizationData") if isinstance(payload, Mapping) else None
    if not isinstance(data, list) or not data or not isinstance(data[0], Mapping):
        raise RuntimeError("ECR returned no authorization data.")
    token = data[0].get("authorizationToken")
    if not isinstance(token, str) or not token:
        raise RuntimeError("ECR returned no authorization token.")
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("ECR returned a malformed authorization token.") from exc
    username, separator, password = decoded.partition(":")
    if not separator or not username or not password:
        raise RuntimeError("ECR returned a malformed authorization token.")
    proxy = data[0].get("proxyEndpoint")
    registry_host = urlsplit(proxy).netloc if isinstance(proxy, str) else ""
    return EcrAuthorization(
        username=username,
        password=password,
        registry_host=registry_host,
        expires_at=data[0].get("expiresAt"),
    )


async def ecr_create_repository(
    region: str,
    name: str,
    *,
    http: httpx.AsyncClient | None = None,
    credentials: AwsCredentials | None = None,
    clock: Clock | None = None,
) -> bool:
    """Create one private repository; True if created, False if it existed.

    Tags are mutable because releases pin digests, never tags. Basic scan on
    push is on. No resource tags are sent (that would need ecr:TagResource).
    """

    if not _ECR_REPOSITORY_NAME.fullmatch(name) or len(name) > 256:
        raise ValueError(f"{name!r} is not a valid ECR repository name.")
    try:
        await _ecr_call(
            region,
            "CreateRepository",
            {
                "repositoryName": name,
                "imageTagMutability": "MUTABLE",
                "imageScanningConfiguration": {"scanOnPush": True},
            },
            http=http,
            credentials=credentials,
            clock=clock,
        )
    except AwsApiError as exc:
        if exc.code == "RepositoryAlreadyExistsException":
            return False
        raise
    return True


# ------------------------------------------------------------ EKS


def _eks_associations_url(region: str, cluster: str, association_id: str = "") -> str:
    url = (
        f"https://eks.{region}.amazonaws.com/clusters/"
        f"{quote(cluster, safe='')}/pod-identity-associations"
    )
    return f"{url}/{quote(association_id, safe='')}" if association_id else url


async def eks_list_pod_identity_associations(
    region: str,
    cluster: str,
    namespace: str,
    service_account: str | None = None,
    *,
    http: httpx.AsyncClient | None = None,
    credentials: AwsCredentials | None = None,
    clock: Clock | None = None,
) -> list[dict[str, Any]]:
    """Every association summary for the namespace (and ServiceAccount).

    Summaries carry no ``roleArn``; describe an association to read it.
    """

    results: list[dict[str, Any]] = []
    next_token = ""
    async with client_scope(http) as client:
        creds = credentials or await pod_identity_credentials(client)
        while True:
            params = {"namespace": namespace, "maxResults": "100"}
            if service_account:
                params["serviceAccount"] = service_account
            if next_token:
                params["nextToken"] = next_token
            payload = await _signed_call(
                operation="eks:ListPodIdentityAssociations",
                service="eks",
                region=region,
                method="GET",
                url=_eks_associations_url(region, cluster),
                params=params,
                http=client,
                credentials=creds,
                clock=clock,
            )
            page = payload.get("associations") if isinstance(payload, Mapping) else None
            if not isinstance(page, list):
                raise RuntimeError("EKS returned an invalid Pod Identity association list.")
            results.extend(dict(item) for item in page if isinstance(item, Mapping))
            token = payload.get("nextToken")
            if not isinstance(token, str) or not token:
                return results
            next_token = token


def _association(payload: object) -> dict[str, Any]:
    association = payload.get("association") if isinstance(payload, Mapping) else None
    if not isinstance(association, Mapping):
        raise RuntimeError("EKS returned an invalid Pod Identity association.")
    return dict(association)


async def eks_describe_pod_identity_association(
    region: str,
    cluster: str,
    association_id: str,
    *,
    http: httpx.AsyncClient | None = None,
    credentials: AwsCredentials | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    payload = await _signed_call(
        operation="eks:DescribePodIdentityAssociation",
        service="eks",
        region=region,
        method="GET",
        url=_eks_associations_url(region, cluster, association_id),
        http=http,
        credentials=credentials,
        clock=clock,
    )
    return _association(payload)


async def eks_create_pod_identity_association(
    region: str,
    cluster: str,
    namespace: str,
    service_account: str,
    role_arn: str,
    *,
    http: httpx.AsyncClient | None = None,
    credentials: AwsCredentials | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Associate one (namespace, ServiceAccount) with one IAM role.

    Session tags stay on (the default): the backup role's S3 policy keys on
    ``aws:PrincipalTag/kubernetes-namespace``. No target role, session
    policy or workload identity template is sent.
    """

    body = json.dumps(
        {"namespace": namespace, "serviceAccount": service_account, "roleArn": role_arn},
        separators=(",", ":"),
    ).encode("utf-8")
    payload = await _signed_call(
        operation="eks:CreatePodIdentityAssociation",
        service="eks",
        region=region,
        method="POST",
        url=_eks_associations_url(region, cluster),
        headers={"Content-Type": "application/json"},
        body=body,
        http=http,
        credentials=credentials,
        clock=clock,
    )
    return _association(payload)


async def eks_delete_pod_identity_association(
    region: str,
    cluster: str,
    association_id: str,
    *,
    http: httpx.AsyncClient | None = None,
    credentials: AwsCredentials | None = None,
    clock: Clock | None = None,
) -> bool:
    """Delete one association; True if deleted, False if it was already gone."""

    try:
        await _signed_call(
            operation="eks:DeletePodIdentityAssociation",
            service="eks",
            region=region,
            method="DELETE",
            url=_eks_associations_url(region, cluster, association_id),
            http=http,
            credentials=credentials,
            clock=clock,
        )
    except AwsApiError as exc:
        if exc.code == "ResourceNotFoundException":
            return False
        raise
    return True

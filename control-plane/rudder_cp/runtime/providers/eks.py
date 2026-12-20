"""EKS: Amazon Elastic Kubernetes Service.

Status: **Implemented (contract-tested), not Verified.** Every AWS call is
tested against mocked HTTP only; no paid EKS session has run this code.

The control plane runs inside the cluster with its mounted ServiceAccount.
Source builds go to the in-cluster rootless BuildKit over mTLS and push to
ECR with a short-lived ``GetAuthorizationToken`` credential; releases pin an
immutable ECR digest. Customer Pods schedule on the ``workloads`` node group
(or the tainted ``platform`` group, with its toleration). PostgreSQL backs up
to S3 through EKS Pod Identity: the private broker associates each
environment's CNPG ServiceAccount with the shared backup role, and the role's
S3 policy is scoped per namespace by the ``kubernetes-namespace`` session tag.

Module contract (``rudder_cp.runtime.providers``): ``EksProvider``,
``validate_settings(settings)`` and ``broker_from_environment()``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Any, ClassVar

import httpx

from rudder_cp.config import KubernetesTarget, Settings
from rudder_cp.runtime.backup_identity import HttpBackupIdentityBroker
from rudder_cp.runtime.models import dns_label
from rudder_cp.runtime.providers import aws_api
from rudder_cp.runtime.providers.base import (
    BackupIdentityBinder,
    BackupObjectStore,
    CloudProvider,
    EgressRule,
    ImageBuilder,
    RegistryCredentials,
    WorkloadPlacement,
    validate_buildkit_mtls,
    validate_managed_cluster,
)

IMAGE_REFERENCE_MESSAGE = "EKS releases require an ECR immutable digest reference."

# The EKS Pod Identity agent's link-local address. CNPG Pods fetch their
# backup role session from it over plain HTTP on port 80.
POD_IDENTITY_AGENT_CIDR = "169.254.170.23/32"

# Customer Pods tolerate the platform taint only when they are told to share
# the platform node group (the GKE-style topology).
PLATFORM_TOLERATION: dict[str, str] = {
    "key": "rudder.pool",
    "operator": "Equal",
    "value": "platform",
    "effect": "NoSchedule",
}

# The broker's own environment (infra/aws/kubernetes/backup-identity-broker.yaml).
# backup_broker.py reads RUDDER_KUBERNETES_TARGET to select this module.
BROKER_REGION_ENV = "RUDDER_AWS_REGION"
BROKER_CLUSTER_ENV = "RUDDER_AWS_EKS_CLUSTER_NAME"
BROKER_ROLE_ARN_ENV = "RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN"
BROKER_ENVIRONMENT: tuple[str, ...] = (
    "RUDDER_KUBERNETES_TARGET",
    BROKER_REGION_ENV,
    BROKER_CLUSTER_ENV,
    BROKER_ROLE_ARN_ENV,
)

_SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_ECR_HOST = re.compile(r"^(?P<account>\d{12})\.dkr\.ecr\.(?P<region>[a-z0-9-]+)\.amazonaws\.com$")
_ECR_PATH = re.compile(r"^[a-z0-9._/-]+$")
_S3_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_ROLE_ARN = re.compile(r"^arn:aws(?:-[a-z]+)*:iam::\d{12}:role/[A-Za-z0-9+=,.@_/-]+$")
_CLUSTER_NAME = re.compile(r"^[0-9A-Za-z][A-Za-z0-9_-]{0,99}$")


def _ecr_registry_pattern(region: str) -> re.Pattern[str]:
    return re.compile(rf"^\d{{12}}\.dkr\.ecr\.{re.escape(region)}\.amazonaws\.com/[a-z0-9._/-]+$")


def validate_eks_image(image: str, *, registry: str, region: str) -> str:
    """Accept only ``<registry>/<repo>@sha256:<64 hex>`` in this account's ECR."""

    repository, separator, digest = image.partition("@")
    host, slash, path = repository.partition("/")
    match = _ECR_HOST.fullmatch(host)
    if (
        not separator
        or not _SHA256_DIGEST.fullmatch(digest)
        or match is None
        or match.group("region") != region
        or not slash
        or not _ECR_PATH.fullmatch(path)
        or not repository.startswith(registry.rstrip("/") + "/")
    ):
        raise ValueError(IMAGE_REFERENCE_MESSAGE)
    return image


def s3_backup_store(*, bucket: str, region: str) -> BackupObjectStore:
    """S3 through EKS Pod Identity; never a key.

    ``inheritFromIAMRole`` makes CNPG pass no AWS credentials to barman-cloud,
    so boto3's default chain reaches its container credential provider, which
    reads the ``AWS_CONTAINER_CREDENTIALS_FULL_URI`` and
    ``AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE`` that EKS injects into every Pod
    of an associated ServiceAccount (botocore >= 1.34.41). No ServiceAccount
    annotation is needed. The IRSA fallback, should the CNPG image's botocore
    be too old, is ``service_account_annotations={"eks.amazonaws.com/role-arn":
    <backup role>}`` plus an OIDC provider and trust policy; the renderer
    needs no change for it.
    """

    return BackupObjectStore(
        display_name="S3",
        destination_root=f"s3://{bucket}",
        barman_credentials={"s3Credentials": {"inheritFromIAMRole": True}},
        # Both names: the AWS SDKs agree on AWS_REGION, while older botocore
        # releases read only AWS_DEFAULT_REGION.
        cluster_env={"AWS_REGION": region, "AWS_DEFAULT_REGION": region},
        egress=(
            # The VPC CNI policy agent may see the Service or the Pod address
            # of CoreDNS; keep DNS to its ports only.
            EgressRule(cidr=None, ports=(("TCP", 53), ("UDP", 53))),
            EgressRule(cidr=POD_IDENTITY_AGENT_CIDR, ports=(("TCP", 80),)),
            # S3 has no stable CIDR that NetworkPolicy can name.
            EgressRule(cidr=None, ports=(("TCP", 443),)),
        ),
        requires_identity_binding=True,
    )


def validate_settings(settings: Settings) -> None:
    """The EKS settings rules, one clear message each."""

    validate_managed_cluster(
        settings,
        "eks",
        registry_description="an ECR registry hostname",
        identity_backup_description="the S3 Pod Identity backup integration",
    )
    validate_buildkit_mtls(settings, "eks")
    region = settings.aws_region
    if not region:
        raise ValueError("RUDDER_KUBERNETES_TARGET=eks requires RUDDER_AWS_REGION.")
    if not aws_api.is_aws_region(region):
        raise ValueError(f"RUDDER_AWS_REGION={region} is not an AWS region name.")
    if not _ecr_registry_pattern(region).fullmatch(settings.registry):
        raise ValueError(
            "RUDDER_KUBERNETES_TARGET=eks requires RUDDER_REGISTRY to be an ECR "
            "repository prefix in RUDDER_AWS_REGION, such as "
            f"123456789012.dkr.ecr.{region}.amazonaws.com/rudder."
        )
    bucket = settings.kubernetes_backup_aws_s3_bucket
    if bucket and (not _S3_BUCKET.fullmatch(bucket) or ".." in bucket):
        raise ValueError("RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET is not a valid S3 bucket name.")
    if settings.kubernetes_backup_aws_identity_ready and not bucket:
        raise ValueError(
            "EKS S3 backups require RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET before the "
            "identity-ready flag can be enabled."
        )
    if (
        settings.kubernetes_backup_aws_identity_ready
        and not settings.kubernetes_backup_identity_broker_url
    ):
        raise ValueError(
            "EKS S3 backups require RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL "
            "before the identity-ready flag can be enabled."
        )


class EksProvider(CloudProvider):
    name: ClassVar[KubernetesTarget] = "eks"
    display_name: ClassVar[str] = "EKS"
    image_builder: ClassVar[ImageBuilder] = "buildkit"
    requires_immutable_digest: ClassVar[bool] = True
    registry_insecure: ClassVar[bool] = False

    def __init__(self, settings: Settings, *, http: httpx.AsyncClient | None = None) -> None:
        super().__init__(settings)
        self._http = http

    def workload_placement(self) -> WorkloadPlacement:
        pool = self.settings.kubernetes_workload_pool
        return WorkloadPlacement(
            node_selector={"rudder.pool": pool},
            tolerations=(dict(PLATFORM_TOLERATION),) if pool == "platform" else (),
        )

    def certificate_issuer(self) -> str:
        return self.settings.kubernetes_certificate_issuer

    def validate_image_reference(self, image: str) -> str:
        return validate_eks_image(
            image, registry=self.settings.registry, region=self.settings.aws_region
        )

    def _registry_host(self) -> str:
        return self.settings.registry.split("/", 1)[0]

    async def ensure_image_repository(self, repository: str) -> None:
        host, _slash, name = repository.partition("/")
        if host != self._registry_host() or not repository.startswith(
            self.settings.registry.rstrip("/") + "/"
        ):
            raise ValueError(f"{repository} is outside RUDDER_REGISTRY.")
        await aws_api.ecr_create_repository(self.settings.aws_region, name, http=self._http)

    async def registry_credentials(self) -> RegistryCredentials | None:
        authorization = await aws_api.ecr_get_authorization_token(
            self.settings.aws_region, http=self._http
        )
        host = self._registry_host()
        if authorization.registry_host and authorization.registry_host != host:
            # The token is only valid for the caller's own account registry.
            raise RuntimeError(
                f"ECR issued a token for {authorization.registry_host}, "
                f"not for RUDDER_REGISTRY host {host}."
            )
        return RegistryCredentials(
            registry_host=host,
            username=authorization.username,
            password=authorization.password,
        )

    def backup_store(self) -> BackupObjectStore | None:
        settings = self.settings
        # Merely knowing a bucket must never expose a non-functional backup:
        # the platform marks the Pod Identity path ready only after proving it.
        if not settings.kubernetes_aws_backup_ready:
            return None
        return s3_backup_store(
            bucket=settings.kubernetes_backup_aws_s3_bucket, region=settings.aws_region
        )

    def backup_identity_binder(self) -> BackupIdentityBinder | None:
        if not self.settings.kubernetes_aws_backup_ready:
            return None
        return HttpBackupIdentityBroker(
            base_url=self.settings.kubernetes_backup_identity_broker_url,
        )

    def accounting_node_hostname(self) -> str | None:
        # EKS places Pods itself; instances anchor to an accounting-only node.
        return "eks-runtime"


# ------------------------------------------------------------ the broker


def _check_binding_request(namespace: str, service_account_name: str | None) -> None:
    if not namespace.startswith("rudder-") or dns_label(namespace) != namespace:
        raise ValueError("backup identity requires a Rudder environment namespace")
    if service_account_name is not None and dns_label(service_account_name) != (
        service_account_name
    ):
        raise ValueError("backup identity requires a generated PostgreSQL ServiceAccount")


class EksBackupIdentityBroker:
    """Broker-side writer of per-environment EKS Pod Identity associations.

    It holds ``eks:CreatePodIdentityAssociation``,
    ``eks:ListPodIdentityAssociations``, ``eks:DescribePodIdentityAssociation``
    and ``eks:DeletePodIdentityAssociation`` on one cluster, and
    ``iam:PassRole`` on the backup role only. It never overwrites an
    association that points at another role.
    """

    def __init__(
        self,
        *,
        region: str,
        cluster_name: str,
        backup_role_arn: str,
        http: httpx.AsyncClient | None = None,
        clock: aws_api.Clock | None = None,
    ) -> None:
        self.region = region
        self.cluster_name = cluster_name
        self.backup_role_arn = backup_role_arn
        self.http = http
        self.clock = clock

    async def _associations(
        self,
        client: httpx.AsyncClient,
        credentials: aws_api.AwsCredentials,
        namespace: str,
        service_account_name: str | None,
    ) -> list[dict[str, Any]]:
        """Full descriptions of the matching associations (summaries lack roleArn)."""

        summaries = await aws_api.eks_list_pod_identity_associations(
            self.region,
            self.cluster_name,
            namespace,
            service_account_name,
            http=client,
            credentials=credentials,
            clock=self.clock,
        )
        described: list[dict[str, Any]] = []
        for summary in summaries:
            if summary.get("namespace") != namespace or (
                service_account_name is not None
                and summary.get("serviceAccount") != service_account_name
            ):
                continue
            association_id = summary.get("associationId")
            if not isinstance(association_id, str) or not association_id:
                raise RuntimeError("EKS listed a Pod Identity association without an ID.")
            described.append(
                await aws_api.eks_describe_pod_identity_association(
                    self.region,
                    self.cluster_name,
                    association_id,
                    http=client,
                    credentials=credentials,
                    clock=self.clock,
                )
            )
        return described

    def _is_ours(self, association: Mapping[str, Any]) -> bool:
        # A target role would chain to another role, and disabled session
        # tags would bypass the per-namespace S3 scope: neither is ours.
        return (
            association.get("roleArn") == self.backup_role_arn
            and not association.get("targetRoleArn")
            and not association.get("disableSessionTags")
        )

    def _require_ours(self, associations: list[dict[str, Any]], namespace: str, sa: str) -> None:
        for association in associations:
            if not self._is_ours(association):
                raise RuntimeError(
                    f"ServiceAccount {namespace}/{sa} already has an EKS Pod Identity "
                    "association with a different IAM role; refusing to overwrite it."
                )

    async def ensure_cnpg_binding(self, *, namespace: str, service_account_name: str) -> None:
        """Associate exactly one environment's CNPG ServiceAccount with the backup role.

        Idempotent: an existing association with the backup role succeeds. A
        conflicting association fails closed. A concurrent create by the other
        broker replica (``ResourceInUseException``) is re-checked, not trusted.
        """

        _check_binding_request(namespace, service_account_name)
        async with aws_api.client_scope(self.http) as client:
            credentials = await aws_api.pod_identity_credentials(client)
            existing = await self._associations(
                client, credentials, namespace, service_account_name
            )
            if existing:
                self._require_ours(existing, namespace, service_account_name)
                return
            try:
                await aws_api.eks_create_pod_identity_association(
                    self.region,
                    self.cluster_name,
                    namespace,
                    service_account_name,
                    self.backup_role_arn,
                    http=client,
                    credentials=credentials,
                    clock=self.clock,
                )
            except aws_api.AwsApiError as exc:
                if exc.code != "ResourceInUseException":
                    raise
                raced = await self._associations(
                    client, credentials, namespace, service_account_name
                )
                if not raced:
                    raise
                self._require_ours(raced, namespace, service_account_name)

    async def remove_cnpg_bindings(
        self, *, namespace: str, service_account_name: str | None = None
    ) -> int:
        """Delete this broker's backup-role associations in one environment.

        Meant for environment deletion, so associations do not pile up toward
        the per-cluster quota. Only associations with the backup role are
        deleted; anything else in the namespace is left alone. Returns the
        number deleted.

        Not wired yet: the broker app has no delete route and environment
        deletion does not call the broker. Both live outside this module
        (``backup_broker.py``, ``HttpBackupIdentityBroker`` and the runtime's
        namespace deletion) and are a follow-up.
        """

        _check_binding_request(namespace, service_account_name)
        deleted = 0
        async with aws_api.client_scope(self.http) as client:
            credentials = await aws_api.pod_identity_credentials(client)
            for association in await self._associations(
                client, credentials, namespace, service_account_name
            ):
                if association.get("roleArn") != self.backup_role_arn:
                    continue
                if await aws_api.eks_delete_pod_identity_association(
                    self.region,
                    self.cluster_name,
                    str(association["associationId"]),
                    http=client,
                    credentials=credentials,
                    clock=self.clock,
                ):
                    deleted += 1
        return deleted


def broker_from_environment(
    environ: Mapping[str, str] | None = None,
) -> EksBackupIdentityBroker:
    """The EKS backup identity broker, configured from its own environment."""

    env = os.environ if environ is None else environ
    region = env.get(BROKER_REGION_ENV, "")
    cluster = env.get(BROKER_CLUSTER_ENV, "")
    role_arn = env.get(BROKER_ROLE_ARN_ENV, "")
    missing = [
        name
        for name, value in (
            (BROKER_REGION_ENV, region),
            (BROKER_CLUSTER_ENV, cluster),
            (BROKER_ROLE_ARN_ENV, role_arn),
        )
        if not value
    ]
    if missing:
        raise ValueError("EKS backup identity broker requires " + ", ".join(missing) + ".")
    if not aws_api.is_aws_region(region):
        raise ValueError(f"{BROKER_REGION_ENV}={region} is not an AWS region name.")
    if not _CLUSTER_NAME.fullmatch(cluster):
        raise ValueError(f"{BROKER_CLUSTER_ENV} is not an EKS cluster name.")
    if not _ROLE_ARN.fullmatch(role_arn):
        raise ValueError(f"{BROKER_ROLE_ARN_ENV} is not an IAM role ARN.")
    return EksBackupIdentityBroker(region=region, cluster_name=cluster, backup_role_arn=role_arn)

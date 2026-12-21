"""Settings. Every knob is an env var prefixed RUDDER_ (see .env.example)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Shipped placeholders. A public install that still carries one of these is
# using a credential that is printed in this repository.
_DEFAULT_AGENT_SHARED_SECRET = "secret"
_DEFAULT_ADMIN_PASSWORD = "change-me"

# Credential env var -> values that are unsafe on a public deployment. Values
# are compared after stripping whitespace, so an all-space value counts as
# empty. This is the single source of truth for both the startup guard
# (Settings.unsafe_default_secrets) and the read-only GKE preflight check of
# the Secret Manager payload (control-plane/scripts/check_runtime_secret.py).
UNSAFE_SECRET_VALUES: dict[str, frozenset[str]] = {
    "RUDDER_AGENT_SHARED_SECRET": frozenset({"", _DEFAULT_AGENT_SHARED_SECRET}),
    "RUDDER_ADMIN_PASSWORD": frozenset({"", _DEFAULT_ADMIN_PASSWORD}),
    "RUDDER_JWT_SECRET": frozenset({""}),
}


def is_unsafe_secret_value(name: str, value: str) -> bool:
    """Whether ``value`` is empty or a shipped placeholder for env var ``name``."""
    return value.strip() in UNSAFE_SECRET_VALUES[name]


# One control plane drives exactly one Kubernetes target. ``kind`` is local;
# every other target is a managed cloud cluster and therefore public. The
# behaviour of each target lives in ``rudder_cp.runtime.providers``.
KubernetesTarget = Literal["kind", "gke", "eks", "aks"]
MANAGED_KUBERNETES_TARGETS: frozenset[str] = frozenset({"gke", "eks", "aks"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RUDDER_",
        env_file=".env",
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://rudder:rudder@localhost:5432/rudder"

    @property
    def sqlalchemy_database_url(self) -> str:
        """Return a SQLAlchemy-compatible URL for a database provider URI.

        CloudNativePG writes a standard ``postgresql://`` URI into its managed
        application Secret.  SQLAlchemy needs an explicit driver name, while
        SQLite URLs and already-explicit PostgreSQL URLs must remain unchanged.
        """

        if self.database_url.startswith("postgresql://"):
            return "postgresql+psycopg://" + self.database_url.removeprefix("postgresql://")
        if self.database_url.startswith("postgres://"):
            return "postgresql+psycopg://" + self.database_url.removeprefix("postgres://")
        return self.database_url

    # D13 — MultiFernet over a comma-separated list, first key encrypts.
    secret_keys: str = ""
    jwt_secret: str = ""
    jwt_ttl_seconds: int = 60 * 60 * 12

    # Phase 1 step 3: one user, seeded on first boot. No signup.
    admin_email: str = "you@example.com"
    admin_password: str = _DEFAULT_ADMIN_PASSWORD

    # D2 — one token for the whole install, no per-repo model in Phase 1.
    github_token: str = ""
    github_webhook_secret: str = ""
    github_app_id: str = ""
    github_app_slug: str = ""
    github_app_private_key: str = ""
    github_app_private_key_file: str = ""
    github_oauth_client_id: str = ""
    github_oauth_client_secret: str = ""
    github_oauth_redirect_uri: str = ""
    # The OAuth callback is served by the API, but a successful browser login
    # must return to the Next.js UI rather than the API's intentionally empty
    # root route.
    web_url: str = "http://localhost:3000"
    # Full PR environments are intentionally capped: each owns its own data
    # volumes and can consume real cluster capacity.
    github_pr_environment_limit: int = 10

    # Phase 8: absence disables only non-deterministic failure diagnosis.
    openai_api_key: str = Field(default="", validation_alias="OPENAI_API_KEY")
    # Optional read-only operator assistant. Its absence leaves the endpoint
    # available but explicitly model-disabled.
    assistant_model: str = "gpt-4.1-mini"
    advisor_repository_root: str = ""

    @property
    def resolved_github_app_private_key(self) -> str:
        """Use a mounted PEM when configured, otherwise use the env value.

        A file path keeps a multiline GitHub App private key out of `.env` and
        lets a local install mount or rotate the key without changing the app
        configuration itself.
        """
        if self.github_app_private_key_file:
            return Path(self.github_app_private_key_file).read_text(encoding="utf-8")
        return self.github_app_private_key

    @property
    def github_app_configured(self) -> bool:
        try:
            return bool(
                self.github_app_id and self.github_app_slug and self.resolved_github_app_private_key
            )
        except OSError:
            # A missing local PEM must make the integration unavailable, not
            # turn the import dialog into a 500 response.
            return False

    # D8 — ACME cannot do HTTP-01 against localhost.
    tls_mode: Literal["off", "acme"] = "off"
    base_domain: str = "localhost"
    acme_email: str = ""

    registry: str = "localhost:5000"
    buildkit_addr: str = "tcp://registry:1234"
    # Client certificate for an in-cluster BuildKit that requires mTLS (the
    # portable EKS/AKS builder). All three files must be set to enable TLS;
    # the server name is optional and overrides the address host for SNI.
    buildkit_tls_ca_file: str = ""
    buildkit_tls_cert_file: str = ""
    buildkit_tls_key_file: str = ""
    buildkit_tls_server_name: str = ""
    docker_network: str = "rudder"
    # Phase 2: fast enough to meet the 60-second replacement target while
    # leaving time for heartbeat confirmation and idempotent cleanup.
    reconciler_interval_seconds: float = Field(default=10, gt=0, allow_inf_nan=False)
    # A node agent heartbeats every 5 seconds. One whose last heartbeat is
    # older than this is marked unreachable by the reconciler and reported as
    # stale by GET /nodes, never as healthy.
    node_heartbeat_stale_seconds: int = Field(default=30, ge=5)

    # GKE never reaches the local Compose BuildKit service.  Its control plane
    # uploads a checked-out source archive to this private bucket and starts a
    # Cloud Build with the dedicated publisher identity instead.
    gcp_project_id: str = ""
    gcp_region: str = ""
    gcp_build_source_bucket: str = ""
    gcp_build_logs_bucket: str = ""
    gcp_build_service_account: str = ""

    @property
    def gke_cloud_build_configured(self) -> bool:
        return bool(
            self.gcp_project_id
            and self.gcp_region
            and self.gcp_build_source_bucket
            and self.gcp_build_logs_bucket
            and self.gcp_build_service_account
        )

    @property
    def buildkit_tls_configured(self) -> bool:
        return bool(
            self.buildkit_tls_ca_file and self.buildkit_tls_cert_file and self.buildkit_tls_key_file
        )

    # EKS: Implemented (contract-tested), not Verified on a real AWS account.
    # The region selects the ECR endpoint and is passed to CNPG as AWS_REGION.
    aws_region: str = ""
    # Phase 3 — the control plane keeps its deployment model while swapping
    # the execution backend from a Docker agent to Kubernetes.
    runtime: Literal["docker", "kubernetes"] = "docker"
    # ``kind`` is an explicitly local developer target. ``gke``, ``eks`` and
    # ``aks`` mean the control plane is running inside a managed cluster and
    # must use its mounted ServiceAccount token rather than an operator's
    # kubeconfig. ``eks`` and ``aks`` are Implemented (contract-tested), not
    # Verified: no paid AWS or Azure session has proven them yet.
    kubernetes_target: KubernetesTarget = "kind"
    kubernetes_kubeconfig: str = ""
    kubernetes_namespace_prefix: str = "rudder"
    kubernetes_ingress_class: str = "nginx"
    # The initial GKE topology has a tainted shared platform pool for both
    # Rudder's control-plane and customer workloads.  Keep this explicit so a
    # later dedicated workload-pool migration is deliberate and reviewable.
    kubernetes_workload_pool: str = "platform"
    # GKE's exact private control-plane endpoint CIDR. The platform bootstrap
    # injects this into the runtime for CNPG's required API reconciliation.
    kubernetes_api_server_endpoint_cidr: str = ""
    # GKE exposes its private API on 443; local Kind translates the Service to
    # the control-plane container's discovered API port.
    kubernetes_api_server_endpoint_port: int = Field(default=443, ge=1, le=65535)
    # GKE public routes are HTTPS-only. The issuer is installed and owned by
    # the platform bootstrap, while each release receives its own stable
    # certificate Secret through cert-manager.
    kubernetes_certificate_issuer: str = ""
    # Kept separate from ``base_domain`` so a local Kind ingress can use
    # ``localhost`` while a production control plane serves its own UI/API
    # from a different public domain.
    kubernetes_local_domain: str = "localhost"
    kubernetes_public_domain: str = ""
    kubernetes_readiness_timeout_seconds: int = 180
    # Superseded Kubernetes releases are stopped (scaled to zero) as soon as a
    # newer release is live, and kept as rollback targets. This many stopped
    # releases are kept per service; older ones are pruned (their objects and
    # deployment-pinned URL removed) and can no longer be restored.
    kubernetes_release_retention: int = Field(default=5, ge=1, le=50)
    # Environment deletion is complete only after Kubernetes confirms the
    # namespace is gone. Keep the confirmation bounded so failed finalizers
    # leave catalog state available for an explicit retry.
    kubernetes_namespace_deletion_timeout_seconds: float = Field(
        default=60, gt=0, allow_inf_nan=False
    )
    kubernetes_namespace_deletion_poll_seconds: float = Field(
        default=1, gt=0, allow_inf_nan=False
    )
    # The UI must not imply that a stateful data operation works until the
    # execution cluster has the corresponding operator installed.
    kubernetes_postgres_operator: Literal["off", "cloudnativepg"] = "off"

    # A physical PostgreSQL backup is only exposed when an explicit target is
    # configured. Kind development uses the S3-compatible MinIO path below;
    # GKE uses native GCS Workload Identity and must never receive a key.
    kubernetes_backup_s3_endpoint: str = ""
    kubernetes_backup_s3_bucket: str = ""
    kubernetes_backup_s3_access_key: str = ""
    kubernetes_backup_s3_secret_key: str = ""
    kubernetes_backup_s3_region: str = "us-east-1"
    # CloudNativePG's ScheduledBackup format includes seconds. This is used
    # only after a verified object-store backup target is enabled.
    kubernetes_backup_schedule: str = "0 0 2 * * *"
    kubernetes_backup_gcs_bucket: str = ""
    kubernetes_backup_gcp_service_account: str = ""
    # Private ClusterIP endpoint of the separately-authorised backup identity
    # broker. The control plane deliberately has no IAM policy-write role.
    kubernetes_backup_identity_broker_url: str = ""
    # This is deliberately opt-in. It is set only after the private platform
    # backup-identity broker is live and verified; that broker creates and
    # verifies the exact per-environment CNPG binding during reconciliation.
    # Merely knowing a bucket and GSA must never expose a non-functional UI.
    kubernetes_backup_gcs_identity_ready: bool = False
    # EKS backups: S3 through EKS Pod Identity, never a static key. The
    # identity-ready flag has the same opt-in meaning as the GCS one above.
    kubernetes_backup_aws_s3_bucket: str = ""
    kubernetes_backup_aws_identity_ready: bool = False
    # AKS backups: Azure Blob through Microsoft Entra Workload ID. The client
    # ID is the backup user-assigned managed identity's, used as the CNPG
    # ServiceAccount annotation.
    kubernetes_backup_azure_storage_account: str = ""
    kubernetes_backup_azure_container: str = ""
    kubernetes_backup_azure_client_id: str = ""
    kubernetes_backup_azure_identity_ready: bool = False

    @property
    def kubernetes_backup_configured(self) -> bool:
        return (
            self.kubernetes_s3_backup_configured
            or self.kubernetes_gcs_backup_ready
            or self.kubernetes_aws_backup_ready
            or self.kubernetes_azure_backup_ready
        )

    @property
    def kubernetes_aws_backup_ready(self) -> bool:
        return bool(
            self.kubernetes_backup_aws_s3_bucket
            and self.kubernetes_backup_aws_identity_ready
            and self.kubernetes_backup_identity_broker_url
        )

    @property
    def kubernetes_azure_backup_ready(self) -> bool:
        return bool(
            self.kubernetes_backup_azure_storage_account
            and self.kubernetes_backup_azure_container
            and self.kubernetes_backup_azure_client_id
            and self.kubernetes_backup_azure_identity_ready
            and self.kubernetes_backup_identity_broker_url
        )

    @property
    def kubernetes_s3_backup_configured(self) -> bool:
        return bool(
            self.kubernetes_backup_s3_endpoint
            and self.kubernetes_backup_s3_bucket
            and self.kubernetes_backup_s3_access_key
            and self.kubernetes_backup_s3_secret_key
        )

    @property
    def kubernetes_gcs_backup_configured(self) -> bool:
        return bool(
            self.kubernetes_backup_gcs_bucket and self.kubernetes_backup_gcp_service_account
        )

    @property
    def kubernetes_gcs_backup_ready(self) -> bool:
        return (
            self.kubernetes_gcs_backup_configured
            and self.kubernetes_backup_gcs_identity_ready
            and bool(self.kubernetes_backup_identity_broker_url)
        )

    @model_validator(mode="after")
    def validate_kubernetes_target(self) -> Settings:
        """Reject settings that belong to another target, then apply the
        selected provider's own rules (``rudder_cp.runtime.providers``)."""

        target = self.kubernetes_target
        if target != "gke" and (
            self.kubernetes_backup_gcs_bucket
            or self.kubernetes_backup_gcp_service_account
            or self.kubernetes_backup_gcs_identity_ready
        ):
            raise ValueError(
                "Native GCS Workload Identity backups require RUDDER_KUBERNETES_TARGET=gke."
            )
        if target == "kind" and self.kubernetes_backup_identity_broker_url:
            # The broker binds a cloud identity; Kind has none to bind.
            raise ValueError(
                "Native GCS Workload Identity backups require RUDDER_KUBERNETES_TARGET=gke."
            )
        if target != "eks" and (
            self.aws_region
            or self.kubernetes_backup_aws_s3_bucket
            or self.kubernetes_backup_aws_identity_ready
        ):
            raise ValueError("AWS settings require RUDDER_KUBERNETES_TARGET=eks.")
        if target != "aks" and (
            self.kubernetes_backup_azure_storage_account
            or self.kubernetes_backup_azure_container
            or self.kubernetes_backup_azure_client_id
            or self.kubernetes_backup_azure_identity_ready
        ):
            raise ValueError("Azure settings require RUDDER_KUBERNETES_TARGET=aks.")
        # Imported lazily: the providers import this module.
        from rudder_cp.runtime.providers import validate_target_settings

        validate_target_settings(self)
        return self

    # D3(b) — the control plane never touches Docker directly, it calls the agent.
    agent_url: str = "http://agent:9000"
    agent_shared_secret: str = _DEFAULT_AGENT_SHARED_SECRET

    traefik_dynamic_dir: str = "/traefik/dynamic"
    # Host port Traefik's plain-HTTP entrypoint is published on for the Docker
    # runtime. docker-compose.dev.yml publishes Traefik with this same variable
    # (`${RUDDER_TRAEFIK_HTTP_PORT:-8082}:80`) and passes it to the control
    # plane, so the default mirrors the Compose default. Public URLs that Rudder
    # writes (PR comments) append it unless it is 80.
    traefik_http_port: int = Field(default=8082, ge=1, le=65535)
    build_log_dir: str = "/var/log/rudder/builds"
    runtime_log_dir: str = "/var/log/rudder/runtime"

    # D12 — health check parameters.
    health_timeout_seconds: int = 60
    health_interval_seconds: int = 2
    health_start_grace_seconds: int = 5
    health_successes_required: int = 1

    # D10 — drain window before the old container is stopped. On Kubernetes,
    # how long a replaced release keeps running after the stable Ingress moves
    # off it, so the ingress controller can apply the change first.
    drain_seconds: int = 10

    @property
    def fernet_keys(self) -> list[str]:
        return [k.strip() for k in self.secret_keys.split(",") if k.strip()]

    # --- unsafe-default guard -------------------------------------------------

    @property
    def public_deployment_reasons(self) -> list[str]:
        """Why this install counts as reachable beyond the operator's machine.

        Empty means local development (Compose or Kind with their shipped
        defaults). Each entry is an existing setting that already implies a
        public install, so no new switch is needed:

        * ``RUDDER_BASE_DOMAIN`` is not ``localhost``/``*.localhost`` — every
          generated route is then a real DNS name. This alone covers both public
          paths: ACME cannot issue for localhost (D8), and the GKE validator
          above forces ``base_domain`` to equal a non-localhost public domain.
        * ``RUDDER_TLS_MODE=acme`` and a managed ``RUDDER_KUBERNETES_TARGET``
          (``gke``, ``eks`` or ``aks``) are the explicit public opt-ins. They
          are listed too so the guard does not silently depend on the domain
          rule or the provider validators staying as they are today.
        """
        reasons: list[str] = []
        if not _is_local_domain(self.base_domain):
            reasons.append("RUDDER_BASE_DOMAIN is not a localhost name")
        if self.tls_mode == "acme":
            reasons.append("RUDDER_TLS_MODE=acme")
        if self.kubernetes_target in MANAGED_KUBERNETES_TARGETS:
            reasons.append(f"RUDDER_KUBERNETES_TARGET={self.kubernetes_target}")
        return reasons

    @property
    def is_public_deployment(self) -> bool:
        return bool(self.public_deployment_reasons)

    @property
    def unsafe_default_secrets(self) -> list[str]:
        """Env var names whose value is empty or a shipped placeholder.

        Returns names only, never values, so callers can put the result in an
        error message or a log line without leaking a credential.
        """
        configured = {
            "RUDDER_AGENT_SHARED_SECRET": self.agent_shared_secret,
            "RUDDER_ADMIN_PASSWORD": self.admin_password,
            "RUDDER_JWT_SECRET": self.jwt_secret,
        }
        return [
            name for name in UNSAFE_SECRET_VALUES if is_unsafe_secret_value(name, configured[name])
        ]


def _is_local_domain(domain: str) -> bool:
    name = domain.strip().lower().rstrip(".")
    return name == "localhost" or name.endswith(".localhost")


@lru_cache
def get_settings() -> Settings:
    return Settings()

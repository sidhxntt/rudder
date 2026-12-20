# Cloud Provider Interface Design

**Status:** Design, approved direction. Implementation follows in separate pull
requests, tracked by
[the implementation plan](../plans/2026-12-21-cloud-provider-interface.md).

**Date:** 2026-12-21

## Goal

Let one Rudder control plane run on four Kubernetes targets: Kind (local), GKE
(the paused GCP reference), EKS (AWS) and AKS (Azure). The cloud-specific code
moves behind one narrow `CloudProvider` interface. The provider is chosen in
one place, `control-plane/rudder_cp/runtime/targets.py`. Everything above
Kubernetes stays provider-neutral and unchanged.

## Goals

1. Replace every `settings.kubernetes_target == "gke"` branch in the control
   plane with a call to the selected provider. Afterwards no module outside
   `rudder_cp/runtime/providers/` and `rudder_cp/config.py` mentions a target
   by name.
2. Extract Kind and GKE first with **zero behaviour change**. The existing
   test suite and `make verify-kind` must pass without edits.
3. Add EKS and AKS providers built from portable parts: in-cluster BuildKit,
   CloudNativePG (CNPG) barman object stores, ExternalDNS and cert-manager.
   Each provider stays small.
4. Use each cloud's native workload identity: GKE Workload Identity, EKS Pod
   Identity and Microsoft Entra Workload ID (Azure Workload Identity). No
   static cloud keys anywhere in a managed cloud.
5. Add Terraform roots for AWS and Azure that mirror `infra/gcp/terraform` in
   layout, naming, node pools, taints and deletion guards. Add a read-only
   leftovers script for each cloud.
6. Keep the documentation honest. AWS and Azure can reach **Implemented** (code
   plus contract tests). They become **Verified** only after a paid cloud
   session that the owner runs.

## Non-goals

- **Dynamic plugin loading.** There are no entry points, no `importlib` by
  name and no third-party providers. Providers are plain modules in this
  repository, chosen by a static `match` statement.
- **Changing anything above Kubernetes.** The deployment lifecycle, the
  reconciler, operations, routes, candidate and stable promotion, the
  NetworkPolicy model, the data model, the API, the web UI and the CLI all stay
  as they are.
- **Moving GKE off Cloud Build.** See [the BuildKit decision](#buildkit-decision).
- **Multi-cluster or multi-cloud fan-out from one control plane.** One control
  plane drives exactly one target.
- **Replacing the ingress controller.** ingress-nginx stays the route
  implementation on every provider. Its upstream retirement is listed under
  [Risks](#risks) and is tracked separately.
- **Hardened multi-tenancy, billing or per-tenant accounts.** These remain
  future designs, as described in [multi-cloud.md](../../multi-cloud.md).
- **Running anything in a real cloud.** No agent applies, plans with a backend
  or queries any cloud in this program. See
  [Zero-cost constraint](#zero-cost-constraint).

## Zero-cost constraint

The program is built and tested without touching a cloud account:

- Agents never run `gcloud`, `aws` or `az`, and never run `terraform plan` or
  `terraform apply` against a backend. Terraform is checked only with `fmt` and
  `validate` after `init -backend=false`.
- Provider code is tested against mocked HTTP (`httpx.MockTransport`) and fake
  Kubernetes APIs, in the same way as the existing `tests/test_gke_*` suites.
- Leftovers scripts are tested with fake `aws` and `az` executables placed
  first on `PATH`.
- Only the owner runs paid sessions. The plan's final step lists the exact
  commands. EKS bills about **$0.10 per hour for the control plane from create
  to delete, even when idle**.

## Current seam inventory

Line numbers are taken from `origin/main` at `382fc83`.

### Control plane (`control-plane/rudder_cp/`)

| # | Seam | Location | What is cloud-specific |
|---|---|---|---|
| S1 | Target selector | `config.py:136` | `kubernetes_target: Literal["kind", "gke"]`. |
| S2 | Cloud Build settings | `config.py:111-128` | `gcp_project_id`, `gcp_region`, `gcp_build_source_bucket`, `gcp_build_logs_bucket`, `gcp_build_service_account` and the `gke_cloud_build_configured` property. |
| S3 | Workload pool default | `config.py:140-143` | `kubernetes_workload_pool = "platform"`, which reflects the GKE quota topology. |
| S4 | Backup settings | `config.py:173-220` | Static S3 fields (Kind MinIO), GCS bucket, GCP service account, broker URL, the `identity_ready` flag and derived properties. |
| S5 | Target validation | `config.py:222-294` | The GKE rules: Kubernetes runtime, `platform` pool, non-localhost public domain equal to `base_domain`, certificate issuer required, Artifact Registry not a local registry, static S3 forbidden, GCS pair and broker prerequisites. It also rejects GCS fields on a non-GKE target. |
| S6 | Public-deployment guard | `config.py:331-342` | `kubernetes_target == "gke"` counts as a public install. |
| S7 | TLS issuer mapping | `runtime/targets.py:16-20` | The issuer is passed through only for GKE. |
| S8 | Backup mapping | `runtime/targets.py:28-42` | GCS bucket, GSA and project are passed through only for a ready GKE integration. |
| S9 | Workload placement | `runtime/targets.py:43-59` | GKE adds `nodeSelector rudder.pool=<pool>` and the `rudder.pool=platform:NoSchedule` toleration. Kind adds neither. |
| S10 | Backup identity broker client | `runtime/targets.py:65-72` | The broker is used only for a ready GKE integration. |
| S11 | Cluster auth | `runtime/targets.py:75-84` | GKE uses `from_in_cluster`. Kind uses `from_kubeconfig(path)`. The mechanisms themselves live at `runtime/kubernetes.py:1159-1179`. |
| S12 | Runtime backup fields | `runtime/kubernetes.py:44-49`, `:61-76` | `RuntimeSettings.backup_gcs_bucket`, `backup_gcp_service_account`, `backup_gcp_project_id` and `gcs_backup_configured`. |
| S13 | Identity binding before CNPG | `runtime/kubernetes.py:462-482` | A GCS backup requires the broker. It pre-creates the CNPG ServiceAccount, then binds it. |
| S14 | CNPG backup ServiceAccount | `runtime/kubernetes.py:1455-1478` | Hard-coded `iam.gke.io/gcp-service-account` annotation. |
| S15 | Backup egress NetworkPolicy | `runtime/kubernetes.py:1540-1615` | S3: TCP to the endpoint port. GCS: DNS, the GKE metadata proxy `169.254.169.252/32:987,988`, and TCP 443. |
| S16 | CNPG Cluster env | `runtime/kubernetes.py:1649-1654` | `GOOGLE_CLOUD_PROJECT`. |
| S17 | barman object store | `runtime/kubernetes.py:1670-1736` | S3 `s3Credentials` from a generated Secret, or GCS `googleCredentials.gkeEnvironment` plus `serviceAccountTemplate` annotation. |
| S18 | Image reference rule | `services/builder.py:66-84` | `validate_gke_image`: an Artifact Registry `*-docker.pkg.dev` digest reference. |
| S19 | Build dispatch | `services/builder.py:154-178` | GKE uses `_cloud_build` and returns `repo@digest`. Everything else uses `_buildctl` and returns `repo:sha`. |
| S20 | Cloud Build, GCS upload, metadata token | `services/builder.py:280-551` | The metadata server token (`:283-286`, `:378-390`), the GCS source upload and delete (`:393-424`), the Cloud Build create and poll (`:427-544`). |
| S21 | Registry TLS | `services/builder.py:575-578` | `registry.insecure=true` for every target except GKE. |
| S22 | Release digest enforcement | `services/deploy.py:56`, `:213-219` | Only GKE requires an immutable digest. |
| S23 | Accounting anchor | `services/deploy.py:1021-1045` | GKE uses a virtual `gke-runtime` node. Kind uses a real healthy agent node. |
| S24 | Rollback digest check | `services/rollbacks.py:31`, `:63-64` | `validate_gke_image` runs before promotion on GKE. |
| S25 | Broker-side IAM writer | `runtime/backup_identity.py:19-145` | Google IAM `getIamPolicy` and `setIamPolicy` on the backup GSA. |
| S26 | Broker app configuration | `backup_broker.py:28-69` | It reads `RUDDER_GCP_PROJECT_ID` and `RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT`. It always builds the GKE broker. |

The following code is already provider-neutral and needs no change:
`HttpBackupIdentityBroker` (`runtime/backup_identity.py:148-174`),
`_is_kubernetes_accounting_node` (`services/reconciler.py:93-99`, which keys on
`reported_state`, not on a hostname), the API-server egress rule
(`runtime/kubernetes.py:1402-1426`), and the ingress TLS rendering
(`runtime/kubernetes.py:2311-2322`, which keys on `certificate_issuer`).

### Platform and infrastructure (outside the control plane)

| # | Seam | Location |
|---|---|---|
| P1 | Control-plane Pod identity and GCP environment | `infra/kubernetes/platform/control-plane.yaml:7` (GSA annotation), `:53-58` (target `gke`, pool `platform`), `:79-98` (GCS and Cloud Build variables) |
| P2 | Broker identity and environment | `infra/kubernetes/platform/backup-identity-broker.yaml:10`, `:46-49` |
| P3 | ExternalDNS provider | `infra/kubernetes/platform/external-dns-values.yaml:6`, `:24-25` (`google`) |
| P4 | cert-manager DNS-01 solver | `infra/kubernetes/platform/cluster-issuer.yaml:16-22` (`cloudDNS`) |
| P5 | Platform bootstrap | `infra/gcp/scripts/bootstrap-platform.sh` (gcloud secret check, endpoint discovery, GSA annotations) |
| P6 | Foundation | `infra/gcp/terraform/*.tf` |
| P7 | Leftovers check | `scripts/gcp-leftovers.sh` |

The portable platform manifests are `namespace`, `rbac`, `cloudnativepg`,
`cert-manager`, `ingress-nginx`, `control-plane-database`,
`control-plane-migration` and `control-plane-ingress`. They are reused
unchanged by every cloud.

### Incidental finding

`infra/gcp/terraform/storage.tf` applies the backup lifecycle rule to
`matches_prefix = ["cnpg/"]`. CNPG writes to `gs://<bucket>/rudder/<ns>/<cluster>`
(`runtime/kubernetes.py:1724`), so the noncurrent-version expiry never matches.
This design does not change GCP Terraform. The fix belongs in a separate small
PR, and the AWS and Azure roots below use the correct `rudder/` prefix from the
start.

## Seams grouped into the interface

| Seam group | Inventory rows | Interface member |
|---|---|---|
| Cluster auth | S11 | `kubernetes_client()` |
| Workload placement | S3, S9 | `workload_placement()` |
| TLS issuer and DNS | S7, P3, P4 | `certificate_issuer()` in code; per-cloud platform overlays for ExternalDNS and cert-manager |
| Registry reference rules | S18, S22, S24 | `requires_immutable_digest`, `validate_image_reference()` |
| Registry push auth and TLS | S21 | `registry_insecure`, `registry_credentials()`, `ensure_image_repository()` |
| Image build | S2, S19, S20 | `image_builder` (`"buildkit"` or `"cloud-build"`) |
| Backup object store | S4, S8, S12, S14-S17 | `backup_store()` returning a `BackupObjectStore` descriptor |
| Backup workload identity | S10, S13, S25, S26 | `backup_identity_binder()` in the control plane; `broker_for_target()` in the broker app |
| Accounting anchor | S23 | `accounting_node_hostname()` |
| Settings validation | S1, S5, S6 | `validate_settings()` per provider module; foreign-field and public-target rules stay in `config.py` |

## Interface definition

The interface is an abstract base class, not a `typing.Protocol`. There are two
reasons:

- The base class carries the shared template `runtime_settings()`, which turns
  the provider answers into the existing `RuntimeSettings`. It also carries the
  in-cluster default for `kubernetes_client()`. Each concrete provider then
  only states how it differs.
- A missing method fails when the provider is constructed, which happens at
  startup. It does not fail later, mid-deployment.

### Module layout

```text
control-plane/rudder_cp/runtime/
  targets.py                 # cloud_provider(settings): the only selection point
  kubernetes.py              # renders from BackupObjectStore; no cloud names
  backup_identity.py         # unchanged: GKE IAM writer + neutral HTTP client
  providers/
    __init__.py              # validate_target_settings(), broker_for_target()
    base.py                  # CloudProvider ABC + value types below
    kind.py                  # KindProvider
    gke.py                   # GkeProvider, validate_gke_image, GKE settings rules
    eks.py                   # EksProvider, EksBackupIdentityBroker, EKS rules
    aws_api.py               # Pod Identity credentials, SigV4, ECR and EKS calls
    aks.py                   # AksProvider, AksBackupIdentityBroker, AKS rules
    azure_api.py             # Workload ID token, ACR exchange, ARM FIC calls
```

### Value types

```python
# control-plane/rudder_cp/runtime/providers/base.py
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol

from rudder_cp.config import KubernetesTarget, Settings
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, RuntimeSettings

ImageBuilder = Literal["buildkit", "cloud-build"]


@dataclass(frozen=True, slots=True)
class WorkloadPlacement:
    """Target-owned scheduling constraints. They are merged last, so a
    release intent cannot override them (runtime/kubernetes.py:426-434)."""

    node_selector: Mapping[str, str] = field(default_factory=dict)
    tolerations: tuple[Mapping[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class RegistryCredentials:
    """A short-lived push credential for one buildctl subprocess. It is
    written to a private temporary DOCKER_CONFIG, deleted after the build,
    and scrubbed from logs in the same way as Git tokens."""

    registry_host: str
    username: str
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class EgressRule:
    """One NetworkPolicy egress rule for CNPG instance Pods.
    cidr=None means 'any destination on these ports'."""

    cidr: str | None
    ports: tuple[tuple[Literal["TCP", "UDP"], int], ...]


@dataclass(frozen=True, slots=True)
class StaticS3Credentials:
    """Kind/MinIO only. Every managed cloud rejects static keys."""

    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    region: str


@dataclass(frozen=True, slots=True)
class BackupObjectStore:
    """Everything KubernetesRuntime needs to render a CNPG barman backup.

    destinationPath = f"{destination_root}/rudder/{namespace}/{cluster}".
    """

    display_name: str                        # "S3-compatible", "GCS", "S3", "Azure Blob"
    destination_root: str                    # "s3://b", "gs://b", "https://a.blob.core.windows.net/c"
    barman_credentials: Mapping[str, object] # merged into barmanObjectStore
    endpoint_url: str = ""                   # MinIO only
    static_credentials: StaticS3Credentials | None = None
    service_account_annotations: Mapping[str, str] = field(default_factory=dict)
    pod_labels: Mapping[str, str] = field(default_factory=dict)   # CNPG inheritedMetadata
    cluster_env: Mapping[str, str] = field(default_factory=dict)  # CNPG Cluster spec.env
    egress: tuple[EgressRule, ...] = ()
    requires_identity_binding: bool = False  # broker call before the Cluster exists


class BackupIdentityBinder(Protocol):
    """The existing HttpBackupIdentityBroker already satisfies this."""

    async def ensure_cnpg_binding(
        self, *, namespace: str, service_account_name: str
    ) -> None: ...
```

### The interface

```python
class CloudProvider(ABC):
    name: ClassVar[KubernetesTarget]          # "kind" | "gke" | "eks" | "aks"
    display_name: ClassVar[str]               # "Kind" | "GKE" | "EKS" | "AKS"
    image_builder: ClassVar[ImageBuilder]
    requires_immutable_digest: ClassVar[bool]
    registry_insecure: ClassVar[bool] = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    # ---- cluster auth ---------------------------------------------------
    async def kubernetes_client(self, runtime: RuntimeSettings) -> AsyncKubernetesApi:
        """Default: the mounted ServiceAccount (GKE, EKS, AKS)."""
        return await AsyncKubernetesApi.from_in_cluster(runtime)

    # ---- placement ------------------------------------------------------
    @abstractmethod
    def workload_placement(self) -> WorkloadPlacement: ...

    # ---- TLS / DNS ------------------------------------------------------
    @abstractmethod
    def certificate_issuer(self) -> str:
        """The cert-manager ClusterIssuer name; '' disables TLS (Kind)."""

    # ---- registry -------------------------------------------------------
    @abstractmethod
    def validate_image_reference(self, image: str) -> str:
        """Return the image unchanged or raise ValueError."""

    async def ensure_image_repository(self, repository: str) -> None:
        """Create the per-service repository if the registry needs that
        (ECR). The default does nothing."""

    async def registry_credentials(self) -> RegistryCredentials | None:
        """A short-lived push credential for BuildKit; None means anonymous."""
        return None

    # ---- backup ---------------------------------------------------------
    @abstractmethod
    def backup_store(self) -> BackupObjectStore | None:
        """None means backups are not offered."""

    def backup_identity_binder(self) -> BackupIdentityBinder | None:
        return None

    # ---- accounting -----------------------------------------------------
    @abstractmethod
    def accounting_node_hostname(self) -> str | None:
        """None: anchor instances to a real healthy agent node (Kind).
        A name: create or reuse an accounting-only virtual node."""

    # ---- template, not overridden ---------------------------------------
    def runtime_settings(self) -> RuntimeSettings:
        """Compose RuntimeSettings from the answers above plus the neutral
        settings (domain, ingress class, readiness, API endpoint)."""
```

The interface has ten methods: five abstract methods, four methods with
defaults, and the `runtime_settings()` template. It also has five class-level
capability flags. Settings validation is a module-level function in each provider module,
`validate_settings(settings: Settings) -> None`. `config.py` calls it through
`providers.validate_target_settings()` with a lazy import, which avoids an
import cycle.

### Selection

```python
# control-plane/rudder_cp/runtime/targets.py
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
    assert_never(settings.kubernetes_target)
```

`main.py` calls `cloud_provider(get_settings())` once at startup. A
misconfiguration therefore stops the process before it serves traffic, and the
selected provider is logged. Providers are stateless wrappers around an
immutable `Settings`, so callers derive the provider again from the `Settings`
they already hold. There is no global mutable registry, and tests that build
`Settings` directly keep working.

The public functions in `targets.py` keep their signatures, because callers
and tests use them:

| Existing function | Becomes |
|---|---|
| `runtime_settings_from(settings)` | `cloud_provider(settings).runtime_settings()` |
| `backup_identity_broker_from(settings)` | `cloud_provider(settings).backup_identity_binder()` |
| `load_kubernetes_client(settings)` | `provider.kubernetes_client(provider.runtime_settings())` |

### Call-site changes (all in WP1)

| Call site | Before | After |
|---|---|---|
| `services/builder.py:157` | `if settings.kubernetes_target == "gke"` | `if provider.image_builder == "cloud-build"` |
| `services/builder.py:166` | `validate_gke_image(...)` | `provider.validate_image_reference(...)` |
| `services/builder.py:575` | `!= "gke"` sets insecure | `provider.registry_insecure` |
| `services/deploy.py:213` | `== "gke"` | `provider.requires_immutable_digest`; the message uses `provider.display_name`, so GKE text is unchanged |
| `services/deploy.py:1028` | `!= "gke"` | `provider.accounting_node_hostname() is None` |
| `services/rollbacks.py:63` | `== "gke"` | `provider.requires_immutable_digest` |
| `runtime/kubernetes.py` S13-S17 | GCS and S3 branches | one renderer driven by `settings.effective_backup_store` |
| `backup_broker.py` | always GKE | `broker_for_target(os.environ.get("RUDDER_KUBERNETES_TARGET", "gke"))` |

Tests monkeypatch `builder._cloud_build`, `builder._buildctl`,
`builder._clone_at_sha` and `builder._gcp_access_token`, and call
`builder._cloud_build_id`. They also patch
`targets.AsyncKubernetesApi.from_in_cluster` and `.from_kubeconfig`. So the
Cloud Build and BuildKit mechanics **stay in `services/builder.py`**, and the
dispatch resolves those names at call time. `validate_gke_image` moves to
`providers/gke.py`, and `builder.py` re-exports it. This also breaks the
`builder → targets → gke → builder` import cycle.

`RuntimeSettings` keeps its legacy constructor fields (`backup_s3_*`,
`backup_gcs_*`), because `tests/test_kubernetes_runtime.py` builds it directly.
It gains `backup_store: BackupObjectStore | None = None` and a read-only
`effective_backup_store` property. That property returns `backup_store` if it
is set. Otherwise it derives the S3-compatible or GCS descriptor from the
legacy fields, so that the renderer output is identical. The legacy fields are
deprecated, and a later cleanup PR removes them together with the tests that
use them. That cleanup is outside this program.

## How Kind and GKE map onto the interface

| Member | Kind | GKE |
|---|---|---|
| `image_builder` | `buildkit` (Compose `buildkitd`, `tcp://registry:1234`) | `cloud-build` (unchanged code in `builder.py`) |
| `requires_immutable_digest` | `False` (`repo:sha`) | `True` (`repo@sha256:...`) |
| `registry_insecure` | `True` (`kind-registry:5000`) | `False` |
| `registry_credentials()` | `None` | `None` (Cloud Build pushes as the publisher GSA) |
| `ensure_image_repository()` | no-op | no-op |
| `validate_image_reference()` | identity | `validate_gke_image` (Artifact Registry digest) |
| `kubernetes_client()` | `from_kubeconfig(settings.kubernetes_kubeconfig)` | `from_in_cluster` (default) |
| `workload_placement()` | empty | `{"rudder.pool": pool}` plus the platform toleration |
| `certificate_issuer()` | `""` | `settings.kubernetes_certificate_issuer` |
| `backup_store()` | S3-compatible MinIO with static keys if all four `backup_s3_*` are set | GCS, `googleCredentials.gkeEnvironment`, GSA annotation, `GOOGLE_CLOUD_PROJECT`, metadata-proxy egress, `requires_identity_binding=True`. Only when `kubernetes_gcs_backup_ready`. |
| `backup_identity_binder()` | `None` | `HttpBackupIdentityBroker(broker_url)` when ready |
| `accounting_node_hostname()` | `None` | `"gke-runtime"` |
| Broker (`broker_for_target`) | none | `GkeBackupIdentityBroker` + `MetadataGoogleIamPolicyApi` (unchanged) |

## AWS (EKS) and Azure (AKS) mappings

| Seam | GKE (reference) | EKS | AKS |
|---|---|---|---|
| **Build** | Cloud Build, source archive in GCS, publisher GSA | In-cluster rootless BuildKit (`rudder-build` namespace, workloads pool, mTLS) | Same BuildKit component |
| **Registry** | Artifact Registry `REGION-docker.pkg.dev/PROJECT/rudder` | ECR `ACCOUNT.dkr.ecr.REGION.amazonaws.com/rudder` | ACR `NAME.azurecr.io/rudder` |
| Reference rule | `*-docker.pkg.dev/...@sha256:<64 hex>` | `^\d{12}\.dkr\.ecr\.<region>\.amazonaws\.com/` + digest, prefixed by `settings.registry` | `^[a-z0-9]{5,50}\.azurecr\.io/` + digest, prefixed by `settings.registry` |
| Push auth | none in the control plane | `ecr:GetAuthorizationToken` (SigV4, Pod Identity credentials), then `AWS:<token>` | Entra token for the control-plane identity, then ACR `/oauth2/exchange` refresh token, then user `00000000-0000-0000-0000-000000000000` |
| Repository creation | implicit | `ecr:CreateRepository rudder/<service_id>` (idempotent; `RepositoryAlreadyExistsException` counts as success; mutable tags because releases pin digests; scan on push) | implicit on push |
| **Backup store** | `gs://<bucket>`, `googleCredentials.gkeEnvironment: true` | `s3://<bucket>`, `s3Credentials.inheritFromIAMRole: true`, `cluster_env AWS_REGION` | `https://<account>.blob.core.windows.net/<container>`, `azureCredentials.inheritFromAzureAD: true` |
| Backup egress | DNS; `169.254.169.252/32` TCP 987, 988; TCP 443 | DNS; `169.254.170.23/32` TCP 80 (Pod Identity agent); TCP 443 | DNS; TCP 443 (Entra ID and Blob) |
| **Identity** | Workload Identity: KSA annotation `iam.gke.io/gcp-service-account` | **EKS Pod Identity** association (namespace, SA) → IAM role; no annotation | Entra Workload ID: annotation `azure.workload.identity/client-id`, pod label `azure.workload.identity/use: "true"`, federated identity credential (FIC) on a user-assigned managed identity (UAMI) |
| Per-environment binding (broker) | `setIamPolicy` adds `PROJECT.svc.id.goog[ns/sa]` to `roles/iam.workloadIdentityUser` | `eks:CreatePodIdentityAssociation(cluster, ns, sa, backupRoleArn)`; idempotent through `ListPodIdentityAssociations` | ARM `PUT .../userAssignedIdentities/<backup>/federatedIdentityCredentials/<name>` with subject `system:serviceaccount:<ns>:<sa>` |
| Broker cloud permission | custom role: `iam.serviceAccounts.get/setIamPolicy` on the backup GSA | `eks:Create/List/DescribePodIdentityAssociation` on the cluster, plus `iam:PassRole` on the backup role only (condition `iam:PassedToService = pods.eks.amazonaws.com`) | custom role: `federatedIdentityCredentials/read,write` scoped to the backup UAMI |
| **Placement** | `rudder.pool=platform` + platform toleration (quota-forced) | `rudder.pool=<pool>`; the platform toleration only if `pool == "platform"`; default `workloads` | same as EKS |
| **Cluster auth** | in-cluster SA token | in-cluster SA token | in-cluster SA token |
| Operator auth | DNS endpoint + Google IAM | EKS access entries (`authentication_mode = "API"`) | Entra ID + Azure RBAC, local accounts disabled (`kubelogin`) |
| **DNS** | Cloud DNS + ExternalDNS `google` | Route 53 + ExternalDNS `aws` (Pod Identity role scoped to the hosted zone) | Azure DNS + ExternalDNS `azure` (Workload ID, DNS Zone Contributor on the zone) |
| **TLS** | cert-manager DNS-01 `cloudDNS` | cert-manager DNS-01 `route53` (ambient Pod Identity) | cert-manager DNS-01 `azureDNS` with `managedIdentity.clientID` (Workload ID) |
| Runtime secret sync | Secret Manager + External Secrets | Secrets Manager + External Secrets (`aws` provider) | Key Vault + External Secrets (`azurekv`, Workload ID) |
| NetworkPolicy enforcement | GKE Calico | VPC CNI network policy agent (`enableNetworkPolicy: "true"`) | Azure CNI Overlay powered by Cilium |
| Accounting anchor | `gke-runtime` | `eks-runtime` | `aks-runtime` |

### EKS identity choice: Pod Identity over IRSA

The design uses **EKS Pod Identity**, for four reasons:

1. **Per-environment binding is an EKS API call, not a trust-policy edit.**
   With IRSA, the broker would have to rewrite the backup role's trust policy
   for every environment. Trust policies have a hard size limit, so this
   caps the number of environments. The alternative, a `StringLike
   system:serviceaccount:rudder-*:*` wildcard, would hand the backup role to
   every ServiceAccount in every environment, including customer workloads.
   Pod Identity creates one association per (namespace, ServiceAccount). That
   matches the existing broker contract `ensure_cnpg_binding(namespace,
   service_account_name)` exactly.
2. **Per-environment storage isolation comes for free.** Pod Identity adds the
   session tags `kubernetes-namespace` and `kubernetes-service-account`. The
   backup role's S3 policy can therefore grant only
   `rudder/${aws:PrincipalTag/kubernetes-namespace}/*`. One environment's CNPG
   cannot read another environment's backups, which is stronger than the
   shared-GSA model on GKE.
3. **No per-cluster OIDC provider.** The role trust policy is static
   (`pods.eks.amazonaws.com`, `sts:AssumeRole` + `sts:TagSession`), so it
   survives cluster re-creation without an IAM change.
4. **The broker is easy to scope.** It needs `eks:CreatePodIdentityAssociation`
   on one cluster and `iam:PassRole` on one role. It never writes IAM policy.

The trade-off: CNPG's documentation describes IRSA explicitly
(`serviceAccountTemplate` annotation `eks.amazonaws.com/role-arn`). Pod
Identity works through the AWS SDK default credential chain inside the
barman-cloud image. This is the top AWS verification item, and the fallback
needs no code change. See [Risks](#risks).

### Azure identity model

The design uses Entra Workload ID with one backup UAMI. The broker adds one
FIC per environment, which mirrors the GKE shared-GSA model. Azure allows at
most **20 FICs per managed identity**. The broker therefore lists the existing
FICs first. If the subject is already present, it succeeds. If the identity is
full, it fails closed with an explicit error, so a twenty-first environment
with managed PostgreSQL gets a clear "backup identity capacity reached" error
instead of a silent failure. Sharding across several backup identities is a
future change, noted under Risks. FIC names are deterministic,
`rudder-<sha256(namespace/sa)[:16]>`, so a repeated `PUT` is idempotent.

## BuildKit decision

**Recommendation: GKE keeps Cloud Build. EKS and AKS use in-cluster rootless
BuildKit. Kind keeps its Compose BuildKit.**

Why EKS and AKS use BuildKit:

- **Portability.** One BuildKit component and one builder code path serve
  both clouds. CodeBuild and ACR Tasks would each need their own source upload,
  job API, log retrieval and publisher identity. That would roughly triple the
  per-cloud build code.
- **Proven code.** The `_buildctl` path already ships and runs in every
  `make verify-kind` run. It already supports a metadata file for the digest
  (`builder.py:603-627`).
- **Fewer cloud resources.** The build context streams to BuildKit over the
  session. No build-source or build-log buckets are needed, so the AWS and
  Azure roots have no equivalent of the GCS `build_sources` and `build_logs`
  buckets.

Why GKE keeps Cloud Build:

1. **Its evidence would be lost.** The GKE path has controlled-beta evidence
   that cannot be re-collected while GKE is paused for cost. Replacing its
   builder would turn a verified path into an unverified one for no user
   benefit.
2. **Publisher separation.** On GKE the control plane cannot push images.
   Cloud Build runs as the narrower publisher GSA. BuildKit takes push
   credentials from the *client* session (buildctl), so a BuildKit GKE would
   have to give the runtime GSA Artifact Registry write access.
3. **Untrusted `RUN` steps.** Cloud Build runs customer Dockerfile steps on
   Google-managed workers. On GKE the only Rudder pool that can schedule
   anything today is the shared, quota-capped `platform` pool, which runs the
   control plane. In-cluster BuildKit would execute customer code beside the
   control plane.
4. **Capacity.** The 12-vCPU quota already forces customer workloads onto the
   platform pool. A builder Deployment would compete for the same capacity.

**When to revisit:** once the GKE `workloads` pool exists (quota of 18 or more
vCPUs) and a paid GKE session is planned anyway. GKE could then opt into
BuildKit. This needs a small change to `GkeProvider` (set `image_builder =
"buildkit"` and implement `registry_credentials()` with the metadata token as
`oauth2accesstoken`), plus an explicit decision to accept the
publisher-separation loss. The interface already supports this without changes
to other modules.

### BuildKit placement and hardening (EKS and AKS)

- Namespace `rudder-build`, a Deployment of `moby/buildkit:<pinned>-rootless`
  pinned by digest, and a ClusterIP Service on port 1234.
- It is scheduled on the **workloads** pool (`rudder.pool=workloads`), never on
  `platform`. Untrusted `RUN` steps then share nodes only with customer
  workloads, which already run untrusted code.
- It has no cloud identity: no Pod Identity association and no Workload ID
  label. It cannot reach the cloud API as anything.
- The listener uses mTLS. A cert-manager CA issues the server certificate in
  `rudder-build` and the client certificate in `rudder-system`. The control
  plane must present `buildkit_tls_*`. Settings validation refuses a managed
  target without mTLS.
- NetworkPolicy allows ingress only from the control-plane Pods, on 1234.
  Egress allows DNS plus TCP 80 and 443 (package downloads, registry push).
- Rootless BuildKit inside Kubernetes needs `seccompProfile: Unconfined`,
  AppArmor `Unconfined` and `--oci-worker-no-process-sandbox`. This breaks the
  Pod Security `baseline` level, so `rudder-build` is labelled `privileged`. It
  is the only such namespace. See Risks.

### Builder flow after WP1

```text
build_image
  ├─ provider.image_builder == "cloud-build"  → _cloud_build (unchanged) → repo@digest
  └─ "buildkit"
       ├─ provider.ensure_image_repository(repository)      # ECR only
       ├─ creds = provider.registry_credentials()           # None on Kind
       ├─ _buildctl(..., insecure=provider.registry_insecure,
       │            credentials=creds,                      # temp DOCKER_CONFIG
       │            tls=settings.buildkit_tls_*,            # --tlscacert/--tlscert/--tlskey
       │            metadata_file=… if provider.requires_immutable_digest)
       └─ repo@digest (validated) if digest required, else repo:sha (Kind, unchanged)
```

## Config changes

All new fields are added in WP1, so that WP2 and WP3 never edit `config.py`.

### Target and public-deployment guard

```python
KubernetesTarget = Literal["kind", "gke", "eks", "aks"]
MANAGED_KUBERNETES_TARGETS: frozenset[str] = frozenset({"gke", "eks", "aks"})

kubernetes_target: KubernetesTarget = "kind"
```

`public_deployment_reasons` appends `f"RUDDER_KUBERNETES_TARGET={target}"` for
every member of `MANAGED_KUBERNETES_TARGETS`. The GKE reason string does not
change. As a result, `is_public_deployment` is `True` for `eks` and `aks`
exactly as for `gke`, and the unsafe-default-secrets refusal from #133 applies
to them unchanged.

### New settings (environment variables use the `RUDDER_` prefix)

| Setting | Type, default | Used by |
|---|---|---|
| `buildkit_tls_ca_file` | `str = ""` | BuildKit mTLS (EKS, AKS) |
| `buildkit_tls_cert_file` | `str = ""` | BuildKit mTLS |
| `buildkit_tls_key_file` | `str = ""` | BuildKit mTLS |
| `buildkit_tls_server_name` | `str = ""` | BuildKit mTLS (SNI) |
| `aws_region` | `str = ""` | EKS: ECR endpoint, `AWS_REGION` for CNPG, registry check |
| `kubernetes_backup_aws_s3_bucket` | `str = ""` | EKS backups |
| `kubernetes_backup_aws_identity_ready` | `bool = False` | EKS backups (same opt-in semantics as GCS) |
| `kubernetes_backup_azure_storage_account` | `str = ""` | AKS backups |
| `kubernetes_backup_azure_container` | `str = ""` | AKS backups |
| `kubernetes_backup_azure_client_id` | `str = ""` | AKS backups (UAMI client ID for the annotation) |
| `kubernetes_backup_azure_identity_ready` | `bool = False` | AKS backups |

`kubernetes_backup_identity_broker_url` becomes shared by `gke`, `eks` and
`aks`. Broker-only variables are read from the environment in `backup_broker.py`
as they are today, and are never part of the control-plane `Settings`:

| Broker target | Variables |
|---|---|
| `gke` (unchanged) | `RUDDER_GCP_PROJECT_ID`, `RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT` |
| `eks` | `RUDDER_AWS_REGION`, `RUDDER_AWS_EKS_CLUSTER_NAME`, `RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN` |
| `aks` | `RUDDER_AZURE_SUBSCRIPTION_ID`, `RUDDER_AZURE_RESOURCE_GROUP`, `RUDDER_AZURE_BACKUP_IDENTITY_NAME`, `RUDDER_AZURE_AKS_OIDC_ISSUER_URL` |

### Validation

`config.py` keeps two cross-provider rules and delegates the rest:

1. **Foreign fields are rejected.** GCS fields on a non-GKE target keep the
   exact current message. AWS fields on a non-`eks` target fail with
   `"AWS settings require RUDDER_KUBERNETES_TARGET=eks."`. Azure fields fail
   the same way. The broker URL is rejected only for `kind`, with the current
   message.
2. **Provider rules are delegated.** `validate_target_settings(self)` calls the
   selected provider module's `validate_settings`. The GKE rules move verbatim
   into `providers/gke.py`. Every message stays byte-identical, because
   `tests/test_gke_target.py` and `tests/test_gke_backup_settings.py` match on
   them.

EKS and AKS share a `validate_managed_cluster(settings, target)` helper with
GKE: Kubernetes runtime, a public domain that is not localhost and equals
`base_domain`, the issuer required, no local registry and no static S3 keys.
They then add their own rules:

| Rule | EKS | AKS |
|---|---|---|
| Workload pool | `platform` or `workloads` | `platform` or `workloads` |
| Registry | `^\d{12}\.dkr\.ecr\.{aws_region}\.amazonaws\.com/[a-z0-9._/-]+$` | `^[a-z0-9]{5,50}\.azurecr\.io/[a-z0-9._/-]+$` |
| Required | `aws_region` | none beyond the shared rules |
| BuildKit | `buildkit_addr` is not the Compose default, and all three `buildkit_tls_*` files are set | same |
| Backup pairing | `identity_ready` requires the bucket and the broker URL | `identity_ready` requires the account, container, client ID and broker URL |

Until WP2 and WP3 land, the scaffolded `eks` and `aks` modules make
`validate_settings` raise `"RUDDER_KUBERNETES_TARGET=eks is not available in
this build yet."`. Selecting an unfinished target therefore fails closed at
startup.

## Terraform layout

The new roots mirror `infra/gcp/terraform`: the same file split, the same
variable names wherever the concept exists, `deletion_protection` defaulting
to `true`, `backup_retention_days >= 7`, a `dns_name` that must end with a dot,
a partial remote backend configured at `init`, and a committed
`.terraform.lock.hcl`.

```text
infra/aws/
  .gitignore
  terraform/
    versions.tf      # hashicorp/aws (current major, pinned ~>), backend "s3" {}
    providers.tf     # region, default_tags {platform=rudder, managed-by=terraform}
    variables.tf
    network.tf       # VPC, 2-3 AZ private + public subnets, IGW, single NAT GW, ELB subnet tags
    cluster.tf       # EKS, access entries, launch template (IMDSv2, hop limit 1),
                     # node groups system / platform / workloads, add-ons
    registry.tf      # ECR rudder/control-plane, registry scanning configuration
    storage.tf       # S3 backups: versioning, public-access block, SSE, TLS-only
                     # policy, noncurrent expiry on prefix "rudder/"
    dns.tf           # Route 53 public hosted zone (force_destroy = false)
    identity.tf      # node role; Pod Identity roles + associations; Secrets Manager secret
    monitoring.tf    # aws_budgets_budget (50/90/100 %), cluster log group retention
    outputs.tf
    envs/production.tfvars.example
  scripts/           # bootstrap-state.sh, preflight-eks.sh, configure-kubectl.sh,
                     # bootstrap-platform.sh, verify-eks.sh
  kubernetes/        # cloud overlays: control-plane.yaml, backup-identity-broker.yaml,
                     # external-dns-values.yaml, cluster-issuer.yaml, secret-store.yaml,
                     # storageclass.yaml (gp3, EBS CSI)

infra/azure/
  .gitignore
  terraform/
    versions.tf      # hashicorp/azurerm (current major, pinned ~>), backend "azurerm" {}
    providers.tf     # features { resource_group { prevent_deletion_if_contains_resources = true } },
                     # storage_use_azuread = true
    variables.tf
    network.tf       # resource group, VNet, node subnet, optional NAT gateway
    cluster.tf       # AKS (Free tier, OIDC issuer + workload identity, Azure CNI Overlay
                     # + Cilium, Entra RBAC, local accounts off), system default pool,
                     # platform + workloads user pools, deletion locks
    registry.tf      # ACR Basic, admin disabled; AcrPull → kubelet; AcrPush → runtime UAMI
    storage.tf       # StorageV2 LRS, shared keys disabled, versioning, container "backups",
                     # management policy on prefix "backups/rudder/"
    dns.tf           # Azure DNS zone
    identity.tf      # UAMIs + static FICs for platform SAs, role assignments, Key Vault (RBAC)
    monitoring.tf    # subscription-scoped consumption budget (covers the MC_ node RG)
    outputs.tf
    envs/production.tfvars.example
  scripts/           # bootstrap-state.sh, preflight-aks.sh, configure-kubectl.sh,
                     # bootstrap-platform.sh, verify-aks.sh
  kubernetes/        # same overlay set as AWS (Key Vault store, managed-csi default)

infra/kubernetes/buildkit/   # portable BuildKit component used by EKS and AKS
  namespace.yaml  buildkitd.yaml  service.yaml  networkpolicy.yaml  certificates.yaml

scripts/aws-leftovers.sh     # read-only, same contract as gcp-leftovers.sh
scripts/azure-leftovers.sh
```

### Node pools (mirroring `infra/gcp/terraform/cluster.tf`)

| Pool | Label | Taint | Size | Purpose |
|---|---|---|---|---|
| `system` | `rudder.pool=system` | none (CoreDNS and cloud add-ons carry no Rudder tolerations) | min 1, max 3 | cloud-managed components |
| `platform` | `rudder.pool=platform` | `rudder.pool=platform:NoSchedule` | min 1, max 3 | control plane, ingress, controllers, broker |
| `workloads` | `rudder.pool=workloads` | none (as on GKE) | min 1, max 5, `count = var.enable_workloads_pool ? 1 : 0` | customer workloads and BuildKit |

On EKS, `enable_workloads_pool` defaults to `true`, because there is no
GKE-style aggregate CPU quota blocking it. `preflight-eks.sh` still reads the
`Running On-Demand Standard instances` vCPU quota. On AKS, `system` is the
required default node pool (mode `System`), and `platform` and `workloads` are
`User` pools. The node size variables mirror `e2-standard-2` (2 vCPU, 8 GiB):
`node_instance_type = "t3.large"` and `node_vm_size = "Standard_D2s_v5"`.

### Shared variable names

| GCP | AWS | Azure |
|---|---|---|
| `project_id` | (account from provider) | `subscription_id` |
| `region` = `asia-south1` | `region` = `ap-south-1` | `location` = `centralindia` |
| `cluster_name` = `rudder-gke` | `cluster_name` = `rudder-eks` | `cluster_name` = `rudder-aks` |
| `network_name` | `network_name` (VPC name tag) | `network_name` (VNet) |
| `deletion_protection` = `true` | same | same |
| `subnet_cidr`, `pods_cidr`, `services_cidr` | `vpc_cidr`, `services_cidr` (VPC CNI uses VPC IPs for Pods) | `subnet_cidr`, `pods_cidr` (overlay), `services_cidr` |
| `node_machine_type` | `node_instance_type` | `node_vm_size` |
| `enable_workloads_pool` | same | same |
| `dns_zone_name`, `dns_name` | `dns_name` (required) | `dns_name` (required) |
| `backup_retention_days` (>= 7) | same | same |
| `alert_notification_channels` | `alert_notification_emails` + `monthly_budget_amount` | same |
| (none) | `api_authorized_cidrs`, `cluster_admin_principal_arns` | `api_authorized_cidrs`, `resource_group_name` |

### Deletion guards

| Root | Guard |
|---|---|
| GCP (existing) | `google_container_cluster.deletion_protection = var.deletion_protection`; buckets `force_destroy = false` |
| AWS | EKS cluster `deletion_protection = var.deletion_protection` if the pinned `hashicorp/aws` exposes the argument (WP4a confirms this against the provider docs and records it). S3 `force_destroy = false`, ECR `force_delete = false`, Route 53 `force_destroy = false` always. If the EKS argument is missing, the root documents that, and these always-on flags are the guard. |
| Azure | `azurerm_management_lock` (`CanNotDelete`) on the AKS cluster and the storage account, `count = var.deletion_protection ? 1 : 0`. Not on the DNS zone: a lock is inherited by record sets and would stop ExternalDNS from deleting records. Also `prevent_deletion_if_contains_resources = true`. |

Teardown mirrors `docs/gke-operations.md`. First, a targeted apply with
`-var deletion_protection=false` that should show only the guard change. Then
`plan -destroy -out=...`, followed by `apply` of that plan.

### Cost-relevant defaults

- **EKS** uses `upgrade_policy.support_type = "STANDARD"`. Extended support
  costs about six times as much per control-plane hour. The foundation has one
  NAT gateway, not one per AZ. Cluster logs are `["api", "audit"]` into a log
  group that Terraform creates with 7-day retention; otherwise EKS would create
  a group that never expires.
- **AKS** uses `sku_tier = "Free"` (no control-plane charge, no SLA), outbound
  type `loadBalancer` (`managedNATGateway` is optional), and no Log Analytics
  workspace by default.
- **ACR Basic** bills per day even when idle. The S3 bucket, Azure storage
  account and Route 53 zone bill a small monthly amount while they exist.
  Leftovers scripts list all of them.

## Testing

All tests run offline and without cost. They mirror `tests/test_gke_*`.

| Layer | Kind/GKE (WP1) | EKS (WP2) | AKS (WP3) |
|---|---|---|---|
| Characterisation (written first, against today's code) | rendered CNPG Cluster, backup NetworkPolicy and SA for Kind-S3 and GKE-GCS; `runtime_settings_from` for both; build dispatch; accounting anchor | none | none |
| Interface conformance | `KindProvider` and `GkeProvider` instantiate; every member answers | `EksProvider` the same | `AksProvider` the same |
| Settings validation | existing tests unchanged; foreign-field and public-target rules for all four targets | every EKS rule, positive and negative | every AKS rule |
| Rendered objects | existing tests unchanged; descriptor renderer with fake stores (`pod_labels`, annotations, env, egress) | CNPG Cluster `s3://` + `inheritFromIAMRole`, `AWS_REGION`, egress `169.254.170.23/32:80`, no SA annotation, placement | Blob URL + `inheritFromAzureAD`, client-ID annotation, `azure.workload.identity/use` label through `inheritedMetadata`, egress |
| Builder against mocked HTTP | BuildKit with a fake provider: temp `DOCKER_CONFIG` written and removed, credentials scrubbed, mTLS flags, digest required | SigV4 against AWS published test vectors; `GetAuthorizationToken` request (`X-Amz-Target`, signed headers, Pod Identity credential fetch with an authorization token file); `CreateRepository` idempotency | Workload ID token request (`client_assertion` from the token file); ACR `/oauth2/exchange`; user name constant |
| Broker against mocked HTTP | existing `test_gke_backup_broker.py` unchanged; target dispatch | `CreatePodIdentityAssociation` body; existing association with the same role succeeds; a different role fails; namespace guard | FIC `PUT` body (issuer, subject, audience `api://AzureADTokenExchange`); idempotent existing subject; 20-FIC limit fails closed; namespace guard |
| Infrastructure contracts | none | `test_aws_infra_terraform.py`: pools, labels, taints, IMDS hop limit, add-ons, Pod Identity trust, session-tag S3 policy, guards, budget, no static keys | `test_azure_infra_terraform.py`: pools, taints, OIDC and workload identity, Cilium policy, locks, budget scope, shared keys disabled |
| Leftovers scripts | none | static: only `describe`, `list` and `get` verbs; fake `aws` on `PATH` drives exit codes 0, 1 and 2 | fake `az` on `PATH`, same matrix |
| BuildKit component (WP4c) | `test_buildkit_platform_contract.py`: rootless image pinned by digest, workloads-pool selector, mTLS args, NetworkPolicy shape, no cloud identity annotations | none | none |

**Refactor-safety gate (WP1):** the full existing suite passes with **no
changes to existing test files**, and `make verify-kind` passes on a fresh
local Kind cluster both before and after the extraction. New tests are only
added.

**Not provable offline:** that IAM federation really works, CNPG barman
compatibility with Pod Identity and Workload ID, NetworkPolicy enforcement
details per CNI, load balancer behaviour, DNS delegation and quota. These are
the items on the owner's paid-session checklist.

## Rollout order

1. **WP1: extract and scaffold** (blocking). 1A: extraction with zero behaviour
   change, gated by the unchanged suite and `make verify-kind`. 1B: scaffolding
   (Literal, settings fields, fail-closed EKS and AKS stubs, BuildKit
   credentials and mTLS support, descriptor fields `pod_labels` and
   annotations).
2. **In parallel, after WP1 merges:** WP2 (EKS provider), WP3 (AKS provider),
   WP4a (AWS foundation and leftovers), WP4b (Azure foundation and leftovers),
   WP4c (portable BuildKit component). WP4a, WP4b and WP4c touch no Python
   source. They may start as soon as this spec merges, because the environment
   variable names they template are fixed here.
3. **WP5: integration and docs sweep.** CI jobs for the new Terraform roots,
   Make targets, `docs/multi-cloud.md`, `docs/architecture.md`,
   `docs/index.md`, `docs/configuration.md` and the wiki sidebar.
4. **Owner-run paid sessions**, one cloud at a time, each torn down the same
   day and confirmed with the leftovers script. Only then may a provider's
   docs move from Implemented to Verified.

GKE note: WP1 refactors the GKE code path. The Phase 4 evidence was collected
against the pre-refactor code. Until the next owner-run GKE resume, the docs
state that GKE remains verified by contract tests and characterisation
snapshots, and that live re-verification is pending.

## Risks

| Risk | Impact | Mitigation |
|---|---|---|
| WP1 changes GKE behaviour, and GKE is paused, so nothing live catches it | silent regression in the verified path | Characterisation snapshots written before the refactor; existing tests unchanged; Cloud Build code not moved; messages byte-identical; GKE re-check added to the next resume runbook |
| barman-cloud credential chain: Pod Identity (EKS) and Workload ID (AKS) depend on the botocore and azure-identity versions in the CNPG barman image, and on how CNPG maps `inheritFromIAMRole` and `inheritFromAzureAD` | backups fail on a real cloud while contract tests pass | First item of each paid session: base backup plus WAL plus a restore drill. EKS fallback is IRSA through `BackupObjectStore.service_account_annotations` (`eks.amazonaws.com/role-arn`) with no renderer change. AKS: confirm against the pinned CNPG release notes before the session. Backups stay behind `*_identity_ready=false` until proven |
| CNPG in-tree `barmanObjectStore` is deprecated since 1.26 in favour of the Barman Cloud plugin | future forced migration on every provider | The `BackupObjectStore` descriptor is the single place to switch to the plugin's `ObjectStore` resource later. Out of scope here |
| On EKS and AKS the control plane holds registry push rights (BuildKit takes auth from the client session) | weaker than GKE publisher separation | ECR push is limited to `repository/rudder/*`; AcrPush is on the single registry; tokens are short-lived and live in a temp `DOCKER_CONFIG` that is deleted after each build and scrubbed from logs; deploys pin digests. Future: a build Job with a separate publisher identity |
| Untrusted Dockerfile `RUN` steps run in buildkitd; the rootless pod needs unconfined seccomp and AppArmor (`privileged` Pod Security) | container-escape blast radius | Workloads pool only, no cloud identity, mTLS, ingress only from the control plane, isolated namespace. Future: a gVisor or Kata runtime class, or a dedicated build pool |
| Azure: 20 FICs per managed identity | at most 20 environments with backups per backup identity | The broker fails closed with a clear error. Future: shard across several backup UAMIs |
| Identity propagation delay (new FIC or Pod Identity association) | the first backup attempt after binding can fail | CNPG retries WAL archiving; the paid-session checklist measures the delay; the broker returns only after the cloud API call succeeds |
| EKS API server ENI IPs change during upgrades; `kubernetes_api_server_endpoint_cidr` is CIDR-based | CNPG loses API egress after an upgrade | The bootstrap sets the CIDR to the control-plane subnets, not a /32. The verify script checks it |
| AKS Cilium and EKS VPC CNI NetworkPolicy differ from GKE Calico (link-local and API server handling) | default-deny or backup egress behaves differently | Contract tests pin the rendered rules; the paid-session isolation probes from `multi-cloud.md` §8 run first |
| ingress-nginx upstream retirement (announced for March 2026) | route implementation has no upstream fixes on every provider | Cross-cutting and out of scope; tracked as a separate decision. The interface does not touch routes |
| Hand-written SigV4 instead of boto3 (kept for image size and the existing raw-httpx style) | subtle signing bugs | AWS published SigV4 test vectors in unit tests; a small surface (three API calls) |
| Azure management lock interacts with AKS operations | upgrades or node-pool changes are blocked | Locks only on the cluster and the storage account; the paid session runs an upgrade dry check; the lock can be removed with `deletion_protection=false` |
| Paid sessions overrun | unexpected bills (EKS control plane about $0.10/h when idle, NAT gateway, load balancers, public IPv4, ACR Basic per day) | Budgets in Terraform; same-day teardown; leftovers scripts exit 1 on anything billable; the owner runs every paid command |
| Docs overclaim AWS and Azure | loss of trust | Labels: Implemented (code plus contract tests) ≠ Verified (owner-run evidence record). WP5 enforces this |

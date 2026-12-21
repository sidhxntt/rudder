# Rudder across clouds: a GCP reference and providers for AWS and Azure

This guide explains how Rudder moves from its **GCP-first reference
implementation** toward a multi-cloud deployment platform. It is written for a
reader who knows neither Kubernetes nor public-cloud terminology. It
deliberately separates four things that can otherwise sound the same:

1. **Verified locally** — Docker and Kind, with dated `make verify-kind`
   evidence.
2. **Verified (historical) on GCP** — the GKE controlled beta, which has
   Terraform, manifests, identities, runbooks, contract tests, and live
   evidence recorded through 2026-08-15. It is **paused for cost** and is not a
   claim of generally available SaaS hosting.
3. **Implemented (contract-tested), not Verified** — the AWS (EKS) and Azure
   (AKS) providers, Terraform foundations, platform overlays, and runbooks.
   The code and infrastructure exist and pass offline tests, but **none of it
   has ever run against a real AWS or Azure account**.
4. **Target design** — what is still a map rather than code, such as hardened
   multi-tenancy, dedicated tenant clusters, and billing.

Read [overview.md](overview.md) first for the product story and
[architecture.md](architecture.md) for the control-plane/runtime model.

## Status by target

| Target | Status | Evidence and boundary |
|---|---|---|
| Kind (local) | **Verified** locally | Dated `make verify-kind` runs on [2026-12-20](evidence/kind-local-2026-12-20.md) and [2026-12-21](evidence/kind-local-2026-12-21.md). The 2026-12-21 run includes a CloudNativePG point-in-time recovery from the MinIO backup and the `make verify-kind-gcs` emulator drill. The [2026-12-21 end-to-end runs](evidence/kind-local-2026-12-21-e2e.md) drive the product path (API, CLI, web, signed webhooks) on Kind; on `789db84` `make verify-kind` fails until [#176](https://github.com/sidhxntt/rudder/pull/176) and [#177](https://github.com/sidhxntt/rudder/pull/177) merge. Kind cannot prove cloud IAM, DNS, quota, or load-balancer behavior. |
| GKE (GCP) | **Verified (historical, through 2026-08-15)**; paused for cost | [Phase 4 evidence](evidence/phase-4-controlled-beta.md). That evidence was recorded before the `CloudProvider` refactor; the GKE provider is contract-tested against the pre-refactor behavior, and live re-verification waits for the [resume checklist](gke-operations.md#resume-checklist-one-paid-session). |
| EKS (AWS) | **Implemented (contract-tested), not Verified** | Provider (`runtime/providers/eks.py`), Terraform root `infra/aws/terraform`, overlays, scripts, and [EKS operations](eks-operations.md). Offline tests only; no AWS account has ever been used. |
| AKS (Azure) | **Implemented (contract-tested), not Verified** | Provider (`runtime/providers/aks.py`), Terraform root `infra/azure/terraform`, overlays, scripts, and [AKS operations](aks-operations.md). Offline tests only; no Azure subscription has ever been used. |
| Rootless BuildKit component | **Implemented (contract-tested)**, not Verified on a cloud | `infra/kubernetes/buildkit/`, used by EKS and AKS. `make gke-bootstrap` does not install it; GKE keeps Cloud Build. |

Database restore needs its own line. CloudNativePG point-in-time recovery from
a Rudder-configured backup is **Verified on Kind** (2026-12-21), and GKE
recorded backup, restore, and point-in-time recovery drills through
2026-08-15. Rudder itself has **no restore API**: `POST
/services/{id}/operations/data/restore` always answers `422`. A restore is an
operator procedure that drives CloudNativePG directly
([Phase 3](phases/phase-3.md#database-restore-drill-2026-12-21)).

The same labels reach users at runtime: `GET /platform/runtime` reports the
target a control plane drives with one of these statuses, and the web app and
`rudder status` display it (see
[configuration](configuration.md#runtime-selection)).

A provider becomes Verified only when an owner-run paid session records a dated
evidence note (`docs/evidence/eks-<date>.md`, `docs/evidence/aks-<date>.md`).
No document may call EKS or AKS Verified before that.

## 1. The problem in plain language

An application team wants a simple answer to “put this version of my service
online.” A cloud platform must do much more than start a container:

- build an image from a known source revision;
- store it somewhere workers can pull it reliably;
- choose capacity without exposing one customer's application to another;
- wait for readiness before sending public traffic to it;
- preserve logs, metrics, and deployment history when a process dies;
- protect secrets, DNS, database data, and cloud credentials; and
- make rollback and deletion explicit rather than accidental.

Rudder models those responsibilities once in its control plane, then delegates
the provider-specific parts to a runtime adapter and a cloud foundation. This
is the key portability idea: **the product vocabulary stays stable even when
the cloud implementation changes.**

```text
User / CLI / Web / GitHub event
             │ desired state through one API
             ▼
        Rudder control plane
  projects · environments · deployments · operations
             │
             ├── portable Kubernetes runtime contract
             │       namespaces, services, pods, routes, logs, metrics
             │
             └── cloud integration boundary
                   identity · registry · build · DNS · storage · monitoring
```

This is not “write once and forget the cloud.” Identity, networking, pricing,
quotas, and managed-service semantics remain provider-specific. The point is
to keep those differences at deliberate boundaries rather than spreading them
through every web page, CLI command, and deployment state transition.

## 2. The common model that every cloud must preserve

### Control plane versus workload plane

Rudder has two broad planes:

| Plane | Responsibility | Must be portable? |
|---|---|---|
| Control plane | API, authentication, desired state, deployment records, scheduler/reconciler, audit trail | Yes; it should work against supported runtime targets. |
| Workload plane | environment pods/containers, private networking, persistent volumes, public ingress | Yes at the Kubernetes contract level; its cloud backing differs. |
| Shared platform services | ingress controller, DNS automation, certificates, secrets sync, database operator, monitoring integration | Mostly portable charts/manifests; cloud identities and load balancers differ. |
| Cloud foundation | network, cluster, registry, object storage, IAM, quotas, billing accounts | No; managed through provider-specific infrastructure-as-code. |

The control plane records a deployment before it asks a runtime to enact it.
That durable record is why a failed node, lost CLI session, or delayed webhook
does not erase intent. The runtime returns observed facts—ready replicas,
route state, logs, metrics—and the control plane reconciles those facts with
the desired state.

### Tenant and environment boundaries

The current data model is `User → Project → Environment → Service`. A service
has deployments and instances; an environment has variables and domains. On
Kubernetes, an environment becomes an identifier-derived namespace containing
its workloads, `ClusterIP` services, secrets/configuration, default-deny
network policy, resource controls, and a dedicated tokenless ServiceAccount.

This yields an important distinction:

- **Implemented environment isolation:** namespace naming, ownership checks at
  API boundaries, private-by-default service networking, scoped routes, and
  Kubernetes guardrails.
- **Target hardened tenant isolation:** an external organization/tenant model,
  membership and role policy, budgets/chargeback, stronger admission controls,
  per-tenant encryption policy, and possibly dedicated clusters/accounts for
  high-risk tenants.

The latter is not silently implied by the former. Namespaces are valuable
operational boundaries, but by themselves are not a security guarantee for
arbitrary hostile workloads. A production multi-tenant offering requires
defence in depth: workload admission policy, Pod Security standards, image
provenance/scanning, egress control, strict RBAC, resource quotas, runtime
hardening, vulnerability response, and a documented isolation tier.

### The portable release sequence

Across clouds, a safe release has the same logic:

1. Associate the request with an immutable source revision.
2. Build and publish an immutable image digest.
3. Render a candidate workload in the environment boundary.
4. Observe readiness and collect diagnostics.
5. Give the successful candidate a permanent release address where configured.
6. Move the stable service address only after the candidate is healthy.
7. Mark the deployment live in durable state, retire old candidate resources
   according to retention policy, and retain enough history to diagnose or
   roll back.

Route writes and database changes cannot form one distributed database
transaction. Rudder therefore treats promotion as a small saga: order the
operations safely, compensate a failed route write, preserve the old stable
route where possible, and persist a clear failure rather than claiming success.
That rule is cloud-independent.

## 3. What GCP currently provides

### Current status and scope

GCP is Rudder's reference cloud and the only one with live evidence. That
evidence is historical: the GKE controlled beta has been **paused for cost**
since 2026-12, and nothing on GCP is running today. The intended
production-shaped target is a regional GKE Standard cluster in **attach
mode**: Terraform creates
and owns the shared cloud foundation; Rudder attaches from `rudder-system` and
creates environment namespaces and workloads. It does not let a normal Rudder
deployment create, resize, upgrade, or destroy the cluster itself.

This repository records a controlled-beta foundation, not an assurance that a
fully enabled multi-tenant commercial service is running. In particular, the
workloads node pool is deliberately gated by regional aggregate CPU quota, the
backup path has an explicit identity-and-restore gate, and local Kind remains
the normal disposable acceptance environment. See
[Phase 4 narrative](phases/phase-4.md) and the
[controlled-beta evidence record](evidence/phase-4-controlled-beta.md).

### GCP reference topology

```text
Internet
  │ DNS records in a delegated Cloud DNS zone
  ▼
Cloud load balancer created for ingress-nginx
  ▼
Regional private-node GKE Standard cluster
  ├─ system pool: GKE-managed components (not Rudder-tainted)
  ├─ platform pool: ingress/control-plane, tainted for platform workloads
  └─ workloads pool: environment workloads, quota-gated and disabled until safe
       │
       ├─ rudder-system: control plane and platform controllers
       └─ environment namespaces: service graphs
              Deployment / StatefulSet / Service / Ingress / NetworkPolicy
```

The VPC-native GKE design uses a dedicated VPC, private nodes, separate pod and
service address ranges, Cloud NAT for egress, and a DNS/IAM operator endpoint.
Kubernetes NetworkPolicy enforcement is explicitly enabled. This avoids the
old Phase 2 VM/WireGuard model for production workload networking: Kubernetes
Services and CoreDNS provide in-cluster discovery; namespace policy constrains
traffic.

### GCP service map

| Rudder need | GCP reference service or mechanism | Why it exists |
|---|---|---|
| Managed container runtime | GKE Standard, regional | Kubernetes API and failure domain across zones; node-pool separation. |
| Network | VPC, subnet secondary ranges, Cloud Router/NAT | private nodes, pod/service IP allocation, controlled outbound access. |
| Image registry | Artifact Registry (Docker) | immutable platform and workload image distribution. |
| Build | Cloud Build | build from an already-authorized revision, using a separate publisher identity. |
| Build source/log retention | separate private Cloud Storage buckets | short source expiry, durable build-log view, no mixing with database backups. |
| Database backup object store | Cloud Storage with versioning/lifecycle | CloudNativePG/Barman backup/WAL target, retention managed at bucket level. |
| Runtime secrets | Secret Manager + External Secrets integration | Terraform creates container/access policy, but not secret values in state. |
| Public naming | Cloud DNS + ExternalDNS + ingress-nginx | delegated-zone routes without giving applications project-wide DNS power. |
| TLS certificates | cert-manager DNS challenge | automated certificate issuance through a dedicated DNS identity. |
| Workload cloud identity | GKE Workload Identity | Kubernetes ServiceAccounts federate to narrowly scoped Google identities; no JSON keys. |
| Metrics/log alerting | Cloud Logging and Cloud Monitoring policies | durable cloud-side evidence and alert evaluation for restarts/image pulls. |
| Infrastructure lifecycle | Terraform + reviewed bootstrap scripts | reproducible foundation, not ad-hoc console state. |

### GCP identities and least privilege

The reference separates node, build publisher, control-plane runtime, backup,
backup-identity broker, certificate manager, and secret synchronization
identities. The control plane may start a build but does not receive Artifact
Registry write permission; Cloud Build runs as the narrower publisher identity.
ExternalDNS can discover zones at project scope but mutates only the delegated
Rudder zone. The backup broker, not the general control plane, holds the tiny
permission surface that can bind a per-environment Kubernetes ServiceAccount
to the backup Google service account.

These distinctions matter in every cloud. “The cluster can access the cloud”
is not an acceptable permission model. The desired rule is: **each workload
and controller gets only the identity and resource scope needed for its job.**

### GCP cost and capacity behavior

Cloud bills cannot be inferred from a service's container status. The dominant
cost centres are usually:

- regional GKE node pools and their per-zone minimum capacity;
- load-balancer, public IP, DNS-query, and network-egress charges;
- Artifact Registry image storage and Cloud Build execution minutes;
- Cloud Storage capacity, object operations, and backup retention;
- Cloud Logging ingestion/retention and Cloud Monitoring metrics/alerts;
- persistent disks/PVCs and database replication;
- NAT traffic and any cross-zone or Internet traffic.

The reference intentionally surfaces an early GKE quota reality: a regional
three-zone `e2-standard-2` node pool consumes six vCPUs, and GKE checks the
project-wide `CPUS_ALL_REGIONS` quota. The system and platform pools can
consume 12 vCPUs before dedicated environment workload capacity exists. The preflight script
checks both credentials and quota before Terraform tries to create the gated
workloads pool. This is a capacity safety mechanism, not a cost quote.

For a real tenant billing model, Rudder would need measured usage attribution
(CPU/memory requests and usage, persistent storage, build minutes, egress,
load-balancer/DNS share, and managed-service usage), a pricing policy,
budget/alert thresholds, currency/tax handling, and explicit rules for shared
overhead. None of those are implemented as product billing today.

## 4. What stays the same on AWS and Azure

Kubernetes makes a large part of the workload contract portable:

| Product contract | Same on GCP, AWS, and Azure |
|---|---|
| Desired state | Control-plane Postgres records, API resources, operations, audit semantics. |
| Deployment shape | Deployment/StatefulSet, Service, PVC, ConfigMap/Secret, readiness probes. |
| Environment isolation baseline | namespace per environment, owner checks, default-deny policy, quotas, dedicated ServiceAccount. |
| Release semantics | immutable image digest, candidate readiness, permanent revision route, stable promotion, failure compensation. |
| Platform services | ingress-nginx, cert-manager, ExternalDNS-compatible controller, CloudNativePG, External Secrets, telemetry collectors can be deployed as Kubernetes workloads. |
| Client experience | CLI, web UI, GitHub integration, Advisor proposals, logs/metrics/status models. |
| IaC discipline | provider-specific Terraform modules plus pinned Helm/manifests and read-only preflight/verification. |

The wording “same” does not mean the cloud control planes behave identically.
For example, storage class semantics, load-balancer controller permissions,
identity federation subjects, DNS APIs, and quota error formats need distinct
adapter/configuration code and acceptance tests.

## 5. AWS (EKS) — Implemented (contract-tested), not Verified

Rudder ships an EKS provider (`control-plane/rudder_cp/runtime/providers/eks.py`
and `aws_api.py`), a Terraform root (`infra/aws/terraform`), platform overlays
(`infra/aws/kubernetes`), operator scripts (`infra/aws/scripts`), and a
read-only leftovers check (`scripts/aws-leftovers.sh`). They pass `terraform
validate`, `bash -n`, and offline contract tests
(`control-plane/tests/test_eks_provider_*.py`, `test_eks_sigv4.py`,
`test_aws_infra_*.py`) that use fake AWS endpoints and a fake `aws` CLI.
**Nothing has run against a real AWS account.** The owner-run procedure, its
cost warning, and the list of items only a paid session can prove are in
[EKS operations](eks-operations.md).

| Rudder need | GKE (reference) | EKS as implemented |
|---|---|---|
| Cluster | Regional GKE Standard, private nodes | EKS with access entries (`authentication_mode = "API"`), `STANDARD` support, `system`/`platform`/`workloads` node groups with the same labels and platform taint |
| Network and policy | VPC-native ranges, Cloud NAT, Calico | VPC across the configured AZs, one NAT gateway (cheaper, not AZ-redundant), S3 gateway endpoint, VPC CNI with `enableNetworkPolicy` |
| Build | Cloud Build as a publisher identity | In-cluster rootless BuildKit on the `workloads` pool, dialled over mTLS |
| Registry and push | Artifact Registry; the control plane cannot push | ECR. The control plane creates `rudder/<service_id>` repositories and gets a short-lived push token with `ecr:GetAuthorizationToken` (SigV4, Pod Identity credentials). Push is limited to `repository/rudder/*`, so `RUDDER_REGISTRY` must end in `/rudder` |
| Image rule | Artifact Registry digest | ECR digest in `RUDDER_AWS_REGION`, under `RUDDER_REGISTRY` |
| Backup store | GCS, `googleCredentials.gkeEnvironment` | S3, `s3Credentials.inheritFromIAMRole`, `AWS_REGION` and `AWS_DEFAULT_REGION` on the CNPG Cluster, egress to the Pod Identity agent (`169.254.170.23/32` TCP 80) and TCP 443 |
| Backup identity | Workload Identity member on one backup service account | EKS Pod Identity association per (namespace, ServiceAccount) to one backup role. The role's S3 policy grants only `rudder/${aws:PrincipalTag/kubernetes-namespace}/*`, so one environment cannot read another's backups |
| Broker permission | `iam.serviceAccounts.get/setIamPolicy` on the backup service account | Create, list, describe, and delete Pod Identity associations on the cluster, plus `iam:PassRole` on the backup role only |
| Runtime secret | Secret Manager + External Secrets | Secrets Manager + External Secrets (`aws` provider) |
| DNS and TLS | Cloud DNS, ExternalDNS `google`, cert-manager `cloudDNS` | Route 53, ExternalDNS `aws`, cert-manager DNS-01 `route53` |
| Ingress | ingress-nginx behind a Google load balancer | ingress-nginx behind an NLB |
| Logs and spend | Cloud Logging/Monitoring policies | CloudWatch log group for the cluster's `api` and `audit` logs (7-day retention) and a monthly budget alert |

EKS Pod Identity was chosen over IRSA because the per-environment binding is
one EKS API call rather than an edit to a size-limited trust policy, and
because the session tags give per-namespace S3 isolation. CloudNativePG's
documentation describes IRSA, so the first paid-session item is to prove that
barman-cloud picks up Pod Identity credentials for a base backup, WAL
archiving, and a restore. IRSA is the documented fallback.

### AWS multi-tenant design decisions (target design)

An AWS tenant can live in a namespace inside one EKS cluster, a dedicated EKS
cluster, or a dedicated AWS account. These are increasing isolation tiers, not
interchangeable implementation details. Rudder implements only the first, and
only as single-operator environment isolation:

- **Shared EKS / namespace:** lowest operational overhead and fastest to start;
  requires strong admission, network, IAM, resource, and observability policy.
- **Shared account / dedicated cluster:** better blast-radius and upgrade
  separation, but costs more and makes shared control-plane connectivity and
  fleet management more complex.
- **Dedicated account / cluster:** strongest billing and IAM boundary; requires
  account vending, cross-account control-plane roles, central logging, DNS
  delegation, and an explicit support model.

Never solve tenant cloud access by placing broadly privileged AWS credentials
in a namespace secret or inheriting the node instance profile.

## 6. Azure (AKS) — Implemented (contract-tested), not Verified

Rudder ships an AKS provider (`control-plane/rudder_cp/runtime/providers/aks.py`
and `azure_api.py`), a Terraform root (`infra/azure/terraform`), platform
overlays (`infra/azure/kubernetes`), operator scripts (`infra/azure/scripts`),
and a read-only leftovers check (`scripts/azure-leftovers.sh`). They pass
`terraform validate` and offline contract tests
(`control-plane/tests/test_aks_provider_*.py`, `test_azure_infra_*.py`) that
use fake Azure endpoints and a fake `az` CLI. **Nothing has run against a real
Azure subscription.** The owner-run procedure is in
[AKS operations](aks-operations.md).

| Rudder need | GKE (reference) | AKS as implemented |
|---|---|---|
| Cluster | Regional GKE Standard | AKS, `sku_tier = "Free"` by default, Entra ID with Azure RBAC, local accounts disabled, authorized API ranges, `system`/`platform`/`workloads` pools with the same labels and taint |
| Network and policy | VPC-native ranges, Cloud NAT, Calico | VNet, Azure CNI Overlay powered by Cilium; egress through the Standard Load Balancer by default, NAT gateway optional |
| Build | Cloud Build | The same in-cluster rootless BuildKit component as EKS |
| Registry and push | Artifact Registry | ACR Basic, admin user disabled. The control plane exchanges its Entra token for an ACR refresh token; repositories are created on push |
| Image rule | Artifact Registry digest | ACR digest under `RUDDER_REGISTRY` (`<name>.azurecr.io/rudder`) |
| Backup store | GCS | Azure Blob, `azureCredentials.inheritFromAzureAD`; versions under `backups/rudder/` expire after `backup_retention_days` |
| Backup identity | Workload Identity member on one backup service account | Entra Workload ID: one federated identity credential (FIC) per environment on one user-assigned backup identity, with the ServiceAccount annotation `azure.workload.identity/client-id` and the Pod label `azure.workload.identity/use: "true"` |
| Broker permission | `iam.serviceAccounts.get/setIamPolicy` | Custom role with FIC read, write, and delete on the backup identity, plus a ClusterRole that can only `get` namespaces |
| Runtime secret | Secret Manager + External Secrets | Key Vault (RBAC) + External Secrets (`azurekv`) |
| DNS and TLS | Cloud DNS, ExternalDNS `google`, cert-manager `cloudDNS` | Azure DNS, ExternalDNS `azure`, cert-manager DNS-01 `azureDNS` with Workload ID |
| Deletion guard | `deletion_protection` on the cluster | `CanNotDelete` locks on the cluster and the backups storage account |
| Spend | Cloud Monitoring policies | A subscription budget alert; no Log Analytics workspace is created |

Azure allows at most **20 FICs per managed identity**. The broker removes a
deleted environment's FIC and, at the cap, reclaims a Rudder-created FIC whose
namespace no longer exists. Twenty environments with managed PostgreSQL that
exist at the same time remain the hard limit; sharding across several backup
identities is future work. See
[AKS operations: the 20-FIC backup ceiling](aks-operations.md#the-20-fic-backup-ceiling).

### Azure multi-tenant design decisions (target design)

The shared cluster versus dedicated cluster/subscription decision has the same
security trade-off as AWS, but Azure's management-group/subscription/resource-
group model adds another useful organization boundary. A target design should
decide whether an organization/tenant receives:

- a namespace in a shared AKS cluster;
- a resource group and delegated identity scope;
- a dedicated AKS cluster in a shared subscription; or
- a dedicated subscription with central-policy and management-group controls.

None of these tenant tiers is implemented. Do not use kubelet/node credentials
or long-lived service-principal secrets as a shortcut.

## 7. The cloud-provider interface

The control plane has **one** provider seam, the abstract `CloudProvider`
class in `control-plane/rudder_cp/runtime/providers/base.py`. There is no
plugin loading and no `if provider == ...` branch in the deployment code.
`rudder_cp.runtime.targets.cloud_provider` is the single place a
`RUDDER_KUBERNETES_TARGET` value becomes a provider object, and the control
plane resolves it once at startup, so an unusable target stops the process
before it serves traffic. Each target is a plain in-repo module:

```text
control-plane/rudder_cp/runtime/providers/
  base.py   CloudProvider, value types, shared validation
  kind.py   KindProvider   (local)
  gke.py    GkeProvider    (Cloud Build, Artifact Registry, GCS)
  eks.py    EksProvider    (BuildKit, ECR, S3, Pod Identity)   + aws_api.py
  aks.py    AksProvider    (BuildKit, ACR, Blob, Workload ID)  + azure_api.py
```

A provider answers only the questions that differ by cluster:

| Member | What it decides |
|---|---|
| `image_builder`, `requires_immutable_digest`, `registry_insecure` | Cloud Build or BuildKit; digest or tag references; plain-HTTP registry (Kind only) |
| `kubernetes_client()` | Kubeconfig (Kind) or the mounted ServiceAccount (managed clusters) |
| `workload_placement()` | The node selector and tolerations that customer Pods always receive |
| `certificate_issuer()` | The cert-manager ClusterIssuer name; empty on Kind (no TLS) |
| `validate_image_reference()`, `ensure_image_repository()`, `registry_credentials()` | Which images may run, whether a repository must be created first, and a short-lived push credential for BuildKit |
| `backup_store()`, `backup_identity_binder()` | Where CloudNativePG backups go, with which credentials and egress, and whether the backup identity broker must bind the ServiceAccount first |
| `accounting_node_hostname()` | The accounting anchor for instances (`gke-runtime`, `eks-runtime`, `aks-runtime`; a real node on Kind) |

Each provider module also exposes `validate_settings(settings)`, which
`Settings` runs at load time, and, for a managed cloud,
`broker_from_environment()`, which builds the broker-side binder. Everything
above these answers (namespaces, Deployments, Services, Ingresses,
NetworkPolicies, promotion, rollback) stays provider-neutral in
`runtime/kubernetes.py`. DNS records and certificates are not provider calls:
ExternalDNS and cert-manager, installed by each cloud's bootstrap, act on the
Ingresses that the neutral runtime writes.

The design keeps the original rule: each module exposes safety-oriented
capabilities, not raw SDK calls. The identity broker binds only a `rudder-`
environment namespace and a DNS-label ServiceAccount; the image check accepts
only immutable digests under the configured registry; and the control plane
never learns whether a route became a Google, AWS, or Azure load-balancer rule.

## 8. Multi-tenant security requirements before expansion

Before advertising multi-cloud or generalized multi-tenancy, validate each
provider against a common acceptance matrix:

1. **Identity:** a workload can obtain only its intended cloud identity; a
   tenant workload cannot impersonate another tenant, platform controller, or
   node identity.
2. **Network:** default deny works; allowed dependencies work; cross-namespace
   traffic and unauthorized public exposure fail.
3. **Compute:** quotas and limit ranges prevent one environment from exhausting
   the cluster; scheduler/auto-scaler behavior is observable.
4. **Storage:** a PVC, backup object, registry repository, and secret are not
   readable across tenants; destructive restore/delete paths require explicit
   authority.
5. **Routing:** only declared public services receive managed DNS/TLS routes;
   a failed candidate cannot replace a stable route.
6. **Build provenance:** source revision, build identity, image digest, and
   deployment record are linked; unapproved images cannot be substituted.
7. **Observability:** operators can diagnose a tenant incident without leaking
   another tenant's logs, environment variables, or identifiers.
8. **Offboarding:** environment/project deletion removes workloads and managed
   routes safely, applies retention rules, and leaves an auditable record.
9. **Recovery:** backup restoration is tested for the provider's identity,
   storage, and database operator path—not assumed from a manifest.

Testing should include real provider acceptance environments where possible.
Unit tests and Kind are excellent for contract coverage, but cannot prove IAM
federation, cloud DNS authority, quota admission, load-balancer behavior, or
billed egress semantics.

## 9. Cost controls and operational model across clouds

### Shared principles

- Keep the platform foundation in reviewed Terraform, with no secret values in
  Terraform state or Git.
- Separate short-lived build source, durable build logs, and database backups.
- Require explicit retention periods; storage that never expires becomes both a
  privacy risk and a cost surprise.
- Preflight quotas before provisioning regional/zone-replicated capacity.
- Tag/label every provider resource with platform, environment/project when
  appropriate, owner class, and lifecycle so costs and incident evidence can
  be attributed.
- Maintain independent cluster, provider, and restore runbooks.
- Treat public egress, NAT, load balancers, log ingestion, and cross-zone data
  transfer as first-class cost signals, not background noise.

### What changes by provider

| Concern | GCP | AWS | Azure |
|---|---|---|---|
| Regional capacity gotcha | aggregate CPU quota for regional pools | account/region vCPU quota, ENI/IP/subnet capacity, NAT-per-AZ choice | regional vCPU quota, subnet/IP allocation, SKU availability |
| Identity primitive | Workload Identity federation | EKS Pod Identity (IRSA is the documented fallback) | Entra Workload ID federated credentials on a user-assigned identity |
| Object storage pricing shape | storage class + operations + network | class + requests + retrieval/egress | access tier + operations + retrieval/egress |
| Ingress cost shape | cloud LBs and egress | ALB/NLB, LCU, NAT, data transfer | LB/App Gateway/WAF, data processing, egress |
| Logging | Logging ingestion/retention | CloudWatch ingestion/retention | Log Analytics ingestion/retention |

Numbers vary by region, contracts, traffic, and date. This document therefore
does not quote prices. A production rollout should use each provider's current
pricing calculator and export billing data into a cost model before committing
to a tenant tier or margin.

## 10. Migration and rollout approach

The safest way to become multi-cloud is not to run every provider at once.
Where Rudder stands on each step, as of 2026-12:

1. **Stabilize the GCP reference.** GKE controlled-beta acceptance was
   recorded through 2026-08-15; the quota-backed workload pool was never
   enabled, and the beta is now paused for cost.
2. **Make provider assumptions explicit.** Done in code: cloud calls, registry
   rules, backup stores, and identity binding sit behind the single
   `CloudProvider` interface (section 7).
3. **Add one cloud's foundation at a time.** Foundation Terraform, identity
   federation, registry/build path, storage/backup path, ingress/DNS, and
   runbooks exist for AWS and Azure. Both are Implemented, not Verified.
4. **Run a non-production compatibility suite.** Not done on AWS or Azure. The
   owner-run paid session in each runbook deploys the bounded sample graph,
   exercises candidate failure, promotion, and rollback, runs the isolation
   probes from section 8, performs a backup, WAL, and restore drill, checks a
   TLS route, and records a dated evidence note. Run one cloud at a time and
   tear it down the same day.
5. **Choose tenant isolation tiers.** Not started. Do not put customers into
   shared clusters before their risk, compliance, billing, and support
   requirements are known.
6. **Publish capability truthfully.** A provider is supported only when its
   implementation, runbooks, operational ownership, and recovery evidence are
   complete, not when a diagram maps service names or contract tests pass.

## 11. Current boundaries and honest conclusion

Rudder has a portable core: one durable control plane, a Kubernetes-oriented
runtime contract, safe promotion semantics, and one `CloudProvider` interface
with Kind, GKE, EKS, and AKS implementations. GCP is the only cloud with live
evidence, and that evidence is historical (through 2026-08-15) because the GKE
beta is paused for cost.

Today, use Kind for development and contract verification. Treat GKE as
Verified (historical) and resumable through the
[resume checklist](gke-operations.md#resume-checklist-one-paid-session). Treat
EKS and AKS as Implemented (contract-tested), not Verified: the code and
Terraform exist, and nothing has run on AWS or Azure. Rudder has no product
database-restore API; restore is a CloudNativePG operator procedure proven on
Kind. Treat namespace isolation as a useful baseline, not a substitute for a
published hardened multi-tenant security model, and do not read HA, billing,
or autoscaling beyond workload-level HPA into any of this. This clarity is
intentional: it lets readers understand both what Rudder can do now and what
must be proven before it promises more.

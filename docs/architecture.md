# Architecture: how Rudder turns intent into a release

This document explains the system before relying on phase-specific details.
For the project requirements and phase rationale, start with [overview.md](overview.md)
and the detailed [phase narratives](index.md#phases-how-the-platform-was-built).

## Design principles

1. **One control plane, many clients.** The web console and CLI are peers; both
   use the same REST resources and error contract.
2. **Desired state is durable.** Postgres records projects, environments,
   services, deployments, instances, domains, variables, operations, and
   ownership. A successful mutation describes requested intent, not merely a
   process that was started.
3. **The runtime is replaceable.** Docker agents were the early implementation;
   Kubernetes is the production runtime model. Runtime adapters preserve the
   control-plane vocabulary while rendering different infrastructure objects.
4. **Health precedes traffic.** A candidate must become ready before a stable
   alias moves. Failure records useful diagnostics and preserves the prior live
   route when one exists.
5. **Isolation is explicit.** Service visibility, domains, namespace naming,
   ownership checks, and NetworkPolicy are product semantics rather than UI
   conventions.

## Control plane

The Python 3.12/FastAPI control plane exposes resource-oriented HTTP routers.
It authenticates users, checks ownership at resource boundaries, validates
requests, encrypts sensitive variables, and persists intent in Postgres. It
does not make clients wait indefinitely for a long build or reconciler pass.

Two background responsibilities are central:

- The **deployment worker** claims queued deployment work and invokes the
  selected runtime/build path.
- The **reconciler** periodically compares recorded state with observed runtime
  state, marks stale heartbeats or missing instances, recovers eligible
  stateless replicas, consumes operations, and retries durable PR-ready
  notifications with backoff.

The separation makes failure handling tractable: an agent or pod can fail
without losing the database's intent, and retried work has an audit trail.

## Resource model

```text
User
  └─ Project
       └─ Environment
            ├─ Service (app, worker, database/cache, etc.)
            │    ├─ Deployment (immutable revision lifecycle)
            │    └─ Instance (observed runtime member)
            ├─ Variable (encrypted value / reference)
            ├─ Domain (stable service target or pinned deployment target)
            └─ Operation (requested action with observed result)
```

An environment is a declarative service graph. Cloning copies graph intent,
encrypted variables, and canvas placement, but intentionally does not copy
runtime history, build logs, domains, or volume data. This distinction stops a
new environment from accidentally inheriting live production traffic or data.

## Source-to-release flow

```text
GitHub installation / webhook
          │ signed event or approved interactive request
          ▼
import preview → confirmation → project/environment/service records
          │
          ▼
deployment queued → checkout pinned revision → detect or use Dockerfile
          │
          ▼
build immutable image → registry → runtime candidate
          │                         │
          │                         ├─ health/readiness
          │                         └─ logs + observed instances
          ▼
candidate healthy → publish/promote routes → mark LIVE → retire prior candidate
candidate failed  → persist error → clean candidate → keep existing stable route
```

For imported repositories, Rudder prefers a validated, normalized Compose
subset; a Compose file alone is enough, with or without a `package.json`. If
Compose is absent, it can detect supported application conventions (today a
Node.js Express `package.json`) and generate a constrained plan. The operator reviews the import before it is
created; Advisor proposals are even more conservative and must be accepted
item-by-item.

## Runtime adapters

### Local Docker and multi-host agent path

**Implemented and historically verified.** Each Docker machine runs a Rudder
agent. The agent talks to Docker through its API to create, check, and remove
containers; it does not run `docker` commands in a shell. BuildKit builds the
application image, and a local registry makes that image available to the
machine that will run it. Traefik receives generated routing rules and sends
web traffic to the right container.

The agent stays running on its machine; Rudder does not start a new agent for
every deployment. It regularly tells the control plane how much space it has
and which containers are running. The scheduler uses that information to pick
a healthy machine with enough capacity. Persistent Docker volumes stay on the
machine where they were created, so Rudder does not automatically move a
stateful app to another machine and risk leaving its data behind.

Rudder could manage Docker directly on one trusted machine. With several
machines, however, the control plane would need powerful remote access to every
Docker daemon, which is close to giving it control of each host. It would also
have to repeatedly ask every machine what is running, and a network outage
would make the answer unclear. Agents keep that powerful Docker access on each
machine and report back when they can. The control plane can then compare those
reports with the saved deployment request and safely decide what to repair.

```mermaid
flowchart TB
    Control[Control plane\nDesired state] --> Scheduler[Scheduler\nSelect healthy node]
    Scheduler --> Agent[Existing node agent]
    Agent --> Docker[Local Docker API\nCreate and inspect containers]
    Builder[BuildKit] --> Registry[Local registry]
    Registry --> Docker
    Agent -->|Register: address + capacity; heartbeat: observed containers| Control
    Traefik[Traefik\nDynamic routing config] --> Docker
    Docker --> Volume[(Node-local persistent volume)]
    Volume -. Not auto-rescheduled .-> Other[Another node]
```

This path is valuable for development and for explaining the desired/actual
state model. It is not the production network model for cross-host private
services.

### Kubernetes path: one adapter, one provider per cluster

**Implemented.** Kind is Verified locally
([2026-12-20](evidence/kind-local-2026-12-20.md),
[2026-12-21](evidence/kind-local-2026-12-21.md); directly created services:
[2026-12-21](evidence/kind-local-2026-12-21-standalone.md)); GKE is Verified
(historical) by the [controlled-beta evidence](evidence/phase-4-controlled-beta.md)
through 2026-08-15 and is paused for cost; EKS and AKS are Implemented
(contract-tested), not Verified. Each environment gets a namespace derived from
its immutable environment identifier. The adapter renders:

| Rudder concept | Kubernetes representation |
|---|---|
| stateless app / worker | Deployment |
| stateful dependency | StatefulSet + PVC |
| private service | ClusterIP Service |
| public service | Ingress after readiness |
| secret variables | Secret-mounted or injected configuration |
| service graph isolation | namespace + default-deny NetworkPolicy |
| environment identity | dedicated tokenless workload ServiceAccount |

A stateful Compose member mounts its PVC at the volume Rudder recorded for a
catalog add-on, else at the target of the first named volume its Compose
service declares, else at the data directory of a recognised official image
(Postgres, Redis, Valkey, MySQL, MariaDB, MongoDB). A stateful member with none
of these is refused before anything is applied, with a message asking for a
named volume (`deploy.py`, `_kubernetes_data_mount_path`).

A Compose member's port (its container port, private Service port and TCP
readiness probe) is chosen at import and checked again at release. Import
planning records the first `expose` entry (published `ports` are folded into
`expose`, container side), else the documented port of a recognised official
image (Postgres 5432, Redis and Valkey 6379, MySQL and MariaDB 3306, MongoDB
27017), on the member's service (`compose.py`, `_container_port`). A member
with neither is stored with the 8080 column default. At release, the
service's port wins unless it is 8080 and the Compose service declares no
port: then a recognised image's port is used (this repairs imports made before
image ports were recorded), a public or route-owning member keeps 8080 for its
Ingress, and any other member gets no Service and no readiness probe, because
it listens on nothing (`deploy.py`, `_kubernetes_member_port`). A port changed
in service settings is kept; to run a recognised image on 8080, declare
`expose: ["8080"]` in Compose. The Docker runtime runs the Compose file as
written and is unaffected.

Candidate and stable routing are managed as a small transaction-like sequence:
the candidate has to be ready; route writes are compensated on failure; a
release route gives the immutable deployment URL; and the stable route moves
only during promotion. Database state and route state are deliberately kept in
agreement as far as failures permit, with rollback/cleanup paths tested using
fakes.

**Scope: imported graphs and directly created services.** With
`RUDDER_RUNTIME=kubernetes` every deployment is a Kubernetes release in the
environment's namespace; nothing is ever sent to a Docker node agent. There are
two release shapes, rendered from the same member model
(`runtime/models.py` `ComposeService`) by the same adapter
(`services/kubernetes_releases.py` documents the rules):

- **Imported graph.** The application of a GitHub import is released together
  with every member of its Compose graph. A member's Kubernetes name is its
  Compose service name.
- **Standalone service.** A service created directly (`POST
  /environments/{id}/services`, `rudder service create`, or a Postgres, Redis or
  MySQL template) is released on its own, as a one-member release
  (`deploy._deploy_standalone_kubernetes`), under its Rudder service name. A
  repository service is built once, a Docker-image service runs its
  `build_config.managed_image`, and a template runs its catalog image. It gets
  the same namespace, ResourceQuota, LimitRange, default-deny NetworkPolicy,
  tokenless workload ServiceAccount, readiness gate, permanent deployment URL
  and Ingress promotion as an imported graph. Together, an environment's
  standalone services form one implicit graph rooted in the environment:
  - an application (`kind` app, not a data role, with a port) gets a public
    Ingress at its system domain; a database or other data role stays private;
  - a service with a volume is a StatefulSet + PVC under its plain name
    (`redis`, `mysql`); the catalog Postgres template is a CloudNativePG
    Cluster, reachable as `postgres` and `postgres-read`, exactly as the same
    add-on in an imported graph. Both are ClusterIP Services that select the
    operator's primary (`cnpg.io/instanceRole=primary`) and replica Pods; they
    were `ExternalName` aliases to `postgres-rw`/`postgres-ro`, which cluster DNS
    answers with an unqualified CNAME that never resolves, so `postgres:5432`
    in a template's `DATABASE_URL` did not connect (found by the standalone
    Kind run);
  - a stateless service runs as a release-qualified Deployment (`api-1a2b3c4d`)
    so the previous release keeps serving, plus a stable private Service under
    its plain name (`api`) whose selector moves to the candidate only after
    readiness, just before the public route. Every service therefore reaches
    the others by service name, which is what template connection strings
    (`postgres:5432`, `redis:6379`) and the Docker runtime's network aliases
    already assume;
  - `replica_count` is the default scale until an operation sets replicas or an
    autoscaler; CPU and memory come from resource operations or the namespace
    LimitRange defaults, not from `cpu_limit`/`memory_limit_mb`.

`POST /services/{id}/deploy` refuses only what the runtime genuinely cannot
release, with a `422` and nothing queued (`kubernetes_release_refusal`); the
deploy worker fails a deployment queued another way (push webhook, PR
environment, rollback, recovery) with the same reason before building:

| Code | When |
|---|---|
| `kubernetes_managed_by_import` | the service is a member of an imported graph; deploy its application |
| `kubernetes_service_name_conflict` | an imported member in the same environment already uses the service's Kubernetes name |
| `kubernetes_image_not_allowed` | GKE, EKS or AKS, and a Docker-image service whose image is not an immutable digest from the provider's registry (catalog templates run their reviewed tag, as in an imported graph) |

Deleting a service removes every Kubernetes object labelled with its member
name (`rudder.service`) from the namespace; PersistentVolumeClaims are
retained, as for a failed candidate, because the control plane has no PVC
delete grant (deleting the environment deletes the namespace and its claims).

#### Release lifecycle: stopped rollback targets and retention

The same rules apply to imported graphs and standalone services, on every
provider (`services/release_retention.py`):

- **Superseded releases are stopped.** Once a release's routes are promoted,
  and after the `RUDDER_DRAIN_SECONDS` drain window (default 10 s, the same
  D10 window the Docker runtime waits) so the ingress controller has moved
  traffic off the release it replaced, every older successful release of the
  same service is scaled to zero
  (`AsyncKubernetesApi.scale_release`): each Deployment's replica count is
  recorded in the `rudder.scaled-down-replicas` annotation and its CronJobs are
  suspended, so old schedules stop running beside the live ones. The objects
  stay, so the release remains a rollback target, but it holds no Pods, CPU or
  memory quota. Its `Instance` rows become `stopped`. Stateful members
  (StatefulSets, CloudNativePG clusters) are shared by every release and never
  stopped. Stopping is best effort: a failure is logged in the new release's
  build log and retried by the next release, and never fails the live one.
- **Rollback restarts first.** Restoring a stopped release scales it back to
  the recorded replica count and waits until every one of its Deployments is
  available (`RUDDER_KUBERNETES_READINESS_TIMEOUT_SECONDS`) *before* the stable
  route and private name move; on a timeout the rollback fails and the live
  release keeps serving. The release it replaced is then stopped.
- **Retention prunes.** Only `RUDDER_KUBERNETES_RELEASE_RETENTION` (default 5)
  stopped releases are kept per service, most recently live first. Older ones
  are removed with `delete_release`, their `d-…` deployment-pinned domain is
  deleted, and `Deployment.pruned_at` is set; restoring one answers `422`. A
  release a user's own domain is pinned to is never pruned.
- **Deployment-pinned URLs** are rendered only for a release with a public
  route, and serve only while that release is running (live, or restored).
- **Failure compensation.** A failed candidate's release-labelled objects are
  removed by `delete_release`. A StatefulSet member that no successful release
  of the service has run before (for example the `db` of a first release that
  never became ready) is removed too (`delete_stateful_member`: its
  StatefulSet, Services and environment Secret), so it does not keep
  restarting in the namespace; its PersistentVolumeClaim is retained under the
  data-retention policy above. A CloudNativePG cluster is never removed by
  failure compensation, because its operator owns and would delete its
  storage; it is removed with its service or environment.
- `delete_release` removes Ingresses by listing them by label and deleting
  each by name: the reconciler ClusterRole
  (`infra/kubernetes/platform/rbac.yaml`) grants `delete` but not
  `deletecollection` on Ingresses, so a collection delete would be refused on a
  managed cluster. A unit test checks every collection delete the runtime
  issues against that role.

#### The cloud-provider seam

Everything above is provider-neutral and lives in `runtime/kubernetes.py`.
What differs by cluster sits behind **one interface**, the abstract
`CloudProvider` in `control-plane/rudder_cp/runtime/providers/base.py`. Each
target is a plain in-repo module (`kind.py`, `gke.py`, `eks.py`, `aks.py`);
there is no plugin loading. `runtime/targets.py` turns
`RUDDER_KUBERNETES_TARGET` into a provider in one place, and the control plane
resolves it once at startup and logs the selection, so an unusable target
stops the process before it serves traffic. `Settings` validation also runs the
selected module's `validate_settings` at load time.

| Concern | Kind | GKE | EKS | AKS |
|---|---|---|---|---|
| Status | Verified (local) | Verified (historical, through 2026-08-15); paused | Implemented, not Verified | Implemented, not Verified |
| Cluster auth | operator kubeconfig | mounted ServiceAccount | mounted ServiceAccount | mounted ServiceAccount |
| Image build | Compose BuildKit | Cloud Build (publisher identity) | in-cluster rootless BuildKit, mTLS | in-cluster rootless BuildKit, mTLS |
| Image reference | `repo:sha` on `kind-registry:5000` | Artifact Registry digest | ECR digest | ACR digest |
| TLS | none | cert-manager ClusterIssuer | cert-manager ClusterIssuer | cert-manager ClusterIssuer |
| PostgreSQL backups | MinIO, static S3 keys | GCS via Workload Identity | S3 via EKS Pod Identity | Blob via Entra Workload ID |
| Backup identity binding | none | broker | broker | broker |

See [multi-cloud.md](multi-cloud.md#7-the-cloud-provider-interface) for every
interface member.

#### The backup identity broker

On a managed cloud, CloudNativePG backups use a cloud identity, never a key.
Binding an environment's CloudNativePG ServiceAccount to that identity is an
IAM write, so the control plane does not hold that permission. A separate,
internal-only broker Pod (`control-plane/rudder_cp/backup_broker.py`) does,
and a NetworkPolicy admits only the control plane. It has two routes:

| Route | When the control plane calls it | Cloud effect |
|---|---|---|
| `POST /internal/backup-identities/cloudnativepg` | Before it creates a CloudNativePG `Cluster` whose backups need a cloud identity | GKE: add the Workload Identity member to the backup service account. EKS: create a Pod Identity association to the backup role. AKS: add a federated identity credential to the backup identity. |
| `DELETE /internal/backup-identities/cloudnativepg/{namespace}` | After Kubernetes confirms a deleted environment's namespace is gone | Remove only Rudder's bindings for that namespace. Idempotent; the control plane treats it as best effort and finishes the deletion even if it fails. |

Both routes refuse a namespace that is not a `rudder-` DNS label, or a
ServiceAccount that is not a DNS label, before any cloud call. The broker is
used only when backups are identity-ready (`RUDDER_KUBERNETES_BACKUP_*_IDENTITY_READY`);
Kind has no broker. GKE has no reclaim for a leftover member, AKS reclaims
stale credentials at its 20-per-identity cap, and EKS relies on the delete
call and duplicate checks.

## Network and security boundaries

### Authentication and ownership

GitHub OAuth links a user using GitHub's immutable numeric identity. GitHub App
access handles repository installation flows. Webhooks are separately
authenticated with an HMAC because GitHub does not hold a user session. CLI
browser handoff uses a short-lived authorization record; the browser never
receives the terminal's final bearer token.

Every resource router resolves ownership through the containing project or
environment. This is necessary even in a single-tenant product because it
prevents one authenticated identity from addressing another identity's object
by guessed ID.

### Variables and configuration

Sensitive variable values are encrypted at rest using configured Fernet keys
and redacted in service configuration responses. The graph supports references
between services within an environment, which are resolved in the deployment
path. Secrets are not written into public routing configuration or diagnostic
prompts.

### Kubernetes isolation

Rudder's Kubernetes design replaces a planned WireGuard mesh with native
Services, CoreDNS, namespaces, and NetworkPolicy. Workloads are private by
default; ingress is issued only for a declared public route. The GKE platform
also uses Workload Identity, namespace-scoped RBAC, and separate control-plane
and backup identities. See the [multi-cloud guide](multi-cloud.md) and
[Phase 3](phases/phase-3.md) for the networking decision.

This is isolation between Rudder environments, not a claim of sufficient
isolation for arbitrary hostile multi-tenant workloads.

## Observability and operations

Build logs, runtime logs, instances, and metrics are different data types:

- build logs explain image construction;
- runtime logs come from a local agent or Kubernetes pod log API;
- instances express observed lifecycle/health;
- CPU and memory samples are retained at compacted resolutions.

Operations are durable requested intents (scale, resources, rollout,
rollback, jobs, backup, observability configuration; there is no restart) rather than client-side `kubectl` actions. The
reconciler dispatches them and records their result, making refreshes and
retried requests safe to reason about.

An operation is accepted only when the active runtime will reconcile it;
otherwise the request endpoint answers `422` with the reason instead of
recording intent that would stay `pending` forever. Restoring an immutable
release (`rollback`) is applied on every runtime. Every other kind is applied
only on Kubernetes; the Docker runtime never applies them. Scale, resources,
autoscaling, placement, rollout, jobs, schedules and observability are applied
by a Kubernetes release of the live image: the application release of a
GitHub-imported graph for its members, or the service's own release for a
directly created (standalone) service. That release records
`Deployment.reason = "operations"`, returned by the deployments API and shown
by the web deploy history and `rudder status`. Backup, read replicas and
storage only change a CloudNativePG cluster, so they are reconciled in place
(`services/data_operations.py`, `KubernetesRuntime.reconcile_managed_postgres`)
under the release owner's deploy lock: the cluster is re-rendered with the
same labels a release gives it and waited on until ready, the outcome is
recorded on the operation rows, and no deployment row, image build or route
change happens. With no live release yet, the intent waits for the first one. On Kubernetes only a service the runtime refuses
to release (see the table above) is refused, with that reason. The rule lives
in one predicate, `kubernetes_operations_blocker` in
`services/operation_capabilities.py`, which delegates to
`services/kubernetes_releases.py`. Data operations also need a
catalog-managed PostgreSQL primary with CloudNativePG, and backups a configured
destination. `GET /services/{id}/operations?format=envelope` returns one flag
per dashboard control (`operations_available`, `rollback_available`,
`job_commands_available`, `backup_available`, `read_replicas_available`,
`storage_expansion_available`, `restore_available`) plus `unavailable_reasons`,
derived from the same table, and the web Operations panel disables or hides
each control and shows the reason. Intent accepted before this rule (or before
a runtime switch) is failed by the worker with the same reason, so it no longer
waits forever or redeploys an imported Docker app on every tick.

### Fleet status

`GET /nodes` computes liveness and instance counts on every read; nothing is
rewritten in the database:

- `effective_status` is `stale` when the stored status is healthy but the last
  heartbeat is older than `RUDDER_NODE_HEARTBEAT_STALE_SECONDS` (default 30 s)
  or never arrived. A stale node is never shown healthy.
- `role` is `workload_host` for a Docker agent under the Docker runtime,
  `local_agent` for a Docker agent under the Kubernetes runtime, and
  `accounting_only` for the virtual node a managed cluster (GKE, EKS, AKS) uses.
  Under `RUDDER_RUNTIME=kubernetes` workloads run as Pods the cluster schedules,
  never on the agent; on Kind the agent's node row only anchors `Instance`
  accounting for those Pods (`Instance.node_id` is still required).
- `instances` and `current_instance_count` include only current instances: a
  status of starting, healthy, unhealthy or draining on a live or deploying
  release. Under Kubernetes the row must also be a Kubernetes release: of a
  GitHub-imported graph, or of a standalone service (recorded with its member
  name), so Docker-era rows left on the agent are history.
  `historical_instance_count` counts the rest. `healthy_instance_count` is 0 on
  a Docker workload host that is not effectively healthy, because nothing has
  confirmed its containers since the heartbeats stopped.

The instance statuses those counts read are observed, never assumed
(`services/monitor.py`). Docker containers are inspected through their node
agent. Under `RUDDER_RUNTIME=kubernetes` the worker checks every instance of a
live Kubernetes release through the cluster API (read-only) on every tick,
including the first tick after a control-plane start:

- environment namespace gone → `stopped`;
- a Pod of the member (by recorded Pod UID, or by its release's
  `rudder.workload` / `cnpg.io/cluster` label after Kubernetes replaced it) →
  `healthy` if one is Ready, otherwise `unhealthy`;
- no Pod but its Deployment, StatefulSet or CloudNativePG Cluster exists →
  `healthy` when scaled to zero, otherwise `unhealthy`;
- no Pod and no workload → `stopped`.

Instances of a release that is no longer live (`superseded` or `failed`) and
not yet `stopped`, such as rows recorded `healthy` before superseded releases
were stopped, are settled on the same tick: `healthy` or `unhealthy` only
while Pods of that release's own `rudder.workload` exist, otherwise `stopped`.
A retained rollback target has zero replicas, and a shared StatefulSet or
CloudNativePG Pod belongs to the live release, so neither keeps an old row
healthy. A `draining` or `starting` row of such a release only ever moves to
`stopped`, and only the status of these history rows changes. Releases still
queued, building or deploying are never read. The runtime-log collector
(`services/runtime_logs.py`) reads only instances of the live release.

Rows are updated, never deleted, so release history survives. An unreachable
cluster or a failed listing changes nothing. The control plane no longer
resets Kubernetes instances to healthy at start; a row stopped in error returns
to healthy only when its Pods are observed Ready.

Database backup is an operation; database restore is not. `POST
/services/{id}/operations/data/restore` always answers `422`, because Rudder
has no recovery-cluster cutover. Point-in-time recovery from a
Rudder-configured backup is proven on Kind by driving CloudNativePG directly
(see [Phase 3](phases/phase-3.md#database-restore-drill-2026-12-21)).

Eligible Kubernetes application workloads also support autoscaling intent. The
runtime reconciles that intent as a `HorizontalPodAutoscaler`, leaving the HPA
as the sole replica controller. This does not add Docker autoscaling, provision
a GKE cluster/node autoscaler, or guarantee that the cluster has spare
capacity.

## Cloud foundations

Each cloud has its own Terraform root, and Terraform is the source of truth
for that foundation. Rudder uses **attach mode** everywhere: it owns
environment namespaces and workloads but does not create, upgrade, or delete a
cluster or its node pools itself.

| Root | Foundation | Status | Runbook |
|---|---|---|---|
| `infra/gcp/terraform` | VPC, private regional GKE Standard cluster, Artifact Registry, build and backup buckets, service accounts, IAM, DNS | Verified (historical, through 2026-08-15); paused for cost | [GKE operations](gke-operations.md) |
| `infra/aws/terraform` | VPC, EKS, ECR, S3 backups, IAM roles with Pod Identity associations, Secrets Manager, Route 53 | Implemented, not Verified | [EKS operations](eks-operations.md) |
| `infra/azure/terraform` | VNet, AKS, ACR, Blob backups, user-assigned identities, Key Vault, Azure DNS | Implemented, not Verified | [AKS operations](aks-operations.md) |

Portable in-cluster components include ingress-nginx, cert-manager,
ExternalDNS, External Secrets, CloudNativePG, the Rudder control plane, and the
backup identity broker. EKS and AKS also run the portable rootless BuildKit
component in `infra/kubernetes/buildkit/` (namespace `rudder-build`, on the
`workloads` pool, mTLS only); GKE keeps Cloud Build. Provider-specific
components stay at the edge: load balancing, the registry, object storage, DNS,
and workload identity. Each cloud has a read-only leftovers check
(`scripts/gcp-leftovers.sh`, `scripts/aws-leftovers.sh`,
`scripts/azure-leftovers.sh`) to confirm that nothing still bills after
teardown. CI runs `terraform fmt`, `init -backend=false`, and `validate` on
all three roots with Terraform 1.9.8; that proves syntax and provider schema,
not a working cloud. The exact budget/capacity caveats belong in the Phase 4 and
[multi-cloud guide](multi-cloud.md) documents.

## Deliberate boundaries

Rudder does not presently promise teams/RBAC, billing, Docker or cluster/node
autoscaling, multi-region routing, an HA control plane, a serverless execution
model, a product database-restore API, or hardened SaaS multitenancy.
Workload-level HPA reconciliation is implemented only for eligible Kubernetes
applications. Rudder ships AWS and Azure foundations and providers, but they
are Implemented, not Verified: nothing has run on either cloud. An operator
applies a foundation; Rudder never provisions a cloud itself. Those boundaries
are explicit rather than hidden limitations. See
[conclusion.md](conclusion.md) and [multi-cloud.md](multi-cloud.md).

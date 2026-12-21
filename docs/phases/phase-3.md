# Phase 3 — Kubernetes runtime contract, Kind acceptance, and isolation

> **Evidence status:** implemented, unit-tested, and re-verified live on a
> fresh Kind cluster on 2026-12-20
> ([evidence](../evidence/kind-local-2026-12-20.md)) and again on 2026-12-21
> with a database restore drill
> ([evidence](../evidence/kind-local-2026-12-21.md)); directly created
> services (no GitHub import) were verified the same day
> ([evidence](../evidence/kind-local-2026-12-21-standalone.md)). Kind is an acceptance
> environment, not production; this document does not convert local results
> into a production claim.

## Goal and plan

Phase 3 moved the production-runtime design from individual Docker hosts to
Kubernetes without discarding Rudder's product model. Rudder still owns GitHub
imports, deployment records, domains, rollback intent, and the service graph;
Kubernetes owns Pod scheduling and private service networking.

The planned proof was a disposable Kind cluster and local registry bridge that
could import a Compose repository, build an immutable image, render an isolated
environment, make only the public app reachable, and retain the old public
revision on candidate failure. The consolidated design is recorded here and in
the [architecture guide](../architecture.md), supported by the Kubernetes
runtime implementation and tests.

## Resource translation design

Each Rudder environment maps to a namespace derived from its identifier.
Within it, the adapter translates the service catalog as follows:

| Rudder intent | Kubernetes primitive | Reason |
| --- | --- | --- |
| stateless app/worker/realtime/scheduler | Deployment | rolling readiness, replicas, resource limits |
| managed database/cache/broker | StatefulSet + PVC (or later CNPG for Postgres) | stable identity and data lifecycle |
| private dependency | ClusterIP Service + CoreDNS name | no public host port or ad-hoc mesh |
| explicitly public app | Ingress/Gateway route | controlled public surface |
| configuration and secrets | ConfigMap and Secret | per-environment configuration boundary |

The adapter applies CPU/memory requests and limits, probes, rolling-update
rules, HPA bounds, Jobs/CronJobs under allowlisted controls, node selectors and
placement preferences, and a PodDisruptionBudget where appropriate. Runtime
logs and pod resource metrics are collected through the Kubernetes API and
presented through Rudder's logs/metrics surfaces.

## Environment isolation model

An environment namespace is not merely an organisational label. It is paired
with a ResourceQuota, LimitRange, default-deny NetworkPolicy, controlled
ingress, and workload ServiceAccount/RBAC. Private services use Kubernetes DNS
such as `postgres.<namespace>.svc.cluster.local`; public exposure requires an
explicit public service. A workload identity has no broad Kubernetes token
privileges. The verifier includes guardrails and probes for cross-namespace
network isolation and quota behaviour.

This replaced the planned WireGuard mesh. The
[architecture guide](../architecture.md) explains why: CoreDNS, ClusterIP,
namespaces, and NetworkPolicy solve the same
problem on GKE/EKS/AKS with fewer peer/key/IP lifecycles to operate. The Phase 2
Docker path remains a lab; cross-host private Docker networking is not claimed.

## Rollout, rollback, and deletion logic

Rudder creates a release-qualified candidate workload and waits for Kubernetes
readiness before routing traffic. A stable route represents the environment's
current release; release-qualified routes can preserve permanent deployment
URLs. Failures remove candidate stateless resources, retain the old route and
mark the deployment failed. The subsequent audit hardened partial-route
compensation and ensured failure cleanup runs even if `runtime.apply` fails
before all local flags are set. Stateful data is intentionally retained rather
than casually deleted by release cleanup.

Rollback re-points a known healthy immutable release rather than rebuilding the
current Git branch. This is why deployment history contains image identity, not
just source branch names. Since #174 a superseded release is stopped (scaled to
zero) and kept as a rollback target, so a rollback scales it back up and waits
for readiness before the route moves; see
[Architecture: release lifecycle](../architecture.md#release-lifecycle-stopped-rollback-targets-and-retention).

Since #168 the same rules apply to services created directly (a repository,
Docker-image or catalog database service), released on their own in the
environment namespace; nothing on the Kubernetes runtime is sent to a Docker
node agent.

## Challenges and solutions

| Challenge | Treatment |
| --- | --- |
| Compose has public and private components | Compose import records roles; only an explicitly public app receives an ingress. |
| Kubernetes readiness can be mistaken for product success | Deployment status, health/readiness, instance accounting, and route promotion are sequenced; a desired replica is not displayed healthy merely because it was requested. |
| Partial API failures leave routes/resources inconsistent | Deploy compensation deletes candidate releases and restores/reconciles routes; tests exercise apply and cleanup paths. |
| State deletion risks workload data | Stateful PVC deletion is structurally restricted; explicit lifecycle controls are required. |
| Local cluster differs from production | Kind validates translation and failure semantics; GKE validates registry identity, TLS, durable backup, IAM, and operations. |

## Local cloud/cost perspective

Kind and a local registry minimise development cost and make repeatable tests
possible, but their laptop CPU/memory and networking do not model production
capacity, DNS delegation, workload identity, durable object storage, or a cloud
load balancer. The `make verify-kind` path is therefore an acceptance harness,
not a billing or resilience benchmark. A memory-saturated pre-existing Kind
cluster can legitimately block live verification; no workload is deleted merely
to make a test appear green.

## Evidence and remaining limits

Automated runtime, deployment, namespace, logs, metrics, and verifier tests
cover manifest translation, readiness, candidate cleanup, namespace teardown,
and observation. The project also added a public namespace-removal wrapper,
namespace derivation helper, and defensive verifier handling after audit.

### Live Kind loop (2026-12-20 refresh)

`make kind-up`, `make kind-control-plane`, and `make verify-kind` were re-run
on a fresh Kind v1.37 cluster (arm64). Six drifts were found and fixed. Each
was confirmed from cluster logs or events before it was changed:

| Drift | Root cause | Fix |
| --- | --- | --- |
| Verifier refused the cluster immediately | It looked for `calico-node` in `calico-system` (operator layout); `bootstrap.sh` applies `calico.yaml`, which runs it in `kube-system` | Verifier accepts either namespace; a cleanup 404 no longer masks the real error |
| CNPG `initdb` timed out dialing `10.96.0.1:443` | `verify-kind` ran on the host without `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR`, so the environment NetworkPolicy had no API-server egress | `make verify-kind` discovers the endpoint like `kind-control-plane` and passes the local MinIO backup target |
| WAL archiving hung, so no backup completed and Pod shutdown stalled | The adapter rendered a CNPG backup-egress policy only for GCS; with Calico enforcing, the S3/MinIO target was denied | `apply_cloudnative_postgres` now renders `<cluster>-backup-egress` for S3 targets too: CNPG Pods only, TCP to the endpoint's port only |
| First managed-PostgreSQL release timed out on a fresh cluster | CNPG 1.26.3's default operand image `ghcr.io/cloudnative-pg/postgresql:18.1-system-trixie` (~274MB) took over four minutes to pull on a cold node, longer than the readiness window | `bootstrap.sh` pre-pulls that image into the Kind node once, pinned with the operator |
| Replica never created after a storage increase | Kind's `standard` (local-path) StorageClass lacks `allowVolumeExpansion`; the API rejected CNPG's PVC resize and reconciliation stopped | `bootstrap.sh` enables expansion on that local class (local-path volumes are not size-enforced) |
| Verifier probes and teardown were stale | Ingress check predated permanent `d-<release>` deployment hosts; isolation probe selected `rudder.workload=web` and targeted a non-existent `web` Service (a DNS failure would have read as a denial); namespace deletion idled behind controller backoff | Check routes by backend; probe the live Service ClusterIP with a same-namespace positive control; drain workloads before deleting the namespace |

The refreshed run proves: web, worker, CNPG PostgreSQL, and Redis ready; the
public ingress returns 200; only web is routed; quota admission rejects an
over-limit Pod; cross-namespace traffic is denied while same-namespace traffic
succeeds; a CNPG physical backup completes into MinIO `rudder-backups`; an
immutable rollback re-points the Ingress without a rebuild; and a broken
candidate fails while the live URL keeps serving.

The 2026-12-20 run did not prove a restore *from* the MinIO backup; its
"restore" check is an immutable release rollback. The 2026-12-21 run closes
that gap for local Kind (next section).

### Database restore drill (2026-12-21)

**Rudder has no product database-restore feature.** The API accepts a typed
`POST /services/{id}/operations/data/restore` request only to refuse it (422),
`restore_available` is always `false`, and the operation reconciler marks any
`RESTORE` intent degraded with "restore requires a dedicated recovery-cluster
cutover and is not enabled". The refusal message previously claimed restore
was waiting for an object-storage backend; it now states the real reason (no
recovery-cluster cutover). Status: backups **Implemented** and **Verified**
on Kind; restore as a product feature **Planned**.

`make verify-kind` now proves that the backups Rudder configures are
recoverable, by driving CloudNativePG directly (status: **Verified on Kind**,
[evidence](../evidence/kind-local-2026-12-21.md)):

1. Write marker row A to the live primary, take a fresh `Backup`, then write
   row B (reachable only by WAL replay), pick a recovery target time, write
   row C, call `pg_switch_wal()`, and wait until `pg_stat_archiver` reports
   that segment archived.
2. Create a scratch `Cluster` named `postgres-restore-<suffix>` in the **same
   default-deny environment namespace** with `bootstrap.recovery` and
   `recoveryTarget.targetTime`. Its `externalClusters` entry is the runtime's
   own `barmanObjectStore` block (`cloudnative_postgres_object_store`), plus
   `serverName: postgres`.
3. Give it egress with the runtime's own backup-egress policy
   (`apply_cloudnative_postgres_backup_egress`, selected by
   `cnpg.io/cluster=<scratch name>`). Without it the recovery Job could not
   reach MinIO.
4. Require rows A and B and the absence of row C in the recovered cluster,
   then delete the scratch cluster and its policy and wait for its Pods and
   PVCs to go.

The runtime refactor behind this is behaviour-preserving: the backup-egress
rules and the object-store block were extracted from `apply_cloudnative_postgres`
so a recovery cluster can reuse them. Unit tests cover both, as well as the
pure verifier helpers.

Two CNPG 1.26.3 details matter for any future product restore:

- `targetTime` given in RFC 3339 UTC (`...T18:57:17Z`) is rewritten as
  `2026-12-20 18:57:17.000000Z`. PostgreSQL 18 rejects this value
  (`invalid value for parameter "recovery_target_time"`), so the recovery Job
  exits before replay. A PostgreSQL-format value with a numeric offset
  (`2026-12-20 19:10:09+00`) works.
- `serverName` must name the source cluster. barman-cloud stores objects under
  `<destinationPath>/<serverName>/`.

A product restore would need more than this drill: an API that selects a
backup or time, a recovery cluster per request, the GKE backup-identity broker
binding for the recovery cluster's ServiceAccount, a verified cutover of the
`postgres` Service (a selector for the cluster's primary Pods) and app credentials, and
retention of the old cluster until the operator confirms. None of this is
implemented.

Still not proven locally: a product-driven restore and cutover, and anything
cloud-specific (Workload Identity, IAM, real GCS). GKE production evidence is
documented in Phase 4.

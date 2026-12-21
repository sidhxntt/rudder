# Local Kind evidence: directly created services — 2026-12-21

> **Evidence boundary:** one free, local run of `make verify-kind-standalone`
> on 2026-12-21 (UTC 06:40:52–06:41:53) against the existing local Kind
> cluster. It proves that services created without a GitHub import deploy and
> operate on the Kubernetes runtime on Kind. It is not production, capacity,
> durability or cloud evidence. GKE, EKS and AKS are not verified for directly
> created services. The imported-graph runs are
> [2026-12-20](kind-local-2026-12-20.md) and [2026-12-21](kind-local-2026-12-21.md).
> The product path end to end is in the [2026-12-21 e2e runs](kind-local-2026-12-21-e2e.md).

## Environment under test

The cluster and Compose stack recorded in the
[2026-12-21 note](kind-local-2026-12-21.md#environment-under-test) were reused
as they were (Kubernetes v1.37.0 `kindest/node`, Calico, ingress-nginx,
CloudNativePG 1.26.3, MinIO on the `kind` network). Nothing was recreated, and
other workloads on the cluster were only read: the verifier creates one fresh
namespace named after a new environment ID and deletes only that namespace.
kind v0.33.0, kubectl client v1.36.1, the verifier ran on the host from the
feature branch's worktree with CPython 3.13 via `uv`. Cloud resources: none.

## What the verifier does

`control-plane/scripts/verify_kind_standalone.py` (no GitHub import row exists
anywhere in its catalogue):

1. Creates a project and environment, a Docker-image service `whoami`
   (`traefik/whoami:v1.10.1` as `build_config.managed_image`, port 80) through
   `services.create_service` (the code behind `POST
   /environments/{id}/services`), and a Postgres template through
   `provision_database_template` (behind `POST
   /environments/{id}/database-templates/postgres`). `whoami` gets
   `DATABASE_URL=${{postgres.DATABASE_URL}}`.
2. Queues each deploy after the same refusal check the deploy endpoint makes and
   runs `run_deployment` with the real Kubernetes adapter. The Docker agent is
   `object()`, so any use of it would fail the run.
3. Checks the CloudNativePG cluster and the private `postgres` Service, the
   public Ingress over `127.0.0.1:80`, that only `whoami` is routed, and the
   namespace guardrails.
4. Runs a token-less Pod in the namespace: `pg_isready -h postgres -p 5432`
   and `wget http://whoami/`.
5. Requests a scale to 2 replicas through the operations service layer, lets
   the worker functions queue the reconciliation release, runs it, and checks 2
   ready replicas and a healthy operation.
6. Requests a backup of the template (MinIO configured by the Make target),
   runs the reconciliation release, and checks the operation is healthy.
   (This run predates #174. Since then a backup is applied in place on the
   CloudNativePG cluster without re-releasing the application, and the
   verifier expects that; this record has not been re-run since.)
7. Deletes `whoami` through `services.delete_service` and checks its
   Deployments, Services and Ingresses are gone while the Postgres cluster
   remains, then deletes the namespace.

## Command and decisive output

```bash
RUDDER_VERIFY_KIND_TIMEOUT_SECONDS=600 make verify-kind-standalone   # exit 0, 61 s
```

```text
Kind API-server endpoint: 172.20.0.3/32, port 6443
[verify-kind-standalone] ok: Calico calico-node is ready (NetworkPolicy is enforced)
[verify-kind-standalone] ok: created project kind-standalone-3adcb475: whoami (traefik/whoami:v1.10.1) and a postgres template, no GitHub import
[verify-kind-standalone] ok: postgres template LIVE (e4660dbe-6bc8-4643-9549-0e51f8e242ec) as CloudNativePG cluster 'postgres' in rudder-304c16eaa799
[verify-kind-standalone] ok: whoami LIVE (5f87ea83-8bc5-49cc-bbb5-09910e3bad81) in rudder-304c16eaa799
[verify-kind-standalone] ok: public ingress http://whoami.standalone-3adcb475.localhost returned 200 via 127.0.0.1:80 (Hostname: whoami-5f87ea83-794ccd7f5f-sqvqs)
[verify-kind-standalone] ok: only whoami has Ingress routes; postgres has none
[verify-kind-standalone] ok: ResourceQuota, LimitRange, default-deny NetworkPolicy, workload SA present
[verify-kind-standalone] dns: rudder-304c16eaa799/rudder-name-probe-3adcb475: pg_isready -h postgres -> accepting; wget http://whoami/ -> 200
[verify-kind-standalone] ok: a Pod in the namespace reached postgres:5432 and http://whoami/ by service name
[verify-kind-standalone] ok: scale operation reconciled through whoami's own release whoami-eb343b27: 2 ready
[verify-kind-standalone] ok: backup operation on the postgres template completed (CNPG Backup to MinIO)
[verify-kind-standalone] ok: deleting whoami removed its Deployments, Services and Ingresses; postgres kept
kind standalone verification passed: rudder-304c16eaa799
```

## Earlier attempts in the same session

Two earlier runs are recorded because they changed the code:

- The first stopped at the service-name probe. The `postgres` Service was an
  `ExternalName` to the bare `postgres-rw`, which cluster DNS answers with an
  unqualified CNAME that never resolves, so `postgres:5432` (the host in every
  template's `DATABASE_URL`, and in the same imported add-on) did not connect.
  The member's stable Services now select the CloudNativePG primary and replica
  Pods (`cnpg.io/instanceRole`) directly.
- The second passed every Kubernetes step, including the backup, and stopped
  after deleting `whoami` because the host-side verifier let Rudder's Traefik
  re-render write to the container path `/traefik/dynamic`. The verifier now
  keeps that directory in its scratch space.

Both runs removed their own namespace; the cluster's other namespaces were
unchanged before and after each run.

## Not proven here

- GKE, EKS, AKS: the digest rule for Docker-image services is unit-tested only.
- A repository (BuildKit-built) standalone service on Kind: the build step is
  the same one imported apps use and is unit-tested; this run used a Docker
  image.
- Redis and MySQL templates on Kind: unit-tested renderings only.
- Rollback of a standalone service on Kind: unit-tested only.

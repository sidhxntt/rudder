# Local Kind loop evidence — 2026-12-20

> **Evidence boundary:** this page records one free, local run of the Phase 3
> Kind acceptance loop on 2026-12-20. It shows that the Kubernetes runtime
> contract works end to end on a disposable laptop cluster. It is not
> production, capacity, durability, or cloud evidence. GKE evidence lives in
> [Phase 4 controlled-beta evidence](phase-4-controlled-beta.md).

## Environment under test

| Item | Value |
| --- | --- |
| Date | 2026-12-20 (UTC run window 17:58–18:15) |
| Host | Apple Silicon Mac, arm64, macOS (Darwin 27.0.0) |
| Docker | Docker Desktop, engine 29.9.3, 15 CPUs, 9.7 GiB memory |
| kind | v0.33.0 (go1.27.1 darwin/arm64) |
| kubectl | client v1.36.1 |
| Kubernetes | v1.37.0 (`kindest/node:v1.37.0`), containerd 2.3.4, node arch arm64 |
| Python (verifier) | CPython 3.13 via `uv` |
| Cloud resources | none; zero cloud cost |

Pinned components, all running natively on arm64:

| Component | Pin | Source |
| --- | --- | --- |
| Calico (sole CNI, enforces NetworkPolicy) | v3.29.1 `calico.yaml` manifest | `infra/kind/bootstrap.sh` |
| ingress-nginx | controller-v1.12.1 (Kind provider manifest) | `infra/kind/bootstrap.sh` |
| metrics-server | v0.7.2 | `infra/kind/bootstrap.sh` |
| CloudNativePG | 1.26.3 (`release-1.26/releases/cnpg-1.26.3.yaml`) | `infra/kind/bootstrap.sh` |
| CNPG PostgreSQL operand | `ghcr.io/cloudnative-pg/postgresql:18.1-system-trixie` (operator default, pre-pulled) | `infra/kind/bootstrap.sh` |
| MinIO / mc | `RELEASE.2025-04-22T22-12-26Z` / `RELEASE.2025-04-16T18-13-26Z` | `docker-compose.kind.yml` |
| Local registry | `registry:2`, in-network `kind-registry:5000` | `docker-compose.dev.yml` |

All pinned manifest URLs still resolved, so no pin was changed.

Port note: macOS AirPlay Receiver (`ControlCenter`) listens on host port 5000.
`bootstrap.sh` already handles this by publishing the registry on host port
**5001** (`RUDDER_REGISTRY_PORT` overrides it). Kind and BuildKit keep using
`kind-registry:5000` inside Docker networks, so nothing else is affected.

```text
host port 5000 is occupied; publishing the local registry on 5001
rudder-registry-1 | registry:2 | 0.0.0.0:5001->5000/tcp
```

## Commands run

The recorded run started from a deleted cluster:

```bash
make kind-down            # 18:08:01Z -> 18:08:03Z  exit 0
make kind-up              # 18:08:03Z -> 18:11:22Z  exit 0
make kind-control-plane   # 18:11:22Z -> 18:11:34Z  exit 0
make verify-kind          # 18:11:34Z -> 18:15:22Z  exit 0
```

`kind-control-plane` started the Docker control plane against Kind:

```text
control-plane runtime= kubernetes registry= kind-registry:5000 pg_operator= cloudnativepg s3_backup_configured= True
```

Decisive `make verify-kind` output, verbatim:

```text
[verify-kind] ok: Calico calico-node is ready (NetworkPolicy is enforced)
[verify-kind] ok: release LIVE in rudder-9f4f993f688f: web, worker, postgres, redis ready
[verify-kind] ok: public ingress http://web.production.localhost returned 200 via 127.0.0.1:80
[verify-kind] ok: only the web workload has Ingress routes
[verify-kind] ok: ResourceQuota, LimitRange, default-deny NetworkPolicy, workload SA present
[verify-kind] ok: workload ServiceAccount has no RBAC grants
[verify-kind] ok: ResourceQuota rejected an over-limit Pod
[verify-kind] isolation: rudder-9f4f993f688f -> http://10.96.128.161:80/ exit=0 (allowed); rudder-isolation-probe-c6d9eb2f -> http://10.96.128.161:80/ exit=1 (denied)
[verify-kind] ok: cross-namespace request to the web Service was denied
[verify-kind] ok: app replica/resource/placement/observability controls applied
[verify-kind] ok: HPA, CronJob and one-off Job controls applied
[verify-kind] ok: CNPG read replica and storage expansion applied; physical backup completed
[verify-kind] ok: immutable rollback re-pointed the stable Ingress without a rebuild
[verify-kind] ok: broken candidate FAILED, live URL still 200, candidate cleaned up
kind end-to-end verification passed: http://web.production.localhost
```

After the run, no `rudder-*` namespaces remained. The verifier drains and
deletes its own disposable namespaces.

## What was proven

- [x] **Web, worker, PostgreSQL, and Redis ready.** The verifier requires a
  `LIVE` deployment with instances for all four Compose services. Captured
  during the run (`kubectl -n rudder-9f4f993f688f get pods`):

  ```text
  postgres-1                        1/1     Running     0          11s
  postgres-1-initdb-wll4n           0/1     Completed   0          25s
  redis-0                           1/1     Running     0          26s
  web-1581f368-75fc9649db-j88jw     1/1     Running     0          26s
  worker-1581f368-f9895cc6c-d55h2   1/1     Running     0          26s
  ```

  PostgreSQL is a CloudNativePG `Cluster`. The managed-PostgreSQL step then
  scaled it to two instances (`postgres-2 1/1 Running`) and expanded its
  storage request to 2048Mi.

- [x] **A broken candidate leaves the live URL serving.** The verifier deploys
  `localhost:5000/rudder-does-not-exist:never` with a 12s readiness window.
  The deployment must end `FAILED`, `http://web.production.localhost` must
  still return 200, and the candidate Deployment must be gone. The candidate
  observed mid-run:

  ```text
  web-533e990b replicas=/2 image=localhost:5000/rudder-does-not-exist:never
  ```

- [x] **A CNPG backup lands in MinIO (`rudder-backups`).** The `Backup` CR
  completed:

  ```text
  postgres-backup-57f47f37-… phase=completed method=barmanObjectStore dest=s3://rudder-backups/rudder/rudder-9f4f993f688f/postgres backupId=20261220T181253 started=2026-12-20T18:12:53Z stopped=2026-12-20T18:12:59Z
  ```

  Objects confirmed independently with `mc ls --recursive
  local/rudder-backups/rudder/rudder-9f4f993f688f/` (excerpt):

  ```text
  1.4KiB postgres/postgres/base/20261220T181253/backup.info
   32MiB postgres/postgres/base/20261220T181253/data.tar
  2.6MiB postgres/postgres/wals/0000000100000000/000000010000000000000001.gz
  ```

- [x] **The immutable restore check passes.** `_assert_immutable_kubernetes_restore`
  queues a `ROLLBACK` operation to a superseded deployment. It asserts that the
  target becomes `LIVE` again, that the stable `route-web` Ingress backend is
  that release's `web-<id>` Service (re-pointed, not rebuilt), and that the
  public URL still returns 200.

- [x] **Cross-namespace traffic is denied by NetworkPolicy.** Calico is the
  sole CNI, and `calico-node` is checked Ready first. The probe targets the
  live web Service ClusterIP directly, so a DNS failure cannot count as a
  denial. A Pod in the environment namespace reaches it (`exit=0`); the same
  request from a fresh foreign namespace fails (`exit=1`). The environment
  policy observed during the run (abridged):

  ```text
  podSelector: {}  policyTypes: [Ingress, Egress]
  ingress from: rudder.environment=<env>, kubernetes.io/metadata.name=ingress-nginx, cnpg-system/cloudnative-pg:8000
  egress to:    rudder.environment=<env>; kube-system :53 TCP/UDP; 172.20.0.6/32 :6443 TCP (API server, for CNPG)
  postgres-backup-egress: podSelector cnpg.io/cluster=postgres, egress TCP :9000 only
  ```

Also proven by the same run: ingress-nginx serves only the web workload, on
the stable host and a release-qualified `d-<release>.localhost` host. Other
checks: ResourceQuota admission rejects a 5-CPU Pod; the workload
ServiceAccount has no RBAC bindings and no token automount; app scale,
resources, PDB, and Prometheus annotations apply; HPA, a CronJob, and a
one-off Job reconcile.

## Not proven

- Restoring a database **from** the MinIO backup, either as a full recovery or
  point-in-time recovery. The "restore" check above is an immutable release
  rollback, not a data restore.
- That a release imported through the dashboard or GitHub App and built by
  BuildKit deploys on Kind. `kind-control-plane` started the Docker control
  plane with the Kubernetes runtime, but this run did not trigger a UI or
  GitHub deployment. The verifier uses a recorded immutable image and calls
  `run_deployment` directly.
- Anything cloud-specific: GCS backups, Workload Identity, TLS, DNS, load
  balancers, quota, or multi-node scheduling and drain.

## Drift found and fixed in this refresh

Each fix followed a root cause confirmed from logs, events, or a direct probe:

1. The verifier looked for `calico-node` in `calico-system`, but bootstrap's
   `calico.yaml` runs it in `kube-system` (`daemonsets.apps "calico-node" not
   found`). It now accepts either layout.
2. `make verify-kind` did not pass the API-server endpoint, so CNPG `initdb`
   looped on `dial tcp 10.96.0.1:443: i/o timeout`. The Makefile now passes the
   endpoint the same way `kind-control-plane` does, plus the local MinIO target.
3. With Calico enforcing, there was no egress to MinIO. The archiver hung on
   `barman-cloud-check-wal-archive --endpoint-url http://minio:9000`. TCP to
   minio:9000 timed out from the environment namespace but succeeded from an
   unrestricted one. The runtime now renders `<cluster>-backup-egress` for S3
   targets as well as GCS: CNPG Pods only, endpoint port only. A unit test was
   added.
4. Kind's `standard` StorageClass rejected CNPG's PVC resize (`only dynamically
   provisioned pvc can be resized and the storageclass that provisions the pvc
   must support resize`), so the replica was never created. Bootstrap now
   enables expansion on that local-path class.
5. On a cold node, the CNPG operand image took over four minutes to pull
   (`PodInitializing` 18:02:29Z to ~18:06:40Z in an earlier fresh attempt).
   That exceeded the readiness window. Bootstrap now pre-pulls it.
6. Several verifier checks were stale:
   - The ingress check predated permanent `d-<release>` hosts.
   - The isolation probe selected `rudder.workload=web` and targeted a
     non-existent `web` Service.
   - The guardrail check rejected the legitimate API-server `/32` egress rule.
   - Teardown waited only 60s while the namespace controller backed off. One
     run went idle for about 3.5 minutes after its last Pod was gone.

   All four checks are now corrected and unit-tested where pure.

The control-plane gate passed after these changes:
`uv run ruff check .` (clean) and `uv run pytest -q` (629 passed, 2 skipped).

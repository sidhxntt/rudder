# Local Kind loop evidence — 2026-12-21

> **Evidence boundary:** this page records one free, local run of the Phase 3
> Kind acceptance loop on 2026-12-21 (IST; UTC 2026-12-20). It adds the first
> proof that a database can be recovered from the backups Rudder configures.
> It is not production, capacity, durability, or cloud evidence. GKE evidence
> lives in [Phase 4 controlled-beta evidence](phase-4-controlled-beta.md). The
> previous run is [2026-12-20](kind-local-2026-12-20.md). The product path end
> to end is in the [2026-12-21 e2e runs](kind-local-2026-12-21-e2e.md).

**Rudder has no product database-restore feature.** The restore endpoint
(`POST /services/{id}/operations/data/restore`) always returns 422,
`restore_available` is always `false`, and a `RESTORE` operation is marked
degraded ("restore requires a dedicated recovery-cluster cutover and is not
enabled"). The drill below drives CloudNativePG directly, using the runtime's
own object-store and backup-egress rendering. See
[Phase 3: Database restore drill](../phases/phase-3.md#database-restore-drill-2026-12-21)
for what a product restore would still need.

## Environment under test

| Item | Value |
| --- | --- |
| Date | 2026-12-21 IST (UTC run window 2026-12-20 19:17–19:37) |
| Host | Apple Silicon Mac, arm64, macOS 27.0.1 (Darwin 27.0.0) |
| Docker | Docker Desktop, engine 29.9.3, 15 CPUs, 9.7 GiB memory |
| kind | v0.33.0 (go1.27.1 darwin/arm64) |
| kubectl | client v1.36.1 |
| Kubernetes | v1.37.0 (`kindest/node:v1.37.0`), containerd 2.3.4, node arch arm64 |
| Python (verifier) | CPython 3.13 via `uv` |
| Cloud resources | none; zero cloud cost |

Pinned components are unchanged from the
[2026-12-20 note](kind-local-2026-12-20.md#environment-under-test): Calico
v3.29.1, ingress-nginx controller-v1.12.1, metrics-server v0.7.2,
CloudNativePG 1.26.3 with operand
`ghcr.io/cloudnative-pg/postgresql:18.1-system-trixie`, MinIO
`RELEASE.2025-04-22T22-12-26Z`, and `registry:2` on host port 5001. Inside the
operand, barman-cloud is 3.17.0.

## Commands run

The stale cluster and Compose stack from the previous session were removed
first (`make kind-down`, then `docker compose -f docker-compose.dev.yml -f
docker-compose.kind.yml down` from the old worktree). The recorded run then
started from a deleted cluster:

```bash
make kind-down            # 19:17:57Z -> 19:18:33Z  exit 0
make kind-up              # 19:18:33Z -> 19:27:06Z  exit 0  (operand pre-pull was slow)
make kind-control-plane   # 19:27:06Z -> 19:29:24Z  exit 0
make verify-kind          # 19:29:24Z -> 19:34:57Z  exit 0
```

Decisive `make verify-kind` output, verbatim:

```text
[verify-kind] ok: Calico calico-node is ready (NetworkPolicy is enforced)
[verify-kind] ok: release LIVE in rudder-2473e5680c98: web, worker, postgres, redis ready
[verify-kind] ok: public ingress http://web.production.localhost returned 200 via 127.0.0.1:80
[verify-kind] ok: only the web workload has Ingress routes
[verify-kind] ok: ResourceQuota, LimitRange, default-deny NetworkPolicy, workload SA present
[verify-kind] ok: workload ServiceAccount has no RBAC grants
[verify-kind] ok: ResourceQuota rejected an over-limit Pod
[verify-kind] isolation: rudder-2473e5680c98 -> http://10.96.22.126:80/ exit=0 (allowed); rudder-isolation-probe-973b041f -> http://10.96.22.126:80/ exit=1 (denied)
[verify-kind] ok: cross-namespace request to the web Service was denied
[verify-kind] ok: app replica/resource/placement/observability controls applied
[verify-kind] ok: HPA, CronJob and one-off Job controls applied
[verify-kind] ok: CNPG read replica and storage expansion applied; physical backup completed
[verify-kind] restore: backup postgres-restore-drill-973b041f completed; WAL 000000010000000000000007 archived (last_archived_wal=000000010000000000000007); recovery targetTime=2026-12-20 19:31:58+00
[verify-kind] restore: rudder-2473e5680c98/postgres-restore-973b041f ready in 45s; rows=['before-backup-973b041f', 'after-backup-973b041f']; excluded=after-target-973b041f
[verify-kind] ok: CNPG point-in-time recovery from the MinIO backup restored the marker rows into a scratch cluster (postgres-restore-973b041f recovered to 2026-12-20 19:31:58+00); scratch cluster cleaned up
[verify-kind] ok: immutable rollback re-pointed the stable Ingress without a rebuild
[verify-kind] ok: broken candidate FAILED, live URL still 200, candidate cleaned up
kind end-to-end verification passed: http://web.production.localhost
```

After the run, no `rudder-*` namespaces remained.

The loop above ran on base `382fc83`. After the branch was rebased onto
`main` at `69433de` (GKE and PR-environment changes only), `make verify-kind`
was re-run on the same cluster at 21:05–21:09Z and passed again
(`postgres-restore-b51548ed` recovered to `2026-12-20 21:07:15+00` with
rows A and B only).

## What was proven

- [x] **Everything the 2026-12-20 run proved, again on a fresh cluster.**
  Web, worker, CNPG PostgreSQL, and Redis ready. The public ingress returns 200
  and only web is routed. Quota admission rejects an over-limit Pod. Cross-namespace
  traffic is denied while same-namespace traffic succeeds. A CNPG physical
  backup completes into MinIO. An immutable rollback re-points the Ingress
  without a rebuild, and a broken candidate fails while the live URL keeps
  serving.

- [x] **A database is recovered from the MinIO backup to a point in time.**
  On the live primary, the verifier:
  1. writes row `before-backup-<id>`;
  2. takes a fresh CNPG `Backup` and waits for `completed`;
  3. writes `after-backup-<id>`, which only WAL replay can bring back;
  4. reads a target time, then writes `after-target-<id>`;
  5. calls `pg_switch_wal()` and waits until `pg_stat_archiver` reports that
     segment archived (`000000010000000000000007` above).

  A scratch Cluster `postgres-restore-<id>` with `bootstrap.recovery`,
  `recoveryTarget.targetTime`, and the runtime's own `barmanObjectStore`
  block (`serverName: postgres`) became healthy. It contained exactly the
  first two rows, and the third was excluded. That one check covers
  base-backup restore, WAL replay from the archive, and point-in-time
  targeting.

- [x] **Recovery works inside the default-deny environment namespace.** The
  scratch cluster ran in the same namespace as the release. The runtime's
  `apply_cloudnative_postgres_backup_egress` gave it egress, selected by
  `cnpg.io/cluster=postgres-restore-<id>`. Observed during the run (abridged):

  ```text
  networkpolicy/postgres-restore-973b041f-backup-egress   cnpg.io/cluster=postgres-restore-973b041f
  pod/postgres-restore-973b041f-1-full-recovery-vp5pk     0/1   Completed   31s
  pod/postgres-restore-973b041f-1                         0/1   Running     5s
  ```

- [x] **The scratch cluster is cleaned up.** The verifier deletes the Cluster
  and its policy and waits until no Pod or PVC labelled with that cluster
  remains.

## GCS emulator drill

The same fresh loop then ran the local GKE-backup drill (see
[GKE operations: Local GCS backup drill](../gke-operations.md#local-gcs-backup-drill-no-gke-no-cost)):

```bash
make verify-kind-gcs      # 19:34:57Z -> 19:36:44Z  exit 0
```

```text
[verify-kind] ok: fake-gcs-server bucket gs://rudder-gcs-backups ready at http://fake-gcs:443
[verify-kind] ok: Calico calico-node is ready (NetworkPolicy is enforced)
[verify-kind] ok: CNPG cluster LIVE in rudder-gcs-de4f838b via the GCS branch: gs://rudder-gcs-backups/rudder/rudder-gcs-de4f838b/postgres, gkeEnvironment=true, WI annotation, backup-egress ports [('TCP', 53), ('TCP', 443), ('TCP', 987), ('TCP', 988), ('UDP', 53)]
[verify-kind] restore: backup postgres-restore-drill-de4f838b completed; WAL 000000010000000000000004 archived (last_archived_wal=000000010000000000000004); recovery targetTime=2026-12-20 19:35:38+00
[verify-kind] restore: rudder-gcs-de4f838b/postgres-restore-de4f838b ready in 39s; rows=['before-backup-de4f838b', 'after-backup-de4f838b']; excluded=after-target-de4f838b
[verify-kind-gcs] object gs://rudder-gcs-backups/rudder/rudder-gcs-de4f838b/postgres/postgres/base/20261220T193525/backup.info 1430B
[verify-kind-gcs] object gs://rudder-gcs-backups/rudder/rudder-gcs-de4f838b/postgres/postgres/base/20261220T193525/data.tar 34109440B
[verify-kind-gcs] object gs://rudder-gcs-backups/rudder/rudder-gcs-de4f838b/postgres/postgres/wals/0000000100000000/000000010000000000000001.gz 2710773B
[verify-kind] ok: GCS-emulator backup + point-in-time recovery passed (postgres-restore-de4f838b recovered to 2026-12-20 19:35:38+00); 2 base and 5 WAL objects in gs://rudder-gcs-backups/rudder/rudder-gcs-de4f838b/postgres/postgres/
kind GCS-emulator backup/restore verification passed
```

After the rebase onto `main` at `69433de`, `make verify-kind-gcs` was re-run
on the same cluster (21:09–21:11Z) and passed again (`postgres-restore-9db2959d`
recovered to `2026-12-20 21:10:43+00`, rows A and B only).

- [x] **The runtime's GCS rendering backs up and recovers against a GCS API.**
  The Cluster was rendered by the unchanged GKE branch: a `gs://` destination,
  `googleCredentials.gkeEnvironment: true`, the Workload Identity
  ServiceAccount annotation, and the GCS backup-egress policy. It ran in a
  namespace with Rudder's guardrails. barman-cloud's google-cloud-storage
  client wrote a base backup and WAL to fake-gcs-server
  (`fsouza/fake-gcs-server:1.52.2`). A scratch cluster then recovered from
  that store to a point in time, with the same three-marker check.
- [x] **The product's TCP 443 GCS egress rule admits the store under
  default-deny.** The emulator serves HTTP on port 443 for this reason.
- [ ] **Not proven: identity.** The script adds `STORAGE_EMULATOR_HOST` to
  the Cluster `env`; product code never does. google-cloud-storage then uses
  anonymous credentials. Workload Identity, IAM, the backup identity broker,
  and the `kubernetes_target == "gke"` gating were bypassed. TLS and real GCS
  behaviour are also unproven. The contract tests named in the GKE operations
  guide cover the identity pieces.

## Not proven

- A **product** restore. Rudder has no restore API, recovery-cluster
  orchestration, or cutover of the `postgres` Service and app credentials.
  The drill is a verifier step, not a user feature.
- Recovery into a **different** namespace or environment, and recovery from
  a backup older than the latest one before the target.
- That a release imported through the dashboard or GitHub App and built by
  BuildKit deploys on Kind. The verifier still calls `run_deployment` directly
  with a recorded image.
- Anything cloud-specific: Workload Identity, IAM, real GCS (the GCS drill
  above uses an anonymous emulator), TLS, DNS, load balancers, quota, or
  multi-node scheduling and drain.

## Drift and issues found

Each was confirmed from logs before anything changed:

1. **CNPG 1.26.3 + PostgreSQL 18 reject an RFC 3339 UTC `targetTime`.** The
   first attempt passed `2026-12-20T18:57:17Z`. The recovery Job log showed
   CNPG writing `recovery_target_time = '2026-12-20 18:57:17.000000Z'` and
   PostgreSQL refusing it:

   ```text
   LOG:  invalid value for parameter "recovery_target_time": "2026-12-20 18:57:17.000000Z"
   FATAL:  configuration file ".../custom.conf" contains errors
   ```

   The verifier now passes PostgreSQL format with a numeric offset
   (`2026-12-20 19:31:58+00`), which works. It also fails fast on a failed
   recovery Pod instead of waiting out its 300s deadline.
2. **Transient Kind control-plane latency.** One intermediate run failed on
   `failed calling webhook "mscheduledbackup.cnpg.io" ... context deadline
   exceeded`. etcd logged 185 "apply request took too long" warnings in 20
   minutes. The CNPG operator, kube-controller-manager, and kube-scheduler had
   each restarted once after losing leader election. Load average was about 24
   on 15 CPUs, with swap in use (the Docker VM is shared with other local
   containers). Nothing in Rudder was changed for this. The next run, and the
   recorded fresh loop above, passed.
3. **The restore endpoint gave a false reason.** It said restore was
   "unavailable until an object-storage backup backend is configured", even
   with a backend configured. It now says Rudder has no recovery-cluster
   cutover. A test pins the new message.

The control-plane gate passed:
`uv sync --locked --all-extras && uv run ruff check . && uv run pytest -q`
(ruff clean; 743 passed, 2 skipped, on the rebased branch including the
GCS-drill helper tests).

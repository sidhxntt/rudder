# Local Kind end-to-end evidence: product path — 2026-12-21

> **Evidence boundary:** this page consolidates three free, local runs on
> 2026-12-21 that drove Rudder as a user would (API, Node CLI, web app, signed
> GitHub webhooks) against the local control plane on the Kind runtime, and
> re-ran the Kind verifiers. It is **local evidence only**. It is not
> production, capacity, durability or cloud evidence, and it proves nothing
> about GKE, EKS or AKS. No cloud resource was created; cost was zero. The
> verifier-only notes are [2026-12-20](kind-local-2026-12-20.md),
> [2026-12-21](kind-local-2026-12-21.md) and
> [directly created services](kind-local-2026-12-21-standalone.md).

**Headline.** Across the three runs Rudder went from "a product deploy on Kind
fails for anything not imported from GitHub" (run 1) to a working product path:
a private GitHub repository is imported, built with BuildKit, released on Kind
with a CloudNativePG database, redeployed by a signed push webhook, previewed
per pull request with exactly one GitHub App comment, torn down on close,
rolled back, and backed up in place, through the API, the CLI and the web app.
Every run found genuine bugs; all of them have fix PRs. The final run, on
`main` at `789db84`, found three more, two of them regressions from the
release-lifecycle work (#171, #174):

- `make verify-kind` **fails on `789db84`** (a portless worker gets a Kubernetes
  Service on port 0). Fix: [#176](https://github.com/sidhxntt/rudder/pull/176).
- **Every Kubernetes deploy and rollback drops traffic for 2–5 s** (502, then a
  timeout), because the replaced release is scaled to zero before the ingress
  controller has moved off it. Fix:
  [#177](https://github.com/sidhxntt/rudder/pull/177). With #176 and #177,
  `make verify-kind` passes and the same probes see 0 errors.
- **Runtime logs and metrics stop for a rolled-back release** (its Instance
  rows keep the UID of a Pod that scale-down deleted). Fix:
  [#178](https://github.com/sidhxntt/rudder/pull/178).

`make verify-kind-gcs` and `make verify-kind-standalone` pass on `789db84`
first time.

## The three runs

| Run | Code under test | UTC window | Focus |
| --- | --- | --- | --- |
| 1 | `main` at `d2bca69` | 05:00–06:30 | Product path with directly created services; verifier retries under host contention |
| 2 | `main` at `af7ea94`, then `c81af9d` (#167), then `207e739` (#168) | 06:25–06:55 | GitHub App import of a private repository, PR previews, standalone services on `207e739` |
| 3 (final) | `main` at `789db84` (#167–#174 merged) | 07:24–08:05 | Verifiers, phantom instances, release lifecycle (stop, retain, restore, in-place data operations), import path re-check, CLI, restyled web app |

## Environment under test

| Item | Value |
| --- | --- |
| Host | Apple Silicon Mac, arm64, macOS 27.0.1 (Darwin 27.0.0), 15 CPUs |
| Docker | Docker Desktop, engine 29.9.3, 9.7 GiB VM memory |
| kind / kubectl | kind v0.33.0; kubectl client v1.36.1; Kubernetes v1.37.0 |
| Node / Python | Node v26.4.0 (CLI and web dev server); CPython 3.13 via `uv` (verifiers) |
| Browser | Playwright driving cached headless Chromium |
| GitHub | App `rudder-control`, installed only on the private test repository `sidhxntt/rudder-e2e-sample` (installation `195500829`) |
| Cloud resources | none; zero cloud cost |

Cluster components are the ones pinned in the
[2026-12-20 note](kind-local-2026-12-20.md#environment-under-test). The cluster
was not recreated during run 3; the host kube context was current.

**Sign-in.** GitHub OAuth needs an interactive GitHub login, so it was not
exercised. A short-lived session token for the GitHub-linked user was minted
inside the control-plane container with the app's own issuer
(`rudder_cp.security.issue_token`), kept in a 0600 scratch file and never
printed. The web app used it as the `rudder_token` cookie, the CLI as
`RUDDER_TOKEN` with an isolated config file.

**Webhooks.** The local `.env` has no webhook secret and GitHub cannot reach
localhost (no tunnel was opened). For the webhook steps the control plane was
recreated with a throwaway random secret through a scratch Compose override
(the `make kind-control-plane` command plus one `-f`); `.env` was not read or
edited. Each payload was built from the **real** GitHub objects
(`gh api repos/sidhxntt/rudder-e2e-sample/pulls/N`, the repository and the
commit) and signed with HMAC-SHA256 **inside** the container, so the secret
never left it. The pushes, pull requests and App comments are real GitHub
objects. Afterwards the stack was restored with plain `make kind-control-plane`
(an unsigned ping then returns `503 webhook_not_configured`).

## Run 3 (final, `789db84`)

### 1. Control plane

| Step | Result | Command | Decisive output |
| --- | --- | --- | --- |
| Recreate stack | PASS | `make kind-control-plane` (07:24:17Z → 07:24:30Z) | exit 0; log `Running upgrade 0019 -> 0020, record why a release exists and when retention pruned it`; `alembic_version` = `0020` |
| Health | PASS | `curl localhost:8000/healthz` | `{"status":"ok","tls_mode":"off","runtime":"kubernetes"}` |
| Runtime target | PASS | `GET /platform/runtime` | `{"runtime":"kubernetes","target":"kind","label":"Kind","status":"verified","status_label":"Verified locally"}` |

### 2. Verifiers

`RUDDER_VERIFY_KIND_TIMEOUT_SECONDS=600`. Host load average was 10–20 at the
start and about 30 later (other projects' processes).

| Verifier | Code | UTC window | Result | Decisive output |
| --- | --- | --- | --- | --- |
| `make verify-kind` | `789db84` | 07:25:09–07:25:52 | **FAIL (bug)** | `Could not apply Kubernetes release. (422) … Service "worker-364f5b54" is invalid: spec.ports[0].port: Invalid value: 0` |
| `make verify-kind-gcs` | `789db84` | 07:25:52–07:27:44 | PASS (first try) | `GCS-emulator backup + point-in-time recovery passed (postgres-restore-225ea402 recovered to 2026-12-21 07:26:32+00); 2 base and 5 WAL objects` |
| `make verify-kind-standalone` | `789db84` | 07:27:44–07:28:56 | PASS (first try) | `kind standalone verification passed: rudder-02a841b4d070` (whoami + Postgres template live, ingress 200, name-based reachability, scale to 2 ready, MinIO backup, service deletion) |
| `make verify-kind` | #176 only | 07:29:09–07:33:15 | FAIL (second bug) | Release LIVE with the worker, ingress, isolation, quota, controls, CNPG backup and PITR all `ok`; then `_assert_immutable_kubernetes_restore` → `HTTP Error 502: Bad Gateway` |
| `make verify-kind` | #176 + #177 | 07:48:22–07:53:47 | **PASS** | `ok: immutable rollback re-pointed the stable Ingress without a rebuild` … `kind end-to-end verification passed: http://web.production.localhost` |

The fix-branch runs used `make verify-kind` from a local worktree of the fix
branch (the combined branch was not pushed). After every run no `rudder-*`
namespace created by a verifier remained.

### 3. Phantom instances

| Check | Result | Command | Decisive output |
| --- | --- | --- | --- |
| Fleet API | PASS | `GET /nodes` | `current_instance_count: 4, healthy_instance_count: 4, historical_instance_count: 39` (later 44) |
| Fleet card | PASS | web dashboard | `4/4 Kubernetes instances healthy · 44 past not counted` |
| Matches the cluster | PASS | `kubectl get pods` in `rudder-*` | 4 live members: imported app + its CNPG `postgres-1`, standalone `whoami` + its CNPG `postgres-1` |
| August rows | PASS (counting) / gap (rows) | `instance` table | The 3 `healthy` August rows belong to a `superseded` deployment and are not counted. They stay `healthy` because the observer reads only live releases, and the runtime-log collector warns about them every tick (see gaps). |

### 4. Release lifecycle

Imported project `rudder-e2e-sample import` (namespace `rudder-2345aaa254ff`,
app `rudder-e2e-sample` + managed PostgreSQL) and standalone project
`e2e-web-1221` (namespace `rudder-0288f0b396a3`, `whoami` image service +
Postgres template).

| Step | Result | Command | Decisive output |
| --- | --- | --- | --- |
| New release via push webhook (v4) | PASS | signed `push` for `e9703f6` | `202 {"queued":["243c79e5…"]}`; redelivery `skipped: already queued for this commit`; live 07:30:05Z (about 11 s); URL `release v4` |
| Previous releases stopped | PASS | `kubectl get deploy` | `app-0bf956ba`, `app-3d4a9dd4`, `app-7305c219`, `app-b08713d4`, `app-cc281b44`: `REPLICAS 0`, annotation `rudder.scaled-down-replicas=1`; only `app-243c79e5` runs |
| Instance rows stopped | PASS | `instance` table | all five superseded releases `stopped,stopped`; live `healthy,healthy` |
| Retention | PASS | same | 5 stopped releases kept (`RUDDER_KUBERNETES_RELEASE_RETENTION`=5), none pruned |
| Rollback to stopped v3 | PASS (functional) | `rudder rollback cc281b44… --yes` | `app-cc281b44` scaled 0 → 1 and `ready=1` at 07:30:26 while the URL still served `release v4`; then `release v3`; v4 (`243c79e5`) scaled to 0, rows `stopped` |
| Zero downtime during rollback | **FAIL (bug)** | 0.1 s probe of the stable URL during `rudder rollback 243c79e5…` | `07:34:39.613 502`, then a 2 s timeout, then `200 release v4`; ingress-nginx: `connect() failed (111: Connection refused) … upstream [rudder-2345aaa254ff-app-cc281b44-3000]` before `Backend successfully reloaded` |
| Zero downtime during deploy | **FAIL (bug)** | same probe during `rudder deploy whoami --follow` | `07:36:07.159 502`, timeout, `07:36:12.579 200 Hostname: whoami-859973cb…` |
| Standalone rollback | PASS (functional) / FAIL (502 window) | `rudder rollback 5ba1bf4e… --yes` | `whoami-5ba1bf4e` 0 → 1 ready, route moved, `whoami-859973cb` → 0 with annotation; probe `502` then timeout for about 2 s |
| Backup in place, imported | PASS | `rudder operation request backup postgres --data '{}'` | completed in about 9 s (`postgres-backup-bb3f3ac8-…`); Deployment rows in the environment `6` before and after |
| Backup in place, standalone | PASS | same on `e2e-web-1221` | completed in about 14 s; Deployment rows `4` before and after |
| `reason` label | PASS | `rudder operation request scale whoami --data '{"replicas":2}'` | new release `3d37b0bf` `live`, `reason: "operations"`, `whoami-3d37b0bf` 2/2; web Deploys tab shows `operations` |
| Private data services have no domains | PASS (new) / gap (legacy) | `GET /environments/{id}/domains` | Postgres services have no service domain, and the run-3 PR environment gave Postgres none. Two pre-#174 standalone Postgres releases still carry `d-…` pinned domains (no cleanup of existing rows). |
| Runtime logs after rollback | **FAIL (bug)** | `rudder logs rudder-e2e-sample --runtime` after a request | the request never appears; control plane: `could not collect Kubernetes logs for instance 9855265a…: Kubernetes pod 338f708b… no longer exists` every tick; after a control-plane recreate the web Runtime logs tab returns `404` |

**With the fixes (#176 + #177 + #178)**, running the control plane from the
combined fix worktree (scratch override, then restored):

| Step | Result | Decisive output |
| --- | --- | --- |
| `rudder deploy whoami --follow` under probe | PASS | `kubernetes: draining replaced releases for 10s before stopping them`; **0 non-200 of 85** requests; switch at 08:01:34 |
| `rudder rollback 5ba1bf4e… --yes` under probe | PASS | **0 non-200 of 77** requests; switch at 08:02:19; the CLI returned after the 10 s drain |
| Runtime logs of the restored release | PASS | instance `container_id` = live Pod UID `f4ef9a48…`; `rudder logs whoami --runtime` shows its `08:02:14 Starting up on port 80`; no collector warning for it |

### 5. Import path re-check (`sidhxntt/rudder-e2e-sample`)

| Step | Result | Command | Decisive output |
| --- | --- | --- | --- |
| Throwaway secret, signed ping / bad signature | PASS | `send.py ping` inside the container | `202 {"queued":[],"detail":"pong"}` / `401 bad_signature` |
| Push → deploy | PASS | commit `e9703f6` on `main`, signed `push` | see section 4; stable URL `release v4` |
| PR #2 opened | PASS | `gh pr create`, signed `pull_request` `opened` | `202 {"environments":["6cdfb3c5…","95deb292…"],"detail":"created"}`; `pr-2-df3e398a` live, `http://rudder-e2e-sample.pr-2-df3e398a.localhost` → `200 release pr-final` |
| Exactly one App comment | PASS | `gh api …/issues/2/comments` | one `rudder-control[bot]` comment per project; for the main project `<!-- rudder:pr-environment:df3e398a-… -->` `Rudder PR environment ready for 0686036` |
| Private data in the PR environment | PASS | domains of `pr-2-df3e398a` | only the app's domain and its pinned URL; Postgres none |
| Second project also previewed | gap | same delivery | the earlier `compose-only` import project of the same repository also got `pr-2-0128b827` (its own comment), which failed `workload web did not become ready`: the PR head is based on `main` (nginx on 3000), not the branch that project tracks |
| PR #2 closed | PASS | `gh pr close 2`, signed `closed` | `202 {"environments":["6cdfb3c5…","95deb292…"],"detail":"destroyed"}` (about 29 s); redelivery `202 already absent`; both environments `404`; namespaces `rudder-6cdfb3c50c8e`, `rudder-95deb29212ac` `NotFound`; no 500 |
| Restore stack | PASS | `make kind-control-plane` | exit 0; unsigned ping `503 webhook_not_configured` |

### 6. CLI (`cli/node`, `npm ci && npm run build`, `node dist/index.js`)

| Step | Result | Decisive output |
| --- | --- | --- |
| `status` (imported) | PASS | `Runtime · Kind · Verified locally`; `rudder-e2e-sample · live · 2/2 release containers healthy · e9703f6` (the live release after rollbacks, not the newest) |
| `status` (standalone) | PASS (gap) | `whoami · live · 1/1 release containers healthy`; the `(operations re-release)` label is not shown for image services (it is appended only when a commit exists) |
| `logs --runtime` | PASS / FAIL | works for whoami; empty for a rolled-back release until #178 |
| `deployment ID` | PASS | JSON with `status`, `reason`, `pruned_at` |
| `operation request backup` | PASS | `bb3f3ac8… backup pending` → completed |
| `rollback ID --yes` | PASS | `"status": "live"` |
| `env delete` without `--yes` | PASS | `error: Destroy environment 2a2c584d…? Pass --yes to confirm.`; with `--yes`: `✓ Deleted environment e2e-final-tmp (…)` |
| `service delete` without `--yes` | PASS | `error: Delete service 1864b859…? Pass --yes to confirm.`; with `--yes`: `✓ Deleted service tmp-svc (…)` |

### 7. Web app (restyled console, `main` dev server on :3000)

Headless screenshots of the signed-out landing, dashboard (with fleet), import
dialog, imported and standalone canvases, every detail tab (Build logs,
Runtime logs, Variables, Deploys, Operations, Analytics, Service settings,
Advisor), Postgres operations, and the Deploys tab with the `operations`
label were taken (local scratch, not committed). No API error was logged
except the Runtime logs `404` above and the expected `401` on the signed-out
page.

The landing brand is applied throughout: dark surface, serif display
headings, monospace labels and IDs, pill buttons, green status dots, and
readable contrast on every captured page. Layout notes:

- With the detail panel open, the canvas does not re-fit, so the selected
  node can sit behind the panel.
- Operations still lists the live release first under "Restore immutable
  release".
- The Next.js dev-tools badge overlaps the user avatar (development only).
- Deploys links stopped releases' pinned URLs, which do not answer while
  stopped (documented).

## Runs 1 and 2 (summary)

Run 1 (`d2bca69`): `make verify-kind` and `make verify-kind-gcs` passed on the
fifth and second attempts, after host-contention failures (CNPG webhook
timeouts, operator restarts; load average 30–50). Product deploys of directly
created services were routed to the Docker node agent instead of the cluster
(`Node agent unreachable at http://127.0.0.1:9000`), and their backups stayed
`pending`. The CLI could not send `Idempotency-Key` and `deploy --follow` hit a
404 (both fixed by #159). Fork PRs, bad signatures and redeliveries behaved.

Run 2 (`af7ea94` → `207e739`): the first real GitHub import of a private
repository built, released with CloudNativePG, served at the returned `url`,
streamed build and runtime logs, backed up to MinIO, redeployed, rolled back,
and got a PR preview with exactly one App comment edited on each push. It also
found that Compose-only repositories could not be imported, Compose databases
had no volume or the wrong port, PR close returned 500, and `rudder status`
showed the newest instead of the live release. Standalone services went live
on Kind once #168 landed.

## Bugs found and their fixes

| # | Run | Bug | Root cause | Fix |
| --- | --- | --- | --- | --- |
| 1 | 1 | Directly created services deployed through the Docker agent on Kind | `services/deploy.py` `_deploy_locked` sent only import-mapped services to the Kubernetes path | [#162](https://github.com/sidhxntt/rudder/pull/162) (fail closed), then [#168](https://github.com/sidhxntt/rudder/pull/168) (real Kubernetes path) |
| 2 | 1 | CLI `deploy --follow` 404; no `Idempotency-Key` | CLI | [#159](https://github.com/sidhxntt/rudder/pull/159) |
| 3 | 2 | Compose-only repository refused (`no valid package.json`) | `routers/imports.py` read `package.json` before the Compose file | [#167](https://github.com/sidhxntt/rudder/pull/167) |
| 4 | 2 | Stateful Compose service had no volume on Kubernetes | no `Volume` row for Compose children | [#167](https://github.com/sidhxntt/rudder/pull/167) |
| 5 | 2 | App could not reach `postgres:5432` (`ExternalName`) | CNPG `postgres` Service DNS | [#168](https://github.com/sidhxntt/rudder/pull/168) |
| 6 | 2 | PR close returned 500 and half-deleted the environment; private DB got a PR domain | `purge_service` left `pull_request_notification` rows; clones gave every service a system domain | [#169](https://github.com/sidhxntt/rudder/pull/169) |
| 7 | 2 | `rudder status` showed the newest deployment, not the live one | `cli/node/src/status.ts` used `deployments[0]` | [#170](https://github.com/sidhxntt/rudder/pull/170) |
| 8 | 2 | Portless Compose child released on 8080 | `container_port or 8080` at import preferred over Compose port | [#171](https://github.com/sidhxntt/rudder/pull/171) |
| 9 | 2 | Fleet counted phantom instances; installations not scoped per user | monitor reset rows to `healthy` without observing the cluster | [#172](https://github.com/sidhxntt/rudder/pull/172) |
| 10 | 2 | Superseded releases never retired; a backup re-released the app; failed first release left a StatefulSet; private data got pinned domains | Kubernetes release lifecycle | [#174](https://github.com/sidhxntt/rudder/pull/174) |
| 11 | 3 | `make verify-kind` fails: Service on port 0 for a portless worker (regression from #171) | `services/deploy.py` `_kubernetes_member_port` returned a recorded port of 0 | [#176](https://github.com/sidhxntt/rudder/pull/176) (open) |
| 12 | 3 | 502 and timeouts for 2–5 s on every Kubernetes deploy and rollback (regression from #174) | `services/release_retention.py` `retire_superseded_releases` scales the replaced release to 0 right after the Ingress patch, with no drain | [#177](https://github.com/sidhxntt/rudder/pull/177) (open) |
| 13 | 3 | No runtime logs or metrics for a rolled-back release (from #174) | `mark_release_running` kept the Pod UIDs recorded at deploy time; restart creates new Pods | [#178](https://github.com/sidhxntt/rudder/pull/178) (open) |

## Gaps for other owners (not changed here)

- **Legacy rows are not repaired.** Superseded releases from before #174 kept
  `healthy` Instance rows; the observer reads only live releases, so three
  August rows stay `healthy` and the runtime-log collector warns about them on
  every tick. The imported app's live instance restored before #178 keeps a
  stale Pod UID until its next deploy or rollback. Pinned `d-…` domains of
  pre-#174 Postgres releases remain.
- **Runtime logs live in the container** (`/var/log/rudder/runtime` is not a
  volume), so every control-plane recreate empties them until the collector
  catches up.
- **PR previews ignore the tracked branch.** `handle_pull_request`
  (`services/environments.py`) clones every production service whose
  `source_repo` matches, so a PR into `main` also previews a project that
  imported another branch of the same repository.
- **CLI:** `history` prints raw JSON even on a terminal; `status` omits the
  `operations` label for image services; `service create NAME --data …`
  ignores the positional name (`body.name: Field required`).
- **Web:** canvas does not re-fit when the panel opens; Operations lists the
  live release under "Restore immutable release".

## Not proven

- **GKE, EKS and AKS.** Nothing here ran on a cloud cluster; the cloud labels
  in [multi-cloud](../multi-cloud.md) are unchanged.
- **Real GitHub webhook delivery** to a public endpoint (no tunnel; deliveries
  were signed locally from real GitHub objects).
- **GitHub OAuth sign-in** in a browser (needs an interactive GitHub login).
- **Product database restore** (refused with `422` by design).
- The fixes in #176, #177 and #178 were verified live only from a local
  combined branch, not from `main`.

## State left behind

- Kind cluster and Compose stack running on `main` at `789db84`, recreated
  with plain `make kind-control-plane` (no webhook secret). Web dev server on
  `http://localhost:3000` from the main checkout.
- Projects `rudder-e2e-sample import` (live `243c79e5`, v4) and `e2e-web-1221`
  (`whoami` live on `5ba1bf4e`, Postgres live, backups) remain for inspection.
- Test repository: new commit `e9703f6` on `main`, branch `e2e-pr-final`, PR #2
  closed with the App's comments.

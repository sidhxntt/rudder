# Rudder CLI

`rudder` is the Node/TypeScript terminal client in [`node/`](node/). It talks
to the same authenticated Rudder control-plane API as the web console: it is
not a second backend and it does not perform a special terminal-to-browser
sync. Resources shown or changed by either client are the resources held by
that shared API.

In an interactive terminal, running `rudder` without a command opens the
guided launcher. It uses GitHub authentication, lets you select a project and
environment, and provides a small menu for common work such as deploys,
status, logs, services, variables, advisor (an AI summary of the current
status, available only when the control plane has `OPENAI_API_KEY`), and
signing out.

The CLI never chooses or talks to a cluster. Which runtime the control plane
drives is server configuration: Kind is the active, verified target; GKE was
verified through 2026-08-15 and is paused for cost; the EKS and AKS providers
are implemented and contract-tested only, not verified and not available.

## Local setup

```bash
cd cli/node
npm install
npm link
rudder
```

`npm link` makes the local package available as the `rudder` command for this
machine. It is a local test/install step only: it does not publish a package
or push any Phase 9 changes.

## First interactive run

Start the Rudder control plane, then run `rudder` from a TTY. If there is no
saved session, Rudder asks the shared backend for a short-lived GitHub
authorization URL and opens it in your browser. Complete GitHub sign-in there;
the CLI waits for the same backend handoff to finish, saves the returned access
token locally, and opens the launcher. If it cannot open a browser, it prints
the URL so you can copy it yourself.

Choose a **project** from the launcher to persist the target for subsequent
commands. Rudder then selects that project's preferred environment; choose a
different environment only when you explicitly need to switch context. The
menu then runs actions against that selected context.
You can still override it on a command with `--project`, `--env`, or
`--service`.

Set `RUDDER_URL` when the control plane is not at the local default:

```bash
RUDDER_URL=http://localhost:8000 rudder
```

## Saved session and logout

By default the CLI stores its Rudder URL, access token, and selected project,
environment, and service in `~/.config/rudder/config.json`. Set
`RUDDER_CONFIG` to use another config-file path. Treat that file as sensitive:
it contains the saved access token.

```bash
rudder context show
rudder logout
```

`rudder logout` removes the locally saved access token. It leaves the saved
Rudder URL and target context in place and does not revoke the GitHub or
backend session remotely.

## Automation and non-interactive use

Use a process-local token for scripts; it is not saved to the config file:

```bash
RUDDER_TOKEN=... rudder --no-interactive project list --json
```

`--no-interactive` never starts browser login or prompts. A command that needs
authentication must receive `RUDDER_TOKEN` (or use an already saved CLI
session when appropriate); otherwise it exits with a sign-in error. Commands
running without a TTY also never open the launcher or prompt for GitHub login.
Bare `rudder` in a non-TTY prints usage; invoke an explicit command with
`RUDDER_TOKEN` for automation. `--json` is intended for machine-readable
output: it prints the API response unchanged. Without it, lists (`project`,
`env`, `service`, `var`, `domain`, `node list`), `history`, `deployment ID`,
`deploy`, `rollback`, `whoami` and the create commands print readable tables
and sentences; detail views (`get`, `settings`, `metrics`, `operation`,
`import`) still print the response as indented JSON.

## Commands

`rudder help` prints the full list. Every command calls the control-plane API
that the web console uses; the table names the route so the two stay
comparable.

| Command | API | Notes |
| --- | --- | --- |
| `project`, `env`, `service`, `var`, `domain` | project, environment, service, variable and domain routes | `settings` and `domain create` require a JSON body in `--data`. `service template` accepts `postgres`, `redis` or `mysql`. `service create NAME` builds the body from `--repo`, `--branch` (default `main`) and `--port` (default `8080`); with `--data JSON` the JSON is the body and the positional `NAME` sets its `name` (as do `--repo`, `--branch` and `--port` their fields). A `name` (or field) in the JSON that differs from the positional `NAME` (or flag) is refused as a usage error before anything is sent. Each domain carries the control plane's computed `url` (with the Traefik port on local Docker); open that rather than the bare `hostname`. Every `delete` (and `var unset`) answers `204`; the CLI prints `Deleted <kind> <name>.`, or `{"deleted": true, "kind": …, "id": …}` with `--json`. Environments are shown by their real name everywhere, including a local `production`; where it runs is the runtime target. |
| `deploy [SERVICE] [--commit SHA] [--follow]` | `POST /services/{id}/deploy`, then the build-log stream | With `--follow` the CLI waits for the worker to open the build log (up to two minutes) and streams it. The log covers the whole release, so it ends only when the deployment is live (`Deployment ID is live.`) or has failed. A failure exits `1` and names the failed stage from the deployment record: `Build failed for deployment ID` when no image was produced, `Deploy failed for deployment ID; the image was built but the release did not go live` when the image existed and the release (health check, traffic shift) failed, each followed by the deployment's error message. On the Kubernetes runtime both GitHub-imported applications and directly created services (`service create`, `service template`) are deployed. Only a service the runtime cannot release is refused, with nothing queued: `422 kubernetes_managed_by_import`, `kubernetes_service_name_conflict` or `kubernetes_image_not_allowed`; the CLI prints `Not deployable on the Kubernetes runtime.` and the server's reason. |
| `deployment ID` | `GET /deployments/{id}` | One deployment's status and error message. |
| `history`, `rollback DEPLOYMENT_ID` | deployment history and instant rollback | `history` prints one row per deployment, newest first: full ID, status (a failure names its stage, `build failed` or `deploy failed`, as in the web console), short commit, label and creation time (UTC), with `*` on the live release. The labels are the web console's: `operations` for a re-release of the live image that applies service operations, `pruned` for a superseded Kubernetes release removed by release retention. Rollback repoints traffic to a prior healthy immutable release; nothing is rebuilt. Only a superseded, unpruned release is a restore target: the live release is already serving, and a pruned one must be redeployed from its commit. |
| `logs [--build\|--runtime] [--follow]` | build-log and runtime-log SSE streams | `--json` emits one JSON record per line. The stream's end marker is not printed as a log line. |
| `status`, `metrics [--window 1h\|24h\|7d]`, `node list` | services, deployments, instances, metrics, nodes | `status` shows, per service, the deployment it is serving (the live one, or the newest when none is live, so after a rollback it is the rolled-back-to release) and its healthy release containers; a newer in-flight or failed deployment is named beside it (`latest 9100cab failed`), and an operations re-release is marked `(operations re-release)`, a pruned release `(pruned)`. The label is shown for image services too, which have no commit (`· (operations re-release)`). It prints this under a `Runtime · <target> · <status>` row from `GET /platform/runtime` (for example `Runtime · Kind · Verified locally`). An older control plane without that endpoint answers 404 and the row is omitted. `--json` still prints only the service rows. |
| `operation list\|update\|request\|delete-schedule` | `/services/{id}/operations...` | See [Operations](#operations). |
| `import ...` | GitHub import routes | Bare `rudder` offers the same reviewed import as a guided wizard. It lists only the App installations you may use: the admin sees all of them, a GitHub user only the one on their own personal account (organization installations are admin-only). With none, the wizard explains that rule and prints the install link. |
| `advisor scan\|accept\|diagnose`, `ask QUESTION` | Advisor and Ask Rudder routes | Read-only. Model wording needs `OPENAI_API_KEY` on the control plane; without it the CLI says so instead of inventing an answer. |
| `api METHOD PATH [--data JSON]` | any route | Raw escape hatch. |

### Operations

Operations record durable intent; the control plane applies it later and
writes the observed result, so `operation list` (the `format=envelope` view
with capabilities, `unavailable_reasons` and history) is how you see the
outcome. An accepted request means queued, not applied. A request the active
runtime would never apply is refused with `422` and its reason instead: on the
Docker runtime only `rollback` is applied; on Kubernetes every service the
runtime releases is operated. Backup, read replicas and storage change the
CloudNativePG cluster in place; the other kinds re-release the live image.

```bash
rudder operation request scale --data '{"replicas":2}'
rudder operation request backup --data '{"retention_days":7}'
rudder operation update --data '{"replicas":2}'
```

- `operation request KIND` sends a new `Idempotency-Key` (a random UUID) unless
  you pass `--idempotency-key KEY`; reuse a key to retry the same request
  safely. Kinds: `scale`, `resources`, `autoscaling` (a Kubernetes
  `HorizontalPodAutoscaler` for eligible app workloads; nothing else is
  autoscaled), `placement`, `rollout`, `rollback`, `backup`, `read-replicas`,
  `storage`, `schedule`, `job`, `observability`.
- `backup`, `read-replicas` and `storage` work only for a catalog-managed
  PostgreSQL service on Kubernetes with CloudNativePG; `backup` also needs a
  configured backup destination. `operation list` reports these as
  capabilities, and the control plane refuses them with `422` otherwise.
- **Database restore is not available.** The control plane refuses every
  restore request with `422` because it has no recovery-cluster cutover;
  recovering a CloudNativePG backup is an operator procedure (see
  [Phase 3](../docs/phases/phase-3.md#database-restore-drill-2026-12-21)).
- `operation update` is a compare-and-swap on the operations state version.
  The CLI reads the current version (the `ETag`) right before writing, or uses
  `--if-match VERSION` when you pass one; a stale version fails with `409`.

## Errors

Error messages come from the control plane's `{code, message, details}`
envelope. In `--json` mode that envelope is written to stderr unchanged; for a
request that fails validation the human message also names the first invalid
fields. A `401` means the saved session or `RUDDER_TOKEN` is missing, expired,
or was signed with a rotated key: run `rudder login` again. Usage errors exit
`2`, cancellation exits `130`, everything else exits `1`.

Pull-request preview environments come from GitHub webhooks, not from the CLI.
Pull requests from forks never get one, and neither does a pull request that
arrives when the project is at its PR environment limit; Rudder tries to say
so in a PR comment, and nothing appears in `rudder env list`.

The old Python CLI and generated Python SDK were retired in Phase 9.

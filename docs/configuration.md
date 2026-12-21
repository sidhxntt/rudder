# Rudder configuration

This guide maps Rudder's configuration surfaces without duplicating live
values. [`.env.example`](../.env.example) is the authoritative local template;
the Pydantic settings in
[`control-plane/rudder_cp/config.py`](../control-plane/rudder_cp/config.py) are
the authoritative control-plane validation rules.

Never commit populated `.env` files, private keys, bearer tokens, database
passwords, Fernet keys, JWT secrets, or cloud credentials.

## Local control plane

Copy `.env.example` to `.env` and set the required local identity and secret
values:

```bash
cp .env.example .env
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
openssl rand -hex 32
```

Use the generated values for `RUDDER_SECRET_KEYS` and `RUDDER_JWT_SECRET`, then
set `RUDDER_ADMIN_EMAIL` and `RUDDER_ADMIN_PASSWORD`. The development database,
registry, BuildKit, Docker network, node agent, Traefik directory, and build-log
defaults are already grouped in `.env.example`.

Local development is allowed to keep the shipped placeholders
(`RUDDER_ADMIN_PASSWORD=change-me`, a blank `RUDDER_AGENT_SHARED_SECRET`). A
public deployment is not. See
[Unsafe default secrets on public deployments](#unsafe-default-secrets-on-public-deployments).

Start and migrate the local stack:

```bash
docker compose -f docker-compose.dev.yml up -d
docker compose -f docker-compose.dev.yml run --rm control-plane alembic upgrade head
docker compose -f docker-compose.dev.yml restart control-plane
```

### Log storage

The control plane writes two kinds of log file to its own filesystem:

| Logs | Setting (default) | Written by |
|---|---|---|
| Build and deploy logs, one file per deployment | `RUDDER_BUILD_LOG_DIR` (`/var/log/rudder/builds`) | the deploy worker (`logs/store.py`) |
| Runtime logs, one bounded file per service plus one rotated `.log.1` | `RUDDER_RUNTIME_LOG_DIR` (`/var/log/rudder/runtime`) | the worker's runtime-log collector (`services/runtime_logs.py`, `logs/runtime.py`) |

Where they survive:

- **Local Compose (`docker-compose.dev.yml`, and with the Kind override
  `docker-compose.kind.yml`).** Both directories are named Docker volumes,
  `buildlogs` and `runtimelogs`, so recreating or rebuilding the
  `control-plane` container keeps them. The Kind override adds only the
  kubeconfig mount; Compose merges it with these volumes. `docker compose down
  -v` deletes them. Runtime logs were not on a volume before, so logs collected
  before this change were lost when the container was recreated.
- **Single-VM Compose (`deploy/gcp/control-plane.compose.yml`).** The same two
  directories are named volumes (`build-logs`, `runtime-logs`) on the VM's
  disk.
- **Managed clusters (`infra/kubernetes/platform/control-plane.yaml` for GKE,
  `infra/aws/kubernetes/control-plane.yaml`, `infra/azure/kubernetes/control-plane.yaml`).**
  These manifests mount no volume at either path, so both directories are in
  the Pod's writable container layer. They are **ephemeral**: a restart,
  reschedule or rollout of the control-plane Pod loses them. The manifests
  also run two replicas, and each replica's worker writes its own files: a
  build log exists only on the replica that ran that build, and a log read
  can be answered from either copy. Rudder does not add persistent storage
  there (it would be a paid volume or file share). These manifests are on
  paper only and have not been applied.

## Unsafe default secrets on public deployments

> **Status:** Implemented and covered by unit tests
> (`control-plane/tests/test_deployment_secrets.py`,
> `control-plane/tests/test_nodes.py`). Not yet verified on a live deployment.

The control plane refuses to start when a **public deployment** still has an
unsafe credential. The check runs in the FastAPI lifespan, right after the
`RUDDER_SECRET_KEYS` check and before the admin user is seeded.

**Public deployment.** An install counts as public when any of these is true:

| Setting | Why it means public |
| --- | --- |
| `RUDDER_BASE_DOMAIN` is not `localhost` or `*.localhost` | Generated routes are real DNS names. This one rule already covers both public paths. ACME cannot issue a certificate for localhost, and the managed-cluster validators (GKE, EKS, AKS) require `RUDDER_BASE_DOMAIN` to equal a non-localhost `RUDDER_KUBERNETES_PUBLIC_DOMAIN`. It also catches a public Docker host served over plain HTTP. |
| `RUDDER_TLS_MODE=acme` | An explicit request for public Let's Encrypt certificates. |
| `RUDDER_KUBERNETES_TARGET` is `gke`, `eks`, or `aks` | A managed cloud cluster target. |

The second and third rows overlap the first. They are listed so the guard does
not depend on the domain rule or the provider validators staying exactly as
they are today. `RUDDER_TLS_MODE` alone was not enough: the GKE manifest
(`infra/kubernetes/platform/control-plane.yaml`) does not set it, because
cert-manager terminates TLS there.

**Unsafe values.** On a public deployment, each of these must be set:

| Variable | Rejected when |
| --- | --- |
| `RUDDER_AGENT_SHARED_SECRET` | empty, whitespace, or the shipped default `secret` |
| `RUDDER_ADMIN_PASSWORD` | empty, whitespace, or the shipped default `change-me` |
| `RUDDER_JWT_SECRET` | empty or whitespace |

The startup error lists the reason the install counts as public and the name of
each unsafe variable. It never includes the configured values. Generate values
with `openssl rand -hex 32`. The same rule applies unchanged to EKS and AKS:
their preflight scripts check the runtime secret with the same key-names-only
checker (`control-plane/scripts/check_runtime_secret.py`). `RUDDER_AGENT_SHARED_SECRET` must match the value
given to every node agent.

There is no minimum length for `RUDDER_JWT_SECRET` yet. The documented
`openssl rand -hex 32` produces 64 characters, but a length rule could stop an
existing GKE rollout whose stored secret is shorter. That risk was not checked
against the live Secret Manager value, so no length rule was added.

**Local development is unaffected.** Compose (`docker-compose.dev.yml` with
`.env.example`) and Kind (`docker-compose.kind.yml`) keep
`RUDDER_BASE_DOMAIN=localhost`, `RUDDER_TLS_MODE=off`, and
`RUDDER_KUBERNETES_TARGET=kind`, so they start with no extra configuration.

**Before rolling this out to GKE**, confirm that the Secret Manager JSON behind
`rudder-control-plane-runtime` contains non-placeholder
`RUDDER_AGENT_SHARED_SECRET`, `RUDDER_ADMIN_PASSWORD`, and `RUDDER_JWT_SECRET`.
`.env.local.production.example` already lists all three as Secret Manager
entries. If any is missing, the new Pods fail their readiness probe and stop
the rollout. `make gke-preflight` checks this read-only, together with
`RUDDER_SECRET_KEYS`, and prints only key names with `OK`, `MISSING` or
`UNSAFE`. See
[GKE operations, section 2](gke-operations.md#2-run-the-read-only-preflight).

**Out of scope.** The Phase 2 private GCP lab (`deploy/gcp/`) keeps
`RUDDER_BASE_DOMAIN=localhost` and is reached through IAP, so the startup guard
does not cover it. Its Compose file already requires `RUDDER_AGENT_SHARED_SECRET`
through `${...:?}`.

**Agent authentication.** `/nodes/register` and `/nodes/heartbeat` compare
`X-Rudder-Agent-Secret` in constant time. On a public deployment they also
reject every request when the configured secret is empty, which repeats the
startup rule at the request boundary. Local Compose keeps accepting a blank
secret, because `.env.example` leaves it blank on both the control plane and
the agent. Every rejection returns the same `401` detail, which names
`RUDDER_AGENT_SHARED_SECRET` but never a value, so a caller cannot tell a wrong
secret from an unset one.

## Node agent settings

The node agent (`agent/rudder_agent`) is used by the Docker runtime
(`RUDDER_RUNTIME=docker`). It reads its own settings with the
`RUDDER_AGENT_` prefix (`agent/rudder_agent/config.py`). Local Compose
(`docker-compose.dev.yml`) passes `.env` to the agent and sets the
address-related values itself; the Phase 2 lab (`deploy/gcp/agent.compose.yml`)
requires the four marked values through `${...:?}`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `RUDDER_AGENT_SHARED_SECRET` | `secret` | Sent as `X-Rudder-Agent-Secret` to the control plane and required on every agent command except `GET /healthz`. Must equal the control plane's value. Local Compose leaves it blank on both sides. Required in the lab. |
| `RUDDER_AGENT_CONTROL_PLANE_URL` | `http://localhost:8000` | Base URL of the control-plane API, without a path. Compose sets `http://control-plane:8000`. Required in the lab. |
| `RUDDER_AGENT_NODE_HOSTNAME` | `localhost` | Node identity. The control plane keys registration and heartbeats by this name, so it must be unique per host. Required in the lab. |
| `RUDDER_AGENT_ADVERTISE_ADDRESS` | `127.0.0.1` | Address the control plane uses to call this agent. Compose sets `agent`; in a multi-host install it is the node's private IP. Required in the lab. |
| `RUDDER_AGENT_BIND` / `RUDDER_AGENT_PORT` | `0.0.0.0` / `9000` | Listen address and port. |
| `RUDDER_AGENT_DRAIN_SECONDS` | `10` | Fallback drain window when a delete request carries no `drain_seconds`. |
| `RUDDER_AGENT_STOP_TIMEOUT_SECONDS` | `10` | Seconds Docker waits after `SIGTERM` before `SIGKILL`. |
| `RUDDER_AGENT_COMPOSE_STATE_DIR` | `/var/lib/rudder-agent/compose` | The only directory the agent writes Compose manifests to. |
| `RUDDER_AGENT_PROBE_TIMEOUT_SECONDS` | `5` | Timeout for one health probe when the probe request carries no `timeout_seconds`. The control plane always sends its own, so this only applies to other callers. |

**Startup and failure behaviour.** The agent starts its HTTP server, then
registers with `POST /nodes/register` and sends `POST /nodes/heartbeat` every
five seconds. It logs a warning at startup when its secret is empty or the
shipped `secret`.

| What happens | What the agent does |
| --- | --- |
| The control plane is unreachable or answers `5xx` | Logs one line naming `RUDDER_AGENT_CONTROL_PLANE_URL` and retries registration with backoff (1 s doubling to 30 s). A fresh stack can start the agent before the API. |
| Registration gets `401` or `403` | Logs that the control plane rejected the shared secret and to set `RUDDER_AGENT_SHARED_SECRET` to the control plane's value, then exits with status `1`. A retry cannot fix a wrong secret. |
| Registration gets `404` | Logs that `RUDDER_AGENT_CONTROL_PLANE_URL` does not point at the Rudder API, then exits with status `1`. |
| Registration gets another `4xx` (for example `422` for an empty advertise address) | Logs the response and to check `RUDDER_AGENT_NODE_HOSTNAME` and `RUDDER_AGENT_ADVERTISE_ADDRESS`, then exits with status `1`. |
| A heartbeat gets `404` (the control plane has no record of this node, for example after its database was reset) | Logs that the node is unknown and registers again through the same retry-with-backoff path, then keeps heartbeating. If that registration is rejected (`401`, `403`, `404`, other `4xx`), the agent exits as it would at startup. |
| Any other heartbeat failure | Logs the reason and keeps the heartbeat loop running. |

Registration carries the node's address and CPU/memory capacity; a heartbeat
carries only the hostname and the observed containers. The control plane
answers a heartbeat from a hostname with no node record with `404` and a detail
that says to register again, because a heartbeat cannot create a node without
its capacity. The shared-secret check runs first, so a caller without the
secret gets the usual `401` and cannot learn which hostnames are registered.
An agent from before this change logs the `404` as a failed heartbeat and keeps
going; restart it to bring the node back.

**Stale nodes in the fleet.** A node whose last heartbeat is older than
`RUDDER_NODE_HEARTBEAT_STALE_SECONDS` (default `30`, six missed heartbeats) is
marked `unreachable` by the reconciler, and `GET /nodes` reports it with
`effective_status: "stale"` even before the reconciler runs. A node that never
heartbeated is stale too. `status` stays the stored value; display
`effective_status`. Each node also reports a `role`, its current instances and
counts (`current_instance_count`, `healthy_instance_count`,
`historical_instance_count`); see
[Architecture: fleet status](architecture.md#fleet-status). Nothing is
rewritten in the database to compute them.

## GitHub authentication and delivery

Rudder uses separate GitHub capabilities rather than one shared credential:

| Capability | Configuration and role |
| --- | --- |
| GitHub OAuth | The OAuth client settings below authenticate web users and complete the CLI's browser-mediated human login. |
| GitHub App | The App settings below grant installation-scoped access to selected repositories for discovery, source checkout, and PR comments. |
| Signed webhooks | `RUDDER_GITHUB_WEBHOOK_SECRET` authenticates push and pull-request deliveries before Rudder changes deployment state. |
| GitHub Packages | Operators authenticate npm separately to install `@sidhxntt/rudder`; this is CLI distribution, not application-image storage. |

GitHub OAuth browser sign-in uses:

- `RUDDER_GITHUB_OAUTH_CLIENT_ID`
- `RUDDER_GITHUB_OAUTH_CLIENT_SECRET`
- `RUDDER_GITHUB_OAUTH_REDIRECT_URI`
- `RUDDER_WEB_URL`

Repository import and signed delivery use the GitHub App settings:

- `RUDDER_GITHUB_APP_ID`
- `RUDDER_GITHUB_APP_SLUG`
- either `RUDDER_GITHUB_APP_PRIVATE_KEY` or
  `RUDDER_GITHUB_APP_PRIVATE_KEY_FILE`
- `RUDDER_GITHUB_WEBHOOK_SECRET`

The callback and webhook URLs configured in GitHub must match the reachable
Rudder endpoints. Do not place a private key directly in shell history.

### Who can use which GitHub App installation

The App's credentials can read every account the App is installed on, so the
control plane decides per signed-in user which installations the import flow
exposes. Rudder is self-hosted and not multi-tenant; this rule only keeps
GitHub OAuth users out of accounts that are not theirs:

| Signed-in user | Installations they may list and import from |
| --- | --- |
| The admin (the account whose email is `RUDDER_ADMIN_EMAIL`) | Every installation of the App. |
| A GitHub OAuth user | Only an installation on their own personal GitHub account: account type `User` and account ID equal to their immutable GitHub user ID. The login is never compared. |
| Anyone else | None. |

Organization installations are admin-only, because the OAuth sign-in stores no
GitHub user token and Rudder therefore cannot check organization membership.
The same check runs on every route that takes an `installation_id`
(`/github/import/repositories`, `/github/import/branches`,
`/github/import/preview`, `POST /github/imports`); an installation the user may
not use answers `404 GitHub installation not found.` before any repository
content is read. Webhook deliveries are unaffected: they use the installation
recorded on an existing import.

A GitHub user whose App is installed only on an organization therefore sees an
empty list. The web import dialog and the CLI wizard then explain this rule and
keep the install link, rather than sending the user back to GitHub's install
page (where the App already shows as installed). Install the App on your own
personal account, or ask the admin to import from the organization. The list
never names accounts a user may not use.

For CLI installation from GitHub Packages, follow the
[scoped npm registry instructions](../cli/node/README.md#install-from-github-packages).
The token used by npm needs package-read access; it is not a Rudder session,
GitHub OAuth credential, or GitHub App installation token. Deployed application
images use the local development registry or the target cloud's registry
(Artifact Registry, ECR, or ACR) instead.

## Local GitHub webhook delivery

> **Status.** The webhook route, HMAC verification, and PR-environment
> lifecycle described here are **Implemented** in
> [`routers/webhooks.py`](../control-plane/rudder_cp/routers/webhooks.py) and
> [`services/environments.py`](../control-plane/rudder_cp/services/environments.py).
> These relay instructions are documentation only: the smee.io and Cloudflare
> quick-tunnel paths below are **not yet Verified** by a recorded end-to-end
> run against GitHub.

GitHub cannot reach `localhost`. Both local stacks publish the control plane on
`http://localhost:8000`: `docker-compose.dev.yml` maps `8000:8000`, and
`docker-compose.kind.yml` is an override that keeps that mapping. The receiver
is `POST /webhooks/github`. It handles three `X-GitHub-Event` values:

| Event | Behavior |
| --- | --- |
| `ping` | Returns `202` with `"detail": "pong"`. Useful as a first delivery check. |
| `push` | For `refs/heads/<branch>`, queues one deployment per service whose `source_repo` and `source_branch` match, deduplicated by service and commit SHA. Branch deletions and tags are ignored. |
| `pull_request` | `opened`, `reopened`, and `synchronize` create or update the PR environment for a same-repository PR; `closed` (merged or not) destroys it. A PR from a fork is acknowledged with `"ignored: pull request from a fork"` and builds nothing (see [Pull requests from forks](#pull-requests-from-forks)). Other actions are ignored. |

Every other event, including `installation`, is acknowledged with `202` and
`"ignored event: <name>"`; it changes nothing.

### Where the secret must match

The same value goes in two places:

1. The GitHub App's **Webhook secret** field (App settings, General).
2. `RUDDER_GITHUB_WEBHOOK_SECRET` in the repository-root `.env`, which
   `config.py` reads as `github_webhook_secret`.

Only the `control-plane` container reads it. In `docker-compose.dev.yml` it
gets `.env` through `env_file`. In Kind mode, `docker-compose.kind.yml` is
layered on top of the dev file and does not override that variable, so the
value still comes from the same `.env`. The `agent` container also loads `.env`
but never reads the webhook secret.

Settings are read when the process starts, and Compose reads `env_file` when it
creates the container. After you edit `.env`, recreate the container, because
`restart` alone keeps the old environment:

```bash
docker compose -f docker-compose.dev.yml up -d --force-recreate control-plane
# Kind mode: make kind-control-plane (it already uses --force-recreate)
```

In the App's **Permissions & events**, subscribe to **Push** and **Pull
request**. Posting the PR-environment comment also needs write access to
pull requests (or issues), because the comment goes through the issues
comments API. Rudder lists the PR's comments to find the one it posted before
and edits it, which the same permission covers.

### Signature verification always runs

Local delivery uses the same code path as production. There is no
development bypass flag, and none should be added. A relay must deliver
GitHub's signed request, not a stand-in for it. The route:

- returns `503 webhook_not_configured` if `RUDDER_GITHUB_WEBHOOK_SECRET` is
  empty. It refuses unsigned traffic instead of accepting it;
- computes HMAC-SHA256 over the exact raw request body and compares it in
  constant time with `X-Hub-Signature-256` (`sha256=<hex>`). It reads the
  payload only after that check passes;
- returns `401 bad_signature` when the header is missing, is not `sha256=`,
  or does not match.

To diagnose a failed delivery, open the App's **Advanced** tab, then **Recent
Deliveries**, and read the response code and body:

| Response | Likely cause |
| --- | --- |
| `503 webhook_not_configured` | The secret is not in the running container. It may be missing from `.env`, or the container was not recreated after the edit. |
| `401 bad_signature` on every delivery | Secret mismatch. Check for stray quotes, whitespace, or a trailing newline in `.env`. Check that the App's secret was not rotated without updating `.env`, and that the container was recreated. |
| `401 bad_signature` on some deliveries only | Something between GitHub and Rudder changed the body bytes, for example a relay that re-serializes JSON, re-encodes characters, or decompresses or rewrites the payload. Signatures cover the exact bytes. Try the other relay option to isolate it. |
| `403` | The route never returns `403`. Something in front of the control plane (tunnel, proxy, or edge challenge) rejected the request before Rudder saw it. |
| Timeout or connection error | The relay is not running, the URL changed, or nothing is listening on `localhost:8000`. |

To check the secret locally without GitHub, sign a `ping` yourself. This goes
through the same verification:

```bash
read -rs WEBHOOK_SECRET   # paste the secret; it is not echoed or stored in history
body='{"zen":"local signature check"}'
sig=$(printf '%s' "$body" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | sed 's/^.* //')
curl -i http://localhost:8000/webhooks/github \
  -H 'Content-Type: application/json' -H 'X-GitHub-Event: ping' \
  -H "X-Hub-Signature-256: sha256=$sig" --data-binary "$body"
unset WEBHOOK_SECRET
```

A `202` with `"pong"` means the container holds that secret. A `401` means it
does not.

### Option A: smee.io relay

1. Create a channel at <https://smee.io/new>.
2. Set the channel URL (`https://smee.io/<channel>`) as the GitHub App's
   **Webhook URL** and keep the webhook **Active**.
3. Run the client next to the local stack:

   ```bash
   npx smee-client --url https://smee.io/<channel> --target http://localhost:8000/webhooks/github
   ```

smee forwards the original delivery's body and headers, including
`X-Hub-Signature-256` and `X-GitHub-Event`, so verification works without
changes. If a delivery that contains unusual characters fails with
`bad_signature` while others pass, suspect the relay's re-serialization (see
the table above) and compare with Option B.

A smee channel is a public URL. Anyone who knows it can watch the payloads
stream through it, including repository names, branch names, and commit
metadata. That is acceptable for a throwaway test App on a test repository.
Do not use it for real or private repositories.

### Option B: Cloudflare quick tunnel

```bash
cloudflared tunnel --url http://localhost:8000
```

Set the printed `https://<random>.trycloudflare.com/webhooks/github` as the
App's **Webhook URL**. Quick tunnels need no Cloudflare account. The hostname
changes on every run, so update the App each time you restart the tunnel.

The tunnel forwards the request unchanged, but it exposes the **whole**
control plane to the internet, not just the webhook: login, the API, and
node-agent registration. Before you start one, replace every default in `.env`.
That means a strong `RUDDER_ADMIN_PASSWORD` (not `change-me`), a real
`RUDDER_ADMIN_EMAIL`, generated `RUDDER_JWT_SECRET` and `RUDDER_SECRET_KEYS`,
and a generated `RUDDER_AGENT_SHARED_SECRET` (the setting otherwise defaults
to `secret`). Stop the tunnel when you finish testing.

### Testing PR environments end to end

This is what the code does for each step. You can use either relay.

1. **Connect a test repository.** Install the App on a private test repository
   and import it into a project. A PR only produces an environment in a
   project whose **production** environment holds a service whose
   `source_repo` equals the repository's `owner/name` **and** whose
   `source_branch` equals the PR's base branch (`pull_request.base.ref`, the
   branch it merges into). If two projects imported `main` and `develop` of
   the same repository, a PR into `main` previews only the first. When no
   project tracks the base branch the delivery returns `202` with
   `"detail": "ignored: no production service tracks the pull request's base branch"`.
   A project that already has an environment for that PR number keeps it
   updated on later deliveries (pushes, redelivery, a changed base branch),
   and `closed` removes it, whatever branch its production tracks. The PR
   comment additionally needs the App import record for that project and
   repository. Open the PR from a branch of that repository, not from a fork:
   fork PRs never get an environment.
2. **Open a PR.** The `pull_request` `opened` delivery clones the production
   service graph into a new environment named
   `pr-<number>-<first 8 hex characters of the project id>`. The clone uses the
   PR head branch and copies the production variables. It then queues
   deployments for the head SHA. Each project is capped at
   `RUDDER_GITHUB_PR_ENVIRONMENT_LIMIT` PR environments (default `10`). A PR
   that would go over the cap gets no environment, but the delivery still
   succeeds: it returns `202` with
   `"detail": "ignored: PR environment limit reached"` and the `limit`, so
   GitHub does not retry it. On `opened` and `reopened`, Rudder tries to
   comment on the PR naming the limit and `RUDDER_GITHUB_PR_ENVIRONMENT_LIMIT`.
   It uses the same App installation as the queued comment. `synchronize` does
   not repeat that comment. A failed comment is logged and does not fail the
   delivery. Once another PR closes (or the limit is raised), push a commit or
   reopen the PR to get an environment. Existing PR environments keep updating
   while the cap is reached. **Implemented** and unit tested; not yet Verified
   against GitHub.
3. **Find the URL.** System hostnames are
   `{service}.{environment}.{RUDDER_BASE_DOMAIN}`, so with the local default
   `RUDDER_BASE_DOMAIN=localhost` the address is
   `http://<service>.pr-<number>-<project-id-prefix>.localhost`. Rudder keeps
   one PR-environment comment per project on the PR and edits it in place:
   each delivery that queues a new deployment sets it to "deployment queued
   for `<sha>`", and once the health-gated release is live the reconciler sets
   it to "ready for `<sha>`" through a retrying outbox. The comment starts with
   a hidden marker (`<!-- rudder:pr-environment:<project-id> -->`) that Rudder
   uses to find it again; only a bot comment with that marker is edited, and if
   it was deleted Rudder posts a new one. A redelivered event for a commit that
   is already queued does not touch the comment. A failed GitHub call is
   logged and never fails the webhook delivery, because the environment and
   deployment rows are already committed; the ready notice is retried by the
   outbox.
   - **Kind runtime:** the ingress is on host port 80, so the commented URL
     works as written.
   - **Docker runtime:** Traefik is published on
     `${RUDDER_TRAEFIK_HTTP_PORT:-8082}`. `docker-compose.dev.yml` passes the
     same `RUDDER_TRAEFIK_HTTP_PORT` to the control plane (default `8082`), and
     the queued and ready comments include it
     (`http://<service>.pr-<number>-<prefix>.localhost:8082`). With port `80`,
     or with `RUDDER_TLS_MODE=acme` (HTTPS on 443), no port is added. If you
     run the control plane outside that Compose file, set
     `RUDDER_TRAEFIK_HTTP_PORT` to the port Traefik is published on.
     **Implemented** and unit tested. The web UI's service links do not add
     this port yet.
4. **Push to the PR branch.** GitHub sends `pull_request` `synchronize` and a
   `push`. Both queue a deployment for the new SHA. The second delivery is
   recognized as a duplicate for that service and commit and skipped.
5. **Close or merge the PR.** The `closed` delivery deletes the environment.
   On the Docker runtime that removes its containers. On Kubernetes it removes
   the namespace and waits up to
   `RUDDER_KUBERNETES_NAMESPACE_DELETION_TIMEOUT_SECONDS` for it to disappear.
   Then it removes the environment's domains, services, and catalog rows.

For repeat tests, use **Redeliver** on a delivery under the App's **Advanced**
tab instead of opening new PRs. The handlers are idempotent by PR number and
commit SHA. A redelivered `opened` returns `"updated"` without creating a
second environment, and a redelivered `closed` returns `"already absent"`.

### Pull requests from forks

> **Status.** **Implemented** in
> [`services/environments.py`](../control-plane/rudder_cp/services/environments.py)
> and unit tested in
> [`tests/test_pr_environments.py`](../control-plane/tests/test_pr_environments.py)
> and
> [`tests/test_deployments_api.py`](../control-plane/tests/test_deployments_api.py).
> Not yet Verified against a real fork PR on GitHub.

A PR environment is a clone of production, including its variables, built from
the PR head commit. For a fork that commit is code from outside the project, so
Rudder never builds it. A `pull_request` delivery counts as same-repository
only when `pull_request.head.repo` is present and matches the delivery's
`repository` (the base repository that services are matched against) by
`full_name` and, when both carry one, by repository `id`. `pull_request.base.repo`,
when present, must match the same repository. Everything else is treated as a
fork, including a deleted fork, which GitHub reports as `head.repo: null`.

For a fork PR:

- `opened`, `reopened`, and `synchronize` create no environment, copy no
  variables, and queue no deployment. The delivery returns `202` with
  `"detail": "ignored: pull request from a fork"`, so GitHub records a
  successful delivery and does not retry. Redelivery returns the same result
  and still changes nothing.
- On `opened` and `reopened`, Rudder tries to post one comment telling the
  author that no preview environment was created because the pull request comes
  from a fork, why (a preview copies production, including its variables), and
  what to do instead (push the branch to the repository and open the pull
  request from there). It uses the same App
  installation as the "deployment queued" comment, so it is skipped when the
  repository has no import record. A failed comment is logged and does not
  fail the delivery. `synchronize` does not comment, so pushes to the fork do
  not repeat the notice. Redelivering an `opened` event can post the notice
  again.
- `closed` is a no-op that returns the same `ignored` detail. If an
  environment for that PR number already exists (for example, one created
  before this rule), it is still torn down and the delivery returns
  `"destroyed"`.

There is no setting to allow fork PRs.

## Runtime selection

`RUDDER_RUNTIME=docker` selects the Docker/node-agent path.
`RUDDER_RUNTIME=kubernetes` selects the Kubernetes adapter and requires the
matching Kubernetes settings. One control plane drives exactly one cluster,
chosen by `RUDDER_KUBERNETES_TARGET`:

| Target | Meaning | Status |
|---|---|---|
| `kind` (default) | Local Kind cluster reached through a kubeconfig | Verified locally |
| `gke` | The control plane runs inside a GKE cluster | Verified (historical, through 2026-08-15); paused for cost |
| `eks` | The control plane runs inside an EKS cluster | Implemented (contract-tested), not Verified |
| `aks` | The control plane runs inside an AKS cluster | Implemented (contract-tested), not Verified |

A signed-in user can read the selected target, but nothing else about it,
from `GET /platform/runtime`: `runtime`, `target` (`docker`, `kind`, `gke`,
`eks` or `aks`), a display `label`, and a verification `status`/`status_label`
matching the table above. It never returns a project, account, region, domain,
registry, bucket or credential. The web app shows it in the top bar and the
workspace overview, and `rudder status` prints it as a `Runtime` row.

The value selects one `CloudProvider` module at startup (see
[Architecture: the cloud-provider seam](architecture.md#the-cloud-provider-seam)).
Settings that belong to another target are refused at load time: GCS backup
settings require `gke`, `RUDDER_AWS_REGION` and the AWS backup settings require
`eks`, the Azure backup settings require `aks`, and a backup identity broker URL
is refused on `kind`.

Important shared controls include:

- `RUDDER_KUBERNETES_KUBECONFIG` (Kind only; managed targets use the mounted
  ServiceAccount)
- `RUDDER_KUBERNETES_NAMESPACE_PREFIX`
- `RUDDER_KUBERNETES_INGRESS_CLASS`
- `RUDDER_KUBERNETES_WORKLOAD_POOL`
- `RUDDER_KUBERNETES_READINESS_TIMEOUT_SECONDS` (also bounds how long a
  rollback waits for a stopped release to become ready again)
- `RUDDER_KUBERNETES_RELEASE_RETENTION` (default `5`, 1 to 50): how many
  superseded, stopped releases each service keeps as rollback targets. A
  superseded release is scaled to zero once a newer one is live and the
  `RUDDER_DRAIN_SECONDS` window (default `10`) has passed; older
  releases beyond this count are pruned and can no longer be restored (see
  [Architecture: release lifecycle](architecture.md#release-lifecycle-stopped-rollback-targets-and-retention))
- `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR` and
  `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT` (the egress rule CloudNativePG
  Pods need to reach the Kubernetes API)
- `RUDDER_KUBERNETES_POSTGRES_OPERATOR` (`off` or `cloudnativepg`)

For local Kind, use `make kind-up`, `make kind-control-plane`, and
`make verify-kind`. `make verify-kind-standalone` proves directly created
services (no GitHub import) on the same cluster: a `traefik/whoami`
Docker-image service and a Postgres template, in a fresh environment namespace
that it removes afterwards; it takes the same endpoint, MinIO backup and
timeout variables. The verifiers wait up to
`RUDDER_VERIFY_KIND_TIMEOUT_SECONDS` (default `300`) for each workload,
CloudNativePG cluster and backup to become ready. On a loaded laptop the CNPG
operator can lose its leader lease and the cluster turns healthy only minutes
later; the failure message then says it may be host load. Free up CPU and
memory, or raise the limit, for example
`RUDDER_VERIFY_KIND_TIMEOUT_SECONDS=600 make verify-kind` (also read by
`make verify-kind-standalone` and `make verify-kind-gcs`). It is a verifier setting only; the control plane's own
wait is `RUDDER_KUBERNETES_READINESS_TIMEOUT_SECONDS`. `RUDDER_LOCAL_KUBERNETES_AUTO_BOOTSTRAP` (read by the web
app, not the control plane) controls whether a local GitHub import may
start/reuse the Kind runtime automatically.

**Kind pitfall: a stale kube context.** `make kind-control-plane`,
`make verify-kind`, `make verify-kind-standalone`, and `make verify-kind-gcs` look up the Kind API-server
endpoint with `kubectl`, through the `kind-rudder-kind` context in your own
kubeconfig (not `infra/kind/kubeconfig`). If that context is missing, or still
points at a Kind cluster you have since recreated, the lookup fails. The
targets used to carry on and set `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR=/32`,
and CloudNativePG Pods then could not reach the API. They now stop with
`Kind API-server endpoint lookup failed` instead. Refresh the context with
`kind export kubeconfig --name rudder-kind`, or run `make kind-up` again, which
also regenerates `infra/kind/kubeconfig` (the copy the control-plane container
uses); then rerun `make kind-control-plane`. To read the endpoint through a
different context, pass `KIND_CONTEXT=<context>` to `make`.

On the Docker runtime, `RUDDER_TRAEFIK_HTTP_PORT` (default `8082`) is the host
port Traefik's plain-HTTP entrypoint is published on. `docker-compose.dev.yml`
publishes Traefik and configures the control plane with the same variable, and
URLs that Rudder writes (PR comments) append it unless it is `80`. See
[Testing PR environments end to end](#testing-pr-environments-end-to-end).

## Managed clusters (GKE, EKS, AKS)

Every managed target shares these startup rules, checked in this order, with
one error message per rule:

- `RUDDER_RUNTIME=kubernetes`;
- `RUDDER_KUBERNETES_WORKLOAD_POOL` is `platform` or `workloads` (GKE allows
  only `platform`, because its 12-vCPU topology has no workloads pool);
- a non-localhost `RUDDER_KUBERNETES_PUBLIC_DOMAIN`, equal to
  `RUDDER_BASE_DOMAIN`;
- `RUDDER_KUBERNETES_CERTIFICATE_ISSUER` is set;
- `RUDDER_REGISTRY` is not a local registry (`localhost:` or `kind-registry:`);
- no static `RUDDER_KUBERNETES_BACKUP_S3_*` credentials.

A managed target also counts as a public deployment, so the
[unsafe-default-secrets guard](#unsafe-default-secrets-on-public-deployments)
applies.

## GKE and public routing

The GKE control plane validates the shared rules above at startup, plus an
Artifact Registry registry and the GCS backup rules below. The Cloud Build
settings are checked when a build starts: a build fails with a clear message
until all five are set. The principal runtime settings are:

- `RUDDER_GCP_PROJECT_ID`, `RUDDER_GCP_REGION`
- `RUDDER_GCP_BUILD_SOURCE_BUCKET`, `RUDDER_GCP_BUILD_LOGS_BUCKET`
- `RUDDER_GCP_BUILD_SERVICE_ACCOUNT`
- `RUDDER_REGISTRY`
- `RUDDER_BASE_DOMAIN`, `RUDDER_KUBERNETES_PUBLIC_DOMAIN`
- `RUDDER_KUBERNETES_CERTIFICATE_ISSUER`
- `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR`

The platform bootstrap script also requires operator inputs such as
`RUDDER_GKE_CLUSTER`, workload-identity service accounts, delegated DNS names,
the immutable control-plane image digest, and the Secret Manager container.
Those inputs are validated at the start of
[`infra/gcp/scripts/bootstrap-platform.sh`](../infra/gcp/scripts/bootstrap-platform.sh).
Follow [GKE operations](gke-operations.md) rather than trying to infer the
production sequence from individual manifests.

## EKS (AWS)

> **Status: Implemented (contract-tested), not Verified.** Nothing has run
> against a real AWS account. See [EKS operations](eks-operations.md).

`RUDDER_KUBERNETES_TARGET=eks` adds these startup rules to the shared ones:

| Setting | Rule |
|---|---|
| `RUDDER_AWS_REGION` | Required; must be an AWS region name. It selects the ECR endpoint and is passed to CloudNativePG as `AWS_REGION` and `AWS_DEFAULT_REGION`. |
| `RUDDER_REGISTRY` | An ECR repository prefix in that region, such as `123456789012.dkr.ecr.<region>.amazonaws.com/rudder`. The runtime role may push only to `repository/rudder/*`, so keep the prefix at `/rudder`; validation does not enforce that suffix. |
| `RUDDER_BUILDKIT_ADDR` and `RUDDER_BUILDKIT_TLS_*` | Required: see [BuildKit mTLS](#buildkit-mtls-eks-and-aks). |

The control plane creates one ECR repository per service
(`rudder/<service_id>`) before a build and pushes with a short-lived ECR token.
Its AWS credentials come from EKS Pod Identity, never from a key. The overlay
`infra/aws/kubernetes/control-plane.yaml` sets these values from bootstrap
inputs.

## AKS (Azure)

> **Status: Implemented (contract-tested), not Verified.** Nothing has run
> against a real Azure subscription. See [AKS operations](aks-operations.md).

`RUDDER_KUBERNETES_TARGET=aks` adds these startup rules to the shared ones:

| Setting | Rule |
|---|---|
| `RUDDER_REGISTRY` | `<name>.azurecr.io/rudder`, the Terraform output `registry`. Validation accepts any `<name>.azurecr.io/<path>`, but the runbook and overlays use the `/rudder` prefix. |
| `RUDDER_BUILDKIT_ADDR` and `RUDDER_BUILDKIT_TLS_*` | Required: see [BuildKit mTLS](#buildkit-mtls-eks-and-aks). |

The control plane authenticates to ACR with its Entra Workload ID token; the
overlay `infra/azure/kubernetes/control-plane.yaml` and the control-plane
ServiceAccount carry the Workload ID annotation and label.

## BuildKit mTLS (EKS and AKS)

> **Status: Implemented and contract-tested** (`infra/kubernetes/buildkit/`,
> `control-plane/tests/test_buildkit_platform_contract.py`,
> `test_buildkit_registry_auth.py`). Not yet run on a cloud.

EKS and AKS build customer images with the in-cluster rootless BuildKit
component in `rudder-build`. An unauthenticated builder would run anyone's
Dockerfile steps, so a managed target refuses to start unless BuildKit is
dialled over mTLS:

| Setting | Default | Meaning |
|---|---|---|
| `RUDDER_BUILDKIT_ADDR` | `tcp://registry:1234` | The BuildKit address. A managed BuildKit target refuses this Compose default; the overlays use `tcp://buildkitd.rudder-build.svc.cluster.local:1234`. |
| `RUDDER_BUILDKIT_TLS_CA_FILE` | empty | CA that signed the BuildKit server certificate. |
| `RUDDER_BUILDKIT_TLS_CERT_FILE` | empty | Client certificate presented to BuildKit. |
| `RUDDER_BUILDKIT_TLS_KEY_FILE` | empty | Client key. |
| `RUDDER_BUILDKIT_TLS_SERVER_NAME` | empty | Optional SNI name; overrides the address host. |

TLS is on only when all three files are set. cert-manager issues the server
certificate into `rudder-build` and the client certificate into
`rudder-system`; the control plane mounts the client Secret and re-reads the
files on every build. `buildkitd` does not reload its own certificate, so
restart it after a renewal
(`kubectl -n rudder-build rollout restart deployment/buildkitd`). The CA is a
cluster-wide `ClusterIssuer`, so anyone who can create cert-manager
`Certificate` objects in the cluster could mint a client certificate; keep
that permission to platform operators. GKE keeps Cloud Build, and
`make gke-bootstrap` does not install BuildKit. Kind uses the Compose BuildKit
without TLS.

## Backups

A physical PostgreSQL backup is offered only when one target's backup
configuration is complete. Each managed cloud uses its own workload identity
and never a static key; its identity-ready flag stays `false` until the backup
identity broker is live and the path is proven.

| Target | Settings | Ready when |
|---|---|---|
| `kind` | `RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT`, `_S3_BUCKET`, `_S3_ACCESS_KEY`, `_S3_SECRET_KEY`, `_S3_REGION` (default `us-east-1`) | all four of endpoint, bucket, and keys are set (local MinIO) |
| `gke` | `RUDDER_KUBERNETES_BACKUP_GCS_BUCKET`, `RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT`, `RUDDER_KUBERNETES_BACKUP_GCS_IDENTITY_READY` | bucket, service account, flag, and broker URL are set |
| `eks` | `RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET`, `RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY` | bucket, flag, and broker URL are set |
| `aks` | `RUDDER_KUBERNETES_BACKUP_AZURE_STORAGE_ACCOUNT`, `RUDDER_KUBERNETES_BACKUP_AZURE_CONTAINER`, `RUDDER_KUBERNETES_BACKUP_AZURE_CLIENT_ID` (the backup identity's client ID), `RUDDER_KUBERNETES_BACKUP_AZURE_IDENTITY_READY` | all three, the flag, and the broker URL are set |

All targets share `RUDDER_KUBERNETES_BACKUP_SCHEDULE` (CloudNativePG six-field
cron, default `0 0 2 * * *`). GKE, EKS, and AKS share
`RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL`, the private ClusterIP address
of the backup identity broker. Setting an identity-ready flag without its
bucket or broker URL is a startup error. Managed-target validation rejects
static S3 credentials.

Backup, read-replica and storage operations (which also need
`RUDDER_KUBERNETES_POSTGRES_OPERATOR=cloudnativepg` and a catalog-managed
PostgreSQL service) are applied in place to the CloudNativePG cluster; they
never re-release the application.

A successful backup request is not proof of recoverability; use a restore
drill. Rudder has **no product restore API**: `POST
/services/{id}/operations/data/restore` always answers `422`. Point-in-time
recovery from the MinIO backup is Verified on Kind by driving CloudNativePG
directly ([Phase 3](phases/phase-3.md#database-restore-drill-2026-12-21)).

### Backup identity broker

The broker is a separate Pod with its own cloud permission. It does not read
the control-plane settings or `.env`; it reads only these environment
variables, which belong on the broker Deployment (each cloud's
`backup-identity-broker.yaml` sets them):

| Broker target | Variables |
|---|---|
| `gke` | `RUDDER_GCP_PROJECT_ID`, `RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT`. `RUDDER_KUBERNETES_TARGET` may stay unset: the broker defaults to `gke`, as in the shared GKE manifest. |
| `eks` | `RUDDER_KUBERNETES_TARGET=eks`, `RUDDER_AWS_REGION`, `RUDDER_AWS_EKS_CLUSTER_NAME`, `RUDDER_KUBERNETES_BACKUP_AWS_ROLE_ARN` |
| `aks` | `RUDDER_KUBERNETES_TARGET=aks`, `RUDDER_AZURE_SUBSCRIPTION_ID`, `RUDDER_AZURE_RESOURCE_GROUP`, `RUDDER_AZURE_BACKUP_IDENTITY_NAME`, `RUDDER_AZURE_AKS_OIDC_ISSUER_URL` (must be `https://`) |

A missing or malformed variable makes the broker answer `503` with the reason.
It serves `POST /internal/backup-identities/cloudnativepg` to bind a
CloudNativePG ServiceAccount and
`DELETE /internal/backup-identities/cloudnativepg/{namespace}` to unbind a
deleted environment's namespace. The control plane calls it with a 10-second
HTTP timeout, and caps a whole unbind at 15 seconds; an unbind failure is
logged and does not block environment deletion. See
[Architecture: the backup identity broker](architecture.md#the-backup-identity-broker).

## CLI

The Node/TypeScript CLI recognizes:

- `RUDDER_URL` for the control-plane endpoint;
- `RUDDER_TOKEN` as a process-local automation credential;
- `RUDDER_CONFIG` to override the local config-file path;
- `RUDDER_WEB_URL` for the "Open in web" link the import wizard prints (the
  GitHub authorization URL comes from the control plane).

Interactive credentials and selected context are stored in the local config
file. Treat that file as sensitive. See [`cli/README.md`](../cli/README.md).

## Optional AI assistance

Rudder Advisor's deterministic repository scan does not require a model key.
Model-assisted diagnosis and Ask Rudder require an operator-supplied
`OPENAI_API_KEY`. `RUDDER_ASSISTANT_MODEL` (default `gpt-4.1-mini`) picks the
Ask Rudder model. `RUDDER_ADVISOR_REPOSITORY_ROOT` is the directory under
which Advisor may scan local checkouts; when it is unset, scanning answers
`503`. Repository content and logs are untrusted inputs;
model output is advisory and has no direct mutation authority.

## Control-plane settings reference

Every field of `Settings` in
[`config.py`](../control-plane/rudder_cp/config.py), read from the environment
with the `RUDDER_` prefix (the OpenAI key is read as `OPENAI_API_KEY`).
Sections above explain the ones that need judgment.

| Group | Variables (default) |
|---|---|
| Database and sessions | `RUDDER_DATABASE_URL` (local Compose Postgres; `postgresql://` URIs are accepted), `RUDDER_SECRET_KEYS`, `RUDDER_JWT_SECRET`, `RUDDER_JWT_TTL_SECONDS` (`43200`) |
| Seeded admin | `RUDDER_ADMIN_EMAIL` (`you@example.com`), `RUDDER_ADMIN_PASSWORD` (`change-me`, refused on a public deployment) |
| GitHub | `RUDDER_GITHUB_TOKEN` (optional fallback token for source checkout), `RUDDER_GITHUB_WEBHOOK_SECRET`, `RUDDER_GITHUB_APP_ID`, `RUDDER_GITHUB_APP_SLUG`, `RUDDER_GITHUB_APP_PRIVATE_KEY`, `RUDDER_GITHUB_APP_PRIVATE_KEY_FILE`, `RUDDER_GITHUB_OAUTH_CLIENT_ID`, `RUDDER_GITHUB_OAUTH_CLIENT_SECRET`, `RUDDER_GITHUB_OAUTH_REDIRECT_URI`, `RUDDER_WEB_URL` (`http://localhost:3000`), `RUDDER_GITHUB_PR_ENVIRONMENT_LIMIT` (`10`) |
| AI | `OPENAI_API_KEY`, `RUDDER_ASSISTANT_MODEL` (`gpt-4.1-mini`), `RUDDER_ADVISOR_REPOSITORY_ROOT` |
| Docker runtime and routing | `RUDDER_TLS_MODE` (`off` or `acme`), `RUDDER_BASE_DOMAIN` (`localhost`), `RUDDER_ACME_EMAIL` (documents the address; Traefik's own `infra/traefik/traefik.yml` holds the ACME e-mail), `RUDDER_AGENT_URL` (`http://agent:9000`), `RUDDER_AGENT_SHARED_SECRET` (`secret`, refused on a public deployment), `RUDDER_DOCKER_NETWORK` (`rudder`), `RUDDER_TRAEFIK_DYNAMIC_DIR` (`/traefik/dynamic`), `RUDDER_TRAEFIK_HTTP_PORT` (`8082`), `RUDDER_RECONCILER_INTERVAL_SECONDS` (`10`), `RUDDER_NODE_HEARTBEAT_STALE_SECONDS` (`30`) |
| Health and drain | `RUDDER_HEALTH_TIMEOUT_SECONDS` (`60`), `RUDDER_HEALTH_INTERVAL_SECONDS` (`2`), `RUDDER_HEALTH_START_GRACE_SECONDS` (`5`), `RUDDER_HEALTH_SUCCESSES_REQUIRED` (`1`), `RUDDER_DRAIN_SECONDS` (`10`) |
| Logs | `RUDDER_BUILD_LOG_DIR` (`/var/log/rudder/builds`), `RUDDER_RUNTIME_LOG_DIR` (`/var/log/rudder/runtime`) |
| Builds and registry | `RUDDER_REGISTRY` (`localhost:5000`), `RUDDER_BUILDKIT_ADDR` (`tcp://registry:1234`), `RUDDER_BUILDKIT_TLS_CA_FILE`, `RUDDER_BUILDKIT_TLS_CERT_FILE`, `RUDDER_BUILDKIT_TLS_KEY_FILE`, `RUDDER_BUILDKIT_TLS_SERVER_NAME` |
| GCP (GKE) | `RUDDER_GCP_PROJECT_ID`, `RUDDER_GCP_REGION`, `RUDDER_GCP_BUILD_SOURCE_BUCKET`, `RUDDER_GCP_BUILD_LOGS_BUCKET`, `RUDDER_GCP_BUILD_SERVICE_ACCOUNT` |
| AWS (EKS) | `RUDDER_AWS_REGION` |
| Kubernetes | `RUDDER_RUNTIME` (`docker`), `RUDDER_KUBERNETES_TARGET` (`kind`), `RUDDER_KUBERNETES_KUBECONFIG`, `RUDDER_KUBERNETES_NAMESPACE_PREFIX` (`rudder`), `RUDDER_KUBERNETES_INGRESS_CLASS` (`nginx`), `RUDDER_KUBERNETES_WORKLOAD_POOL` (`platform`), `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR`, `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT` (`443`), `RUDDER_KUBERNETES_CERTIFICATE_ISSUER`, `RUDDER_KUBERNETES_LOCAL_DOMAIN` (`localhost`), `RUDDER_KUBERNETES_PUBLIC_DOMAIN`, `RUDDER_KUBERNETES_READINESS_TIMEOUT_SECONDS` (`180`), `RUDDER_KUBERNETES_RELEASE_RETENTION` (`5`), `RUDDER_KUBERNETES_NAMESPACE_DELETION_TIMEOUT_SECONDS` (`60`), `RUDDER_KUBERNETES_NAMESPACE_DELETION_POLL_SECONDS` (`1`), `RUDDER_KUBERNETES_POSTGRES_OPERATOR` (`off`) |
| Backups | `RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT`, `RUDDER_KUBERNETES_BACKUP_S3_BUCKET`, `RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY`, `RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY`, `RUDDER_KUBERNETES_BACKUP_S3_REGION` (`us-east-1`), `RUDDER_KUBERNETES_BACKUP_SCHEDULE` (`0 0 2 * * *`), `RUDDER_KUBERNETES_BACKUP_GCS_BUCKET`, `RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT`, `RUDDER_KUBERNETES_BACKUP_GCS_IDENTITY_READY` (`false`), `RUDDER_KUBERNETES_BACKUP_AWS_S3_BUCKET`, `RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY` (`false`), `RUDDER_KUBERNETES_BACKUP_AZURE_STORAGE_ACCOUNT`, `RUDDER_KUBERNETES_BACKUP_AZURE_CONTAINER`, `RUDDER_KUBERNETES_BACKUP_AZURE_CLIENT_ID`, `RUDDER_KUBERNETES_BACKUP_AZURE_IDENTITY_READY` (`false`), `RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL` |

Unlisted defaults are empty. The backup identity broker's own variables are
listed under [Backup identity broker](#backup-identity-broker), and the node
agent's `RUDDER_AGENT_*` variables under
[Node agent settings](#node-agent-settings); they are not control-plane
settings. `RUDDER_AGENT_URL` and `RUDDER_AGENT_SHARED_SECRET` are the exception:
both are control-plane settings, and the shared secret is also read by the
agent.

## Authoritative references

- Local defaults: [`.env.example`](../.env.example)
- Control-plane validation: [`config.py`](../control-plane/rudder_cp/config.py)
- Node agent settings: [`agent/rudder_agent/config.py`](../agent/rudder_agent/config.py)
- GKE Terraform inputs: [`infra/gcp/terraform/variables.tf`](../infra/gcp/terraform/variables.tf)
- GKE operator inputs: [`bootstrap-platform.sh`](../infra/gcp/scripts/bootstrap-platform.sh)
- EKS Terraform inputs: [`infra/aws/terraform/variables.tf`](../infra/aws/terraform/variables.tf);
  operator inputs: [`infra/aws/scripts/bootstrap-platform.sh`](../infra/aws/scripts/bootstrap-platform.sh)
- AKS Terraform inputs: [`infra/azure/terraform/variables.tf`](../infra/azure/terraform/variables.tf);
  operator inputs: [`infra/azure/scripts/bootstrap-platform.sh`](../infra/azure/scripts/bootstrap-platform.sh)
- Provider rules: [`runtime/providers/`](../control-plane/rudder_cp/runtime/providers/)
- CLI configuration: [`cli/README.md`](../cli/README.md)

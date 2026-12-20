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

Start and migrate the local stack:

```bash
docker compose -f docker-compose.dev.yml up -d
docker compose -f docker-compose.dev.yml run --rm control-plane alembic upgrade head
docker compose -f docker-compose.dev.yml restart control-plane
```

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

For CLI installation from GitHub Packages, follow the
[scoped npm registry instructions](../cli/node/README.md#install-from-github-packages).
The token used by npm needs package-read access; it is not a Rudder session,
GitHub OAuth credential, or GitHub App installation token. Deployed application
images use the local development registry or GCP Artifact Registry instead.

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
| `pull_request` | `opened`, `reopened`, and `synchronize` create or update the PR environment; `closed` (merged or not) destroys it. Other actions are ignored. |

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
comments API.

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
   and import it into a project. A PR only produces an environment when the
   project's **production** environment holds a service whose `source_repo`
   equals the repository's `owner/name`. The PR comment additionally needs the
   App import record for that project and repository.
2. **Open a PR.** The `pull_request` `opened` delivery clones the production
   service graph into a new environment named
   `pr-<number>-<first 8 hex characters of the project id>`. The clone uses the
   PR head branch and copies the production variables. It then queues
   deployments for the head SHA. Each project is capped at
   `RUDDER_GITHUB_PR_ENVIRONMENT_LIMIT` PR environments (default `10`); above
   the cap the delivery fails with `pr_environment_limit_reached`.
3. **Find the URL.** System hostnames are
   `{service}.{environment}.{RUDDER_BASE_DOMAIN}`, so with the local default
   `RUDDER_BASE_DOMAIN=localhost` the address is
   `http://<service>.pr-<number>-<project-id-prefix>.localhost`. Rudder posts a
   "deployment queued" comment on the PR. Once the health-gated release is
   live, the reconciler posts a "ready" comment through a retrying outbox.
   - **Kind runtime:** the ingress is on host port 80, so the commented URL
     works as written.
   - **Docker runtime:** Traefik is published on
     `${RUDDER_TRAEFIK_HTTP_PORT:-8082}`. Add that port to the URL
     (`http://<service>.pr-<number>-<prefix>.localhost:8082`); the PR comment
     does not include it.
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

The handler does not treat pull requests from forks differently. On a
repository that accepts outside PRs, a fork PR receives a PR environment built
from the fork's head commit with the production variables copied in. Keep
local testing to a private repository you control.

## Runtime selection

`RUDDER_RUNTIME=docker` selects the Docker/node-agent path.
`RUDDER_RUNTIME=kubernetes` selects the Kubernetes adapter and requires the
matching Kubernetes settings. Important shared controls include:

- `RUDDER_KUBERNETES_TARGET` (`kind` locally or `gke` for the cloud reference)
- `RUDDER_KUBERNETES_KUBECONFIG`
- `RUDDER_KUBERNETES_NAMESPACE_PREFIX`
- `RUDDER_KUBERNETES_INGRESS_CLASS`
- `RUDDER_KUBERNETES_WORKLOAD_POOL`
- `RUDDER_KUBERNETES_READINESS_TIMEOUT_SECONDS`

For local Kind, use `make kind-up`, `make kind-control-plane`, and
`make verify-kind`. `RUDDER_LOCAL_KUBERNETES_AUTO_BOOTSTRAP` controls whether a
local GitHub import may start/reuse the Kind runtime automatically.

## GKE and public routing

The GKE control plane validates that the runtime target, public domain,
certificate issuer, registry, build buckets, build identity, and workload pool
form a coherent configuration. The principal runtime settings are:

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

## Backups

Local Kind/S3-compatible backup testing uses the
`RUDDER_KUBERNETES_BACKUP_S3_*` group. The GKE reference uses native GCS and
Workload Identity through:

- `RUDDER_KUBERNETES_BACKUP_GCS_BUCKET`
- `RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT`
- `RUDDER_KUBERNETES_BACKUP_GCS_IDENTITY_READY`
- `RUDDER_KUBERNETES_BACKUP_IDENTITY_BROKER_URL`
- `RUDDER_KUBERNETES_BACKUP_SCHEDULE`

GKE validation rejects static S3 credentials. A successful backup request is
not proof of recoverability; use a restore drill.

## CLI

The Node/TypeScript CLI recognizes:

- `RUDDER_URL` for the control-plane endpoint;
- `RUDDER_TOKEN` as a process-local automation credential;
- `RUDDER_CONFIG` to override the local config-file path;
- `RUDDER_WEB_URL` when constructing the browser authorization URL.

Interactive credentials and selected context are stored in the local config
file. Treat that file as sensitive. See [`cli/README.md`](../cli/README.md).

## Optional AI assistance

Rudder Advisor's deterministic repository scan does not require a model key.
Model-assisted diagnosis and Ask Rudder require an operator-supplied
`OPENAI_API_KEY`. Repository content and logs are untrusted inputs; model output
is advisory and has no direct mutation authority.

## Authoritative references

- Local defaults: [`.env.example`](../.env.example)
- Control-plane validation: [`config.py`](../control-plane/rudder_cp/config.py)
- GKE Terraform inputs: [`infra/gcp/terraform/variables.tf`](../infra/gcp/terraform/variables.tf)
- GKE operator inputs: [`bootstrap-platform.sh`](../infra/gcp/scripts/bootstrap-platform.sh)
- CLI configuration: [`cli/README.md`](../cli/README.md)

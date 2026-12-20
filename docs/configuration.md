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
| `RUDDER_BASE_DOMAIN` is not `localhost` or `*.localhost` | Generated routes are real DNS names. This one rule already covers both public paths. ACME cannot issue a certificate for localhost, and the GKE validator requires `RUDDER_BASE_DOMAIN` to equal a non-localhost `RUDDER_KUBERNETES_PUBLIC_DOMAIN`. It also catches a public Docker host served over plain HTTP. |
| `RUDDER_TLS_MODE=acme` | An explicit request for public Let's Encrypt certificates. |
| `RUDDER_KUBERNETES_TARGET=gke` | The production cluster target. |

The second and third rows overlap the first. They are listed so the guard does
not depend on the domain rule or the GKE validator staying exactly as they are
today. `RUDDER_TLS_MODE` alone was not enough: the GKE manifest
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
with `openssl rand -hex 32`. `RUDDER_AGENT_SHARED_SECRET` must match the value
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
the rollout.

**Out of scope.** The Phase 2 private GCP lab (`deploy/gcp/`) keeps
`RUDDER_BASE_DOMAIN=localhost` and is reached through IAP, so the startup guard
does not cover it. Its Compose file already requires `RUDDER_AGENT_SHARED_SECRET`
through `${...:?}`.

**Agent authentication.** `/nodes/register` and `/nodes/heartbeat` compare
`X-Rudder-Agent-Secret` in constant time. On a public deployment they also
reject every request when the configured secret is empty, which repeats the
startup rule at the request boundary. Local Compose keeps accepting a blank
secret, because `.env.example` leaves it blank on both the control plane and
the agent.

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

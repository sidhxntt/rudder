# Features: the Rudder operator experience

For the source-level ownership, execution boundary, safety behavior, and
verification behind every feature group, read the
[Engineering implementation guide](implementation-guide.md).

This page describes what a user sees and what component makes it work. It uses
the labels **implemented**, **verified**, and **planned/mapped** defined in
[overview.md](overview.md).

## Railway-style workspace — implemented

Rudder's authenticated Next.js workspace provides an environment canvas and
resource controls around it. A project can contain production, staging, or PR
environments. Services appear as graph nodes, with relationship edges and
canvas placement retained as part of the environment's declarative state.

The interface is not merely a dashboard. It calls resource APIs for project
creation, environment cloning, service editing, variables, domains,
deployments, operations, imports, Advisor acceptance, logs, and metrics. That
same API contract is available to the CLI. The top bar shows which runtime
target the control plane drives and how far it is verified
(`GET /platform/runtime`).

The workspace page creates an empty project (**New project**, `POST
/projects`, with its `production` environment) beside **Import from GitHub**.
On an environment canvas, **Add service** creates a repository service, a
Docker-image service, or a reviewed Postgres, Redis or MySQL service — the same
routes as `rudder service create` and `rudder service template`. Adding a
service does not deploy it. When the control plane runs the Kubernetes runtime,
the panel says the service will run in the environment's namespace, reachable by
name from the other services there (and, on GKE, EKS or AKS, that a Docker
image must be an immutable registry digest). A deploy the runtime cannot
release (`422 kubernetes_managed_by_import`, `kubernetes_service_name_conflict`
or `kubernetes_image_not_allowed`) is shown with the server's reason. Environments keep their real names everywhere (a local
`production` is still `production`; the runtime badge says it runs locally),
and **Clone environment** always creates a non-production copy. A failed
release is labelled by the stage that failed (`build failed` or `deploy
failed`), never as live.

## Manual repository import and deployment — implemented

The import flow uses GitHub App installations, repository/branch discovery,
and a preview before confirmation. Rudder then either normalizes a supported
repository Compose file or generates a conservative plan from supported source
signals. The resulting services can be deployed manually, with build and
runtime evidence available afterward.

A repository Compose file (`compose.yaml`, `compose.yml`, `docker-compose.yaml`
or `docker-compose.yml`) is enough on its own: a branch with a `Dockerfile` and
a Compose file but no `package.json` previews and imports its Compose graph. A
missing `package.json` only means no Node add-ons or processes are proposed; a
`package.json` that exists but is not a valid JSON object is refused. Without a
Compose file, Rudder generates a plan only for a Node.js Express app, so a
branch with neither is refused with `422` at preview and at confirm, and an
invalid Compose file is a `422` at preview too.

The installations the import flow lists are scoped to the signed-in user: the
admin sees every installation of the App, and a GitHub OAuth user sees only the
one on their own personal account. Organization installations are admin-only
(see [configuration](configuration.md#who-can-use-which-github-app-installation)).

**Naming rule.** The import creates a project named `<repository> import`. The
public `web` Compose service, which owns the application's URL, becomes a Rudder
service named after the repository (lowercased and hostname-safe, at most 32
characters), not after its Compose name, because that name is the host label of
its system domain (`<name>.production.<base domain>`), which must be unique.
Importing the same repository again names it `<repository>-2`, `-3` and so on.
Its Compose name (for example `web`) is kept: it is the member's private
network and Kubernetes name. Every other Compose service keeps its Compose
name. The import review shows the application's Rudder name before anything is
created, and the preview response carries it as `app_service_name`.

On the Kubernetes runtime, a stateful Compose member (role database, cache,
broker, search or storage) runs as a StatefulSet with a PersistentVolumeClaim.
Its data directory is, in order: the volume Rudder recorded for a catalog
add-on, the target of the first named volume the Compose service declares
(`name:/path` or `{type: volume, source, target}`), or the documented data
directory of a recognised official image (`postgres` →
`/var/lib/postgresql/data`, `redis` and `valkey/valkey` → `/data`, `mysql` and
`mariadb` → `/var/lib/mysql`, `mongo` → `/data/db`). Any other stateful image
without a named volume fails its release with a message asking for a named
volume for its data. The Docker runtime is unchanged: it runs the reviewed
Compose file, volumes included.

Why confirmation matters: repository analysis is helpful, but an automatic
guess should not create a database, expose a route, or commit deployment intent
without a person reviewing it.

## Automatic GitHub deployment — implemented when GitHub is configured

Signed GitHub webhooks queue the same deployment workflow used by the manual
flow. Pull-request events can create a full, capped preview environment from a
source graph. Close/merge events remove the preview. Rudder keeps one
PR-environment comment per project on the pull request and edits it as each
push is queued and goes live, rather than adding a comment per push. A durable
notification record lets Rudder retry its ready update instead of losing it
during a brief GitHub outage, and a GitHub failure never fails the webhook.

**Operator dependency:** this feature needs a configured GitHub App, webhook
secret, reachable callback/webhook URL, and the appropriate repository
installation. Those credentials are intentionally not part of the repository.

## Vercel-style release URLs — implemented

Rudder maintains two kinds of domain target:

- A **stable service URL** follows the live deployment; this is the ordinary
  application address.
- A **deployment-pinned URL** names one immutable release; it is useful for
  review, debugging, and proving which release was observed.

Rollbacks move the stable alias to a healthy earlier deployment. They do not
rebuild an artifact.

Only a publicly routed service gets a deployment-pinned URL. A private
database, cache or worker has no route, so it gets neither a pinned URL nor
(for a directly created `database`-kind or data-role service) a system
hostname: it is reached by name inside the environment. Pinned URLs that
releases of such a service were given before this rule are removed once when
the control plane's worker starts; a domain you pinned yourself is never
removed.

**On the Kubernetes runtime a pinned URL serves only while its release is
running.** A release that has been superseded is stopped (scaled to zero, its
CronJobs suspended) so it stops holding the namespace's CPU, memory and Pod
quota; its objects stay, and restoring it scales it back up and waits for
readiness before the stable route moves. While it is stopped, its pinned URL
has no backend to answer. Only the most recent
`RUDDER_KUBERNETES_RELEASE_RETENTION` (default 5) stopped releases are kept per
service; older ones are pruned: their objects and pinned URL are removed, the
deploy history marks them **pruned**, and they can only be redeployed from
their commit, not restored. A release that one of your own domains is pinned to
is never pruned. On the Docker runtime superseded releases keep running and
their pinned URLs keep answering.

Every domain the API returns carries a `url` computed by the control plane
(`public_url` in `control-plane/rudder_cp/services/domains.py`): HTTPS under
`RUDDER_TLS_MODE=acme` unless the domain opted out of TLS, plain HTTP
otherwise, and on the Docker runtime the Traefik port
(`RUDDER_TRAEFIK_HTTP_PORT`, 8082 by default), for example
`http://web.production.localhost:8082`. The web links service and
deployment-pinned URLs through that field, and `rudder domain list` prints it,
so neither client rebuilds a URL from the hostname.

## Application and frontend support — implemented

The generic application route supports Dockerfiles and generated build
instructions for common backend patterns. The frontend detector recognizes
Vite, Create React App, Astro static sites, and Next static exports. Static
outputs become unprivileged nginx images with SPA fallback and cache behaviour;
Next SSR remains an ordinary long-running application container.

This is intentionally one execution model: static output is still a container
artifact, and SSR already behaves like an app server.

## Service graph, managed dependencies, and private networking — implemented

An environment can include an app, worker, PostgreSQL, Redis, or other
reviewed catalog services. Variables can wire connections through private
references. Public access is opt-in per service; databases and caches are not
given public routes or hostnames.

In Kubernetes, the graph becomes private services in one namespace with
default-deny network policy. In the local Docker path, Traefik reaches only
containers on the Rudder network. The exact runtime implementation is detailed
in [architecture.md](architecture.md).

On the Kubernetes runtime this holds for services created directly as well as
for a GitHub import: a repository service, a Docker-image service, or a
Postgres, Redis or MySQL template deploys into the environment's namespace with
the same quota, network policy, readiness gate and public-route rules, reaches
the environment's other services by name, and accepts the same operations
(scale, resources, autoscaling, rollback, and CloudNativePG backup, read
replicas and storage for the Postgres template). Status: **Verified locally on
Kind** by `make verify-kind-standalone`
([evidence](evidence/kind-local-2026-12-21-standalone.md); product path in the
[end-to-end runs](evidence/kind-local-2026-12-21-e2e.md)); GKE, EKS and AKS
are Implemented (contract-tested), not Verified, for directly created services.

## Environments and pull-request previews — implemented

Cloning creates a new declarative service graph: services, encrypted variables,
and layout are copied; deployments, live instances, historical logs, domains,
and data volumes are not. The clone gets its own system hostname only for a
service that has one in the source, so a database or cache that is private in
production stays private in the copy. That choice makes “clone production to
staging” a safe configuration operation rather than an accidental data copy.

PR environments are ephemeral branches of this design. They are limited by
configuration and automatically cleaned up by relevant GitHub events: closing
or merging the pull request deletes the environment, its namespace and every
row it owns, including the queued or sent PR comment record of a deployment
that went live. A pull request previews only the projects whose production
service is built from the branch it merges into (its base branch): a PR into
`main` does not preview a project that imported `develop` of the same
repository. A project that already has an environment for the PR keeps it
updated. Only
pull requests from branches of the connected repository get one; fork PRs are
acknowledged and ignored, so outside code never runs with production variables.
When Rudder declines a preview, it tells the PR author why in a PR comment:
either the PR comes from a fork, or the project is at its PR environment limit.
Both comments say what to do next.

## Operations and observability — implemented

Rudder retains deployment/build logs, runtime logs, instance health, CPU and
memory samples, and deployment history. It offers durable operation requests
for actions such as scale, resources, rollout, rollback, scheduled and one-off
jobs, backup, and observability configuration. There is no restart
operation. Operations are executed by the control plane/reconciler, not by
a browser making privileged infrastructure calls. A request the active runtime
would never apply is refused with `422` and its reason, and the dashboard
disables that control and shows the same reason: on the Docker runtime only
restoring a release takes effect, and on Kubernetes every service the runtime
releases is operated (see
[Architecture: observability and operations](architecture.md#observability-and-operations)).

On Kubernetes most operations (scale, resources, autoscaling, placement,
rollout, jobs, observability) re-release the live image with the new settings;
that release has the same commit as the one before it, so the deploy history
in the web and `rudder status` label it **operations** rather than showing an
unexplained duplicate. Database operations (backup, read replicas, storage)
never re-release the application: they are applied in place to the
CloudNativePG cluster, and no deployment row is added.

Runtime logs are readable in both clients. The web's service panel has a
**Runtime logs** tab beside **Build logs**: while the service has a running
instance it follows `GET /services/{id}/runtime-log` over SSE, and when nothing
is running it reads the retained output once (`follow=false`) and says the
service is not running. If nothing has been collected yet it says so, and while
an instance is running it retries until the worker collects the first snapshot.
The CLI equivalent is `rudder logs SERVICE --runtime [--follow]`.
Only instances of the live release are collected. Where the collected logs are
stored, and how long they survive, is in
[Configuration: log storage](configuration.md#log-storage).

Database restore is not one of them. A restore request is accepted only to be
refused with `422`, because Rudder has no recovery-cluster cutover. Restoring a
CloudNativePG backup is an operator procedure, proven on Kind by
`make verify-kind` (see [Phase 3](phases/phase-3.md#database-restore-drill-2026-12-21)).

Eligible Kubernetes application workloads can persist autoscaling bounds and
CPU/memory targets. Rudder reconciles those settings as a Kubernetes
`HorizontalPodAutoscaler`; manual replica intent and HPA intent are mutually
exclusive. Docker workloads and GKE cluster/node capacity are not autoscaled by
Rudder.

Persistent Docker volumes have a special rule: they are node-local and cannot
be safely rescheduled to a new host as though their data moved with them. The
Kubernetes model uses StatefulSets/PVCs and CloudNativePG (on Kind and GKE,
and in the not-yet-verified EKS and AKS providers) for the PostgreSQL
durability contract.

## CLI — implemented

`rudder` is a TypeScript/Node CLI. It supports:

- interactive GitHub browser sign-in and project onboarding;
- an interactive launcher for deploy, status, logs, services, variables, and
  an AI status summary;
- explicit commands and `--json` output for automation, covering projects,
  environments, services, variables, domains, deploys (`deploy --follow`
  waits for the release log, says when the deployment is live, and exits
  non-zero on a failure, naming whether the build or the deploy stage
  failed), deployment
  history and rollback, logs, metrics, nodes, GitHub import, Advisor and Ask
  Rudder;
- service operations: reading state, compare-and-swap intent updates, and
  idempotent operation requests (scale, resources, autoscaling, placement,
  rollout, rollback, backup, read replicas, storage, schedules, jobs,
  observability). Database restore is not offered because the control plane
  refuses it;
- compact status, detailed raw status, and optional AI summary views;
- followed logs and readable error/cancellation contracts, including the
  control plane's own validation and sign-in messages.

`rudder status` prints one line per service for the deployment it is serving:
the live one, or the newest when none is live (so after a rollback it shows the
rolled-back-to release, not the newer superseded one). A newer deployment that
is still in flight or has failed is named beside it (`latest 9100cab failed`).
A Compose child such as a managed database reports its release owner's
deployment. When the control plane reports its runtime target, a `Runtime` row
heads the output.

The CLI remains deliberately thin: a script still talks to the control plane,
so its state is immediately visible in the web workspace. It can use
`RUDDER_TOKEN` for non-interactive automation.

## Rudder Advisor and Ask Rudder — implemented, read-only AI enhancement

Advisor scans a local repository checkout and returns a proposed graph. The UI
renders proposed services as ghost nodes; acceptance uses ordinary service APIs
and validates the target environment. Advisor cannot autonomously apply an
entire plan.

The build-failure diagnosis API and Ask Rudder panel can use OpenAI to phrase
explanations from bounded, redacted context. They are intentionally read-only.
If `OPENAI_API_KEY` is not configured, Rudder does not fabricate an AI answer;
the deterministic system remains available and reports the missing optional
capability clearly.

## What these features are not

Rudder is not currently a hosted multi-tenant Railway/Vercel replacement, a
serverless functions platform, a billing system, a Docker or cluster/node
autoscaler, or a global edge/CDN. Its autoscaling scope is an HPA for eligible
Kubernetes application workloads. It is a self-hosted deployment control plane
with a carefully scoped container and Kubernetes runtime. That honesty matters
when planning a real production adoption.

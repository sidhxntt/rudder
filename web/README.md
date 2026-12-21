# web

Next.js 15 App Router + React Flow canvas. Scaffolded in Phase 1 step 10.
The design system is [`../DESIGN.md`](../DESIGN.md); its values live in `styles/tokens.css`.

---

## Running it

```bash
npm install
npm run dev        # http://localhost:3000
npm run typecheck  # tsc --noEmit
npm run build
```

The control plane must be running on `:8000` (`docker compose -f
../docker-compose.dev.yml up -d`). Point elsewhere with `RUDDER_API_URL`.

## The seam

Every data access in this tree goes through `lib/api.ts`, and it is the only
file that calls `fetch`. `lib/types.ts` is transcribed from the live
`GET /openapi.json`, schema by schema. `lib/queries.ts` is the TanStack Query
layer over that seam; components call those hooks and nothing else.

Logs are the exception to "everything is a query": `GET
/deployments/{id}/build-log` and `GET /services/{id}/runtime-log` are SSE
streams, not documents, so `build-logs.tsx` and `runtime-logs.tsx` subscribe to
`api.streamBuildLog` and `api.streamRuntimeLog` directly. It is read with
`fetch` + `AbortSignal` rather than `EventSource`, because `EventSource` cannot
see a 404 and would reconnect forever against a deployment that never built.

## Auth

`POST /auth/token` returns a bearer token *and* sets an httpOnly `rudder_token`
cookie. This app uses the cookie and nothing else — the token in the response
body is dropped on the floor, and no JWT is ever written to `localStorage`.

That only works same-origin. The control plane mounts no CORS middleware, so a
browser fetch from `:3000` to `:8000` is cross-origin and unreadable — ports are
not part of a *site* (so the `SameSite=Lax` cookie is content) but they are part
of an *origin*. So `next.config.ts` rewrites `/api/*` onto the control plane and
`lib/api.ts` only ever calls `/api/...`. No preflight, no CORS config, cookie
sent automatically, SSE passes through unbuffered.

A 401 from any query or mutation lands in the cache-level handler in
`app/providers.tsx`, which drops the whole app back to `app/login-screen.tsx`.

## Service status

`Service` has no status column. `lib/status.ts` derives one from Deployments
(intent) and Instances (fact). The case that matters: a Deployment can sit at
`live` while its Instance is `stopped` — the control plane shifted traffic and
the container died afterwards. The URL 503s. That renders `failed`, never
`live`.

## Release failure stage

A Deployment has no stage column, and the build-log stream's `end` frame says
only `succeeded` (the release went live) or `failed`, for the whole release.
`failedStage` in `lib/status.ts` reads the stage from `image_tag`: the deploy
worker sets it once an image exists (a finished build, a managed image, or the
image a rollback reuses) and before any container starts. So a failed
deployment with an image is labelled **deploy failed** and one without is
**build failed** — in the build-log header, the Deploys tab and the detail
panel's "latest release" notice. A failure is always in the failed colour, and
the header's follow control reads **Log complete** once the log has ended
rather than "Following".

## Creating projects and services

- **New project** (workspace page, `create-project-dialog.tsx`) calls `POST
  /projects`, the same route as `rudder project create`; the control plane
  creates the `production` environment with it. **Import from GitHub** stays
  the way to start from a repository.
- **Add service** (the `+` canvas action, or the empty canvas's button;
  `add-service.tsx`) creates a repository service (`POST
  /environments/{id}/services` with `source_repo`), a Docker-image service (the
  same route with `build_config.managed_image` and no repository, so nothing is
  built), or a reviewed database (`POST
  /environments/{id}/database-templates/postgres|redis|mysql`). These are the
  CLI's `service create` and `service template`. Adding never deploys.
- **Kubernetes runtime.** That runtime releases directly created services as
  well as GitHub-imported graphs. When `GET /platform/runtime` reports
  `runtime: "kubernetes"`, the add panel (`KubernetesRuntimeNotice`) says the
  service will run in the environment's namespace, reachable by name from the
  other services there, and on GKE, EKS or AKS that a Docker image must be an
  immutable registry digest. A deploy the runtime cannot release (`422
  kubernetes_managed_by_import`, `kubernetes_service_name_conflict`,
  `kubernetes_image_not_allowed`, or an older control plane's
  `kubernetes_requires_import`) is shown under the Deploy button with the
  server's reason instead of a generic "deploy request failed".

## Environment names

Environments are shown by their real name everywhere: a local `production`
environment is `production` in the sidebar, the top bar and the CLI. Where it
runs (Local Docker, Kind, …) is the runtime badge's job. **Clone environment**
always creates a non-production copy (`POST /environments/{id}/clone` sets
`is_production=false`); it suggests `staging` when cloning production.

## Public URLs

A service's link and each deployment-pinned link come from the Domain's `url`
field, which the control plane computes (`public_url` in
`control-plane/rudder_cp/services/domains.py`). On local Docker that URL carries
the Traefik port (`http://web.production.localhost:8082`); building
`http://{hostname}` in the browser would miss it. `domainUrl` in
`lib/status.ts` falls back to that construction only when a control plane too
old to send `url` answers.

## Runtime target and honest capability states

- **Runtime target: Implemented.** `RuntimeBadge` (`app/runtime-badge.tsx`)
  reads `GET /platform/runtime` once per session and shows the target the
  control plane drives (Local Docker, Kind, GKE, EKS or AKS) in the top bar,
  with its verification status in the workspace overview. The wording comes
  from the server, so the UI never calls EKS or AKS verified.
- **Database restore: not offered.** The operations panel shows backup, read
  replica and storage controls only when the server's capability flags allow
  them, and always states that database restore is unavailable in Rudder
  (`POST /services/{id}/operations/data/restore` answers `422`) and is an
  operator procedure. "Restore" in the Release section means repointing an
  earlier immutable release, which needs no build.
- **Operations the runtime will not apply.** The panel reads
  `operations_available`, `rollback_available` and `unavailable_reasons` from
  `GET /services/{id}/operations?format=envelope` and disables or hides each
  control the server refuses, showing the server's reason: on the Docker
  runtime only restoring a release takes effect (every other request answers
  `422`); on Kubernetes every service the runtime releases is operated.
  Blue/green and canary are labelled as needing a traffic manager, and Grafana
  as a recorded request that Rudder does not deploy.
- **Environment actions.** A failed clone, destroy or rename shows its error in
  the top bar; a Kubernetes namespace teardown that did not finish (`503`,
  `kubernetes_namespace_teardown_failed`) says the environment was kept and
  that destroying it again retries. PR environments carry a `PR #N` tag.
- **Ask Rudder.** The dock reads `enabled` and `model_generated` from the
  assistant response: a fixed reply is credited to Rudder, not the model, and
  the footer says when model access is disabled.

## Logs, metrics, and canvas edges

- **Runtime logs: Implemented, covered by unit tests.** The detail panel's
  "Runtime logs" tab renders `runtime-logs.tsx`, which reads
  `GET /services/{id}/runtime-log` through `api.streamRuntimeLog` — the same
  `fetch` + `AbortSignal` SSE reader as build logs. While the service has a
  running instance it follows the log (the stream has no end frame and is
  aborted on unmount or when the service changes); with nothing running it
  reads the retained output once (`follow=false`) and says the service is not
  running. A 404 (nothing collected) retries while an instance is running,
  because the worker collects snapshots periodically, and otherwise reads "No
  runtime output". Only the most recent 2,000 lines stay on screen; `rudder
  logs SERVICE --runtime` streams the whole collected log. Runtime logs are
  keyed by the service itself, so a Compose member shows its own output.
- **Metrics: Implemented.** `api.listServiceMetrics` calls
  `GET /services/{id}/metrics?window=…`, `useServiceMetrics` in
  `lib/queries.ts` polls it, and the detail panel's Analytics tab
  (`analytics.tsx`) charts the retained CPU and memory samples. Switching to
  that tab is covered by unit tests (`detail-panel-tabs.test.tsx`); the charts
  themselves are not.
- **Canvas edges: Implemented, covered by unit tests.** `composeEdges` in
  `canvas.tsx` draws an "included in release" edge from an imported Compose
  release's route-owning service to each service that shares its lifecycle
  (`canvas-edges.test.ts`). The edge records release ownership, not an
  application-level dependency. Advisor proposals add dashed ghost edges from
  `composeAdvisorGraph` (`advisor-graph.test.ts`).

## What is deliberately not here

- **Variable values.** The API never returns them (they are `value_encrypted` on
  the table). They render masked with an edit affordance; the mask is not a
  reveal toggle, there is nothing to reveal.
- **Edges inferred from variables.** Service-to-service links read out of
  reference variables are not drawn, because the API never returns variable
  values.
- **Reconciliation around `canvas_x/canvas_y`.** D6 — layout is UI metadata.
  Drag persists through `PATCH /services/{id}` carrying nothing but the two
  coordinates, and nothing reads it back. A stored `(0, 0)` — the server-side
  default — is treated as "never placed" and drawn in a fallback grid slot, so a
  fresh environment does not stack every node on one point. That fallback is not
  written back; only a drag persists.

## Tokens

[`../DESIGN.md`](../DESIGN.md) documents the system and `styles/tokens.css`
holds its values. The homepage is the brand source of truth (owner decision,
2026-12-21): the console uses the same dusk palette, Fraunces headlines, Inter
Tight interface text, white pill actions, and green only for live state and the
release path. `tailwind.config.ts` maps every token into the Tailwind theme
through `color-mix(… var(--rd-…) …)`, so opacity modifiers such as
`bg-accent/5` work — there is not one hex literal anywhere in this tree outside
`styles/tokens.css`. Shared component classes (`rd-btn`, `rd-btn-primary`,
`rd-btn-secondary`, `rd-field`, `rd-serif`, `rd-serif-sm`, `rd-label`) live in
`app/globals.css`, and `app/layout.tsx` self-hosts both typefaces through
`next/font`.

The one exception is `components/rudder-hero.tsx`, the homepage's first screen
(adapted from the Construct Design "Tessel" hero). It is a self-contained
drop-in (React only, its CSS inside it), so its colours live in that file; its
accent defaults to `--rd-accent`'s value. Its two photographs live in
`public/design/websites/tessel/` (`hills.webp`, `treeline.webp`). The flowchart
in its window is the control plane's release logic: push → resolve the Compose
graph and build → health-check the new instance → shift traffic (live) or mark
the deployment failed; a failed build keeps the current release, and every run
is recorded. The rest of the homepage continues the hero's evening through the
`--rd-dusk-*` and `--rd-petal-*` tokens, and the console is drawn from the same
dusk ramp.

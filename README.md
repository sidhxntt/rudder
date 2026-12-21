# Rudder

Rudder is a self-hosted deployment control plane for turning a Git repository
or Compose-style service graph into running services. It provides a visual,
Railway-style canvas and a terminal CLI, while keeping deployment state,
releases, logs, metrics, domains, and rollback decisions in one control plane.

It is a learning build, designed for a **single operator/tenant** today. Its
controlled GKE beta is paused for cost as of 2026-12; Kind is the active
development target. It is not a hosted multi-tenant PaaS. GCP is the cloud
reference with historical live evidence. AWS (EKS) and Azure (AKS) providers
and Terraform foundations are **Implemented (contract-tested), not Verified**:
none of it has run against a real AWS account or Azure subscription.

## What it does

- Import repositories and service graphs from GitHub.
- Build immutable container releases and promote traffic only after health
  checks succeed.
- Run services locally with Docker or through a Kubernetes runtime adapter
  with one provider per cluster: Kind locally, GKE as the production
  reference, and EKS and AKS as implemented but unverified targets.
- Keep private dependencies private, expose only explicitly public services,
  and support stable service URLs plus deployment-pinned review URLs.
- Create isolated environments and GitHub pull-request preview environments.
- Operate deployments, logs, metrics, rollbacks, domains, variables, and
  service topology from the web canvas or the `rudder` CLI.
- Offer proposal-only AI assistance through Rudder Advisor, build diagnosis,
  and the read-only Ask Rudder experience.

## Architecture at a glance

```text
GitHub / CLI / Web canvas
          |
          v
FastAPI control plane + PostgreSQL
          |
          +-- builds and immutable image registry
          +-- Docker node-agent runtime (local / legacy multi-host)
          `-- Kubernetes runtime + one CloudProvider (Kind / GKE / EKS / AKS)
                   |
                   v
          isolated environment workloads, routes, logs, and metrics
```

The control plane owns desired state. Runtime adapters create the actual
workloads, and reconciliation compares the two. A failed candidate release
does not replace a healthy live release; rollback repoints the stable route to
a healthy immutable release instead of rebuilding it. On Kubernetes a
superseded release is stopped (scaled to zero) and kept as a rollback target,
so a rollback first scales it back up and waits for readiness.

## Repository layout

```text
control-plane/  FastAPI, PostgreSQL models, deployments, runtime adapters
agent/          Docker node agent for local and multi-host runtimes
web/            Next.js / React Flow operator canvas
cli/node/       Node.js / TypeScript `rudder` CLI
infra/          Kind, portable Kubernetes (platform, BuildKit), and GCP, AWS,
                and Azure Terraform/platform assets
scripts/        Wiki renderer, local reset, and read-only cloud leftovers checks
docs/           Beginner-friendly architecture, phase, cloud, and stack guides
```

## Local development

Prerequisites: Docker Compose, Python, Node.js, and a local `.env` based on
`.env.example`.

```bash
cp .env.example .env
# Set RUDDER_SECRET_KEYS, RUDDER_JWT_SECRET, and RUDDER_ADMIN_* values.
# RUDDER_AGENT_SHARED_SECRET may stay blank locally: the control plane and the
# node agent both read it from this .env. Set a unique value before exposing
# the stack beyond your machine.

docker compose -f docker-compose.dev.yml up -d
docker compose -f docker-compose.dev.yml run --rm control-plane alembic upgrade head
docker compose -f docker-compose.dev.yml restart control-plane
```

Useful local endpoints:

```bash
curl http://localhost:8000/healthz  # control plane
curl http://localhost:9000/healthz  # Docker node agent
```

## Documentation

The repository [documentation index](docs/index.md) is the source of truth.
The [Rudder GitHub Wiki](https://github.com/sidhxntt/rudder/wiki) is generated
from it; publishing the Wiki is an
[open owner step](docs/index.md#open-owner-decisions). Together, they cover:

- [Overview](docs/overview.md) — problem, concepts, and phased strategy
- [Architecture](docs/architecture.md) — deployment flow and boundaries
- [Features](docs/features.md) — UI, CLI, GitHub, previews, releases, and AI
- [Engineering challenges](docs/engineering-challenges.md) — Phase 0–9
  problems, solutions, evidence, and remaining boundaries
- [Technology stack](docs/tech-stack.md) — components and rationale
- [Configuration](docs/configuration.md) — local, GitHub, Kubernetes, GKE,
  EKS, AKS, BuildKit, backup, CLI, and optional AI settings
- [GKE operations](docs/gke-operations.md) — preflight, Terraform, bootstrap,
  verification, capacity gates, recovery boundaries, and pause/resume
- [EKS operations](docs/eks-operations.md) and
  [AKS operations](docs/aks-operations.md) — owner-run AWS and Azure runbooks
  (Implemented, not Verified)
- [Multi-cloud mapping](docs/multi-cloud.md) — status by target, the GCP
  reference, the EKS and AKS providers, and the `CloudProvider` interface
- [Phase 4 evidence](docs/evidence/phase-4-controlled-beta.md) — dated,
  point-in-time controlled-beta verification and remaining gates
- Kind evidence, [2026-12-20](docs/evidence/kind-local-2026-12-20.md),
  [2026-12-21](docs/evidence/kind-local-2026-12-21.md) and
  [2026-12-21, directly created services](docs/evidence/kind-local-2026-12-21-standalone.md)
  — local end-to-end runs, including a CloudNativePG point-in-time recovery
- [Phase 0–9 retrospectives](docs/phases/) — design choices, challenges,
  verification, operations, and cost considerations

GitHub has distinct responsibilities in Rudder: OAuth authenticates people,
the GitHub App grants installation-scoped repository access, signed webhooks
deliver trusted source events, and GitHub Packages distributes the npm CLI.
GitHub Packages is not the deployment image registry; the GCP reference uses
Artifact Registry for application releases (ECR on EKS, ACR on AKS).

To update the published Wiki after changing these documents, use the
[Wiki publishing guide](docs/wiki-publishing.md).

## Scope and status

Rudder has progressed from a single-host Docker deployment path through
multi-host and Kubernetes runtime work, a private GKE landing zone, isolated
environments, operations, frontend releases, AI assistance, and CLI parity.
The detailed documents distinguish what is implemented, what has verification
evidence, and what remains future work. Read those status labels before using
the project as a production platform.

**GKE status (2026-12): paused for cost.** The controlled GKE beta is not
currently operating. The [Phase 4 evidence](docs/evidence/phase-4-controlled-beta.md)
remains valid but historical: it was recorded through 2026-08-15 and is not a
statement about a live cluster today. Kind is the active development target.
The teardown and resume procedure is in
[GKE operations: Pausing and resuming GKE](docs/gke-operations.md#pausing-and-resuming-gke).

| Target or capability | Status |
|---|---|
| Kind (local) | Verified: [2026-12-20](docs/evidence/kind-local-2026-12-20.md), [2026-12-21](docs/evidence/kind-local-2026-12-21.md), [directly created services](docs/evidence/kind-local-2026-12-21-standalone.md) |
| GKE | Verified (historical, through 2026-08-15); paused for cost; resume with the [one-session checklist](docs/gke-operations.md#resume-checklist-one-paid-session) |
| EKS (AWS) and AKS (Azure) | Implemented (contract-tested), not Verified; never run on either cloud |
| Rootless BuildKit (EKS/AKS builds) | Implemented and contract-tested |
| Database restore | CloudNativePG point-in-time recovery proven on Kind; Rudder has **no restore API** (the endpoint returns `422`) |

Multi-tenancy, an HA control plane, and autoscaling beyond workload-level HPA
are not built. Decisions still waiting on the owner are listed under
[Open owner decisions](docs/index.md#open-owner-decisions).

The GKE reference used one shared regional cluster. A three-zone
`e2-standard-2` node pool requires six vCPUs; the recorded project-wide
`CPUS_ALL_REGIONS` quota was already 12 used of 12, so a dedicated workloads
pool was deliberately not enabled. This is a capacity and cost boundary, not a
claim that Rudder operated six clusters or that hardened multi-tenancy exists.

## Contributing

Keep behavior changes and documentation together. Update the relevant phase
guide and [documentation index](docs/index.md) when changing product behavior,
and do not present planned multi-cloud or multi-tenant work as implemented.

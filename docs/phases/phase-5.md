# Phase 5: environments, cloning, and pull-request lifecycles

> **Status language.** “Implemented and covered” means repository code and automated tests exist. “Live acceptance outstanding” means it still needs a real runtime demonstration. This document is a retrospective of the implemented project, not a promise that every cloud acceptance exercise has happened.

## Why this phase existed

A project normally needs more than one copy of its service graph: production, a staging area, and temporary pull-request (PR) environments. Copying containers manually is unsafe because connections, databases, domains, and historical runtime objects can accidentally cross environments. Phase 5 made **Environment** a first-class, project-owned graph boundary.

The plan was deliberately database-first: copy a declarative graph, make the copy internally consistent, then allow it to be deployed. It did not copy running processes or data. That makes a clone understandable, repeatable, and safe to delete.

## Design adopted

### A graph clone, not a machine snapshot

`clone_environment` creates a target Environment in one SQL transaction. It copies services (including canvas coordinates), encrypted variable records, managed-service capability metadata, imported-Compose mappings, and volume declarations. It deliberately omits deployments, instances, logs, metrics, user-owned domains, node affinity, and volume contents. A new deploy creates fresh runtime state and, on Kubernetes, fresh PVCs.

Variables can use `${{ServiceName.KEY}}`. Resolution is scoped to services in the same environment, so cloned references retain their names while naturally resolving to the cloned database/cache rather than production. The variable graph is checked for cycles on write; forward references are legal but fail clearly if still unresolved at deploy time.

System domains are recreated for the target, but only for services that have one in the source: a private database or cache stays unrouted in the copy (#169). Compose imports receive a new Compose project name and service-ID mapping, preventing preview and production releases from sharing a Compose namespace.

### Isolation and deletion

Kubernetes is the production isolation model described in the [architecture guide](../architecture.md): an environment maps deterministically to a namespace. Namespace guardrails include default-deny networking, resource quota, and limit range. The old WireGuard subnet concept is intentionally deprecated and remains null. Docker remains a development/lab runtime, so it cannot claim the same network isolation.

Destroy is ordered: remove runtime containers when relevant; wait for Kubernetes namespace deletion; then purge catalog rows (including the PR-comment outbox rows of deployments that went live, #169) and render routes. Namespace deletion is time-bounded and returns a retryable 503 instead of forgetting a DB row while PVCs, ingress, or finalizers are still alive. This prevents silent cost/resource leaks. Once Kubernetes confirms the namespace is gone, and only on a managed cluster whose backups are identity-ready, the control plane asks the backup identity broker to remove that namespace's backup identity binding (`DELETE /internal/backup-identities/cloudnativepg/{namespace}`). The call is best effort: a failure is logged and the deletion still completes. Implemented and unit tested; not yet verified on a cloud.

### GitHub PR environments

Signed `pull_request` webhooks use the PR number as an idempotency key. Open/reopen/synchronize clones the production graph with the PR branch and queues release-owner deployment; duplicate deliveries do not create duplicates. Closed PRs remove the matching environment. PR environments are capped by configuration because each one can consume real CPU, memory, storage and load-balancer/DNS capacity.

Only same-repository PRs get an environment. A PR whose `head.repo` is missing (a deleted fork) or differs from the base repository by `full_name` or repository `id` is acknowledged with `202` and `"ignored: pull request from a fork"`: nothing is cloned, no production variable is copied, and no deployment is queued. On `opened`/`reopened` Rudder tries to comment that previews are disabled for fork PRs. `closed` for a fork PR is a no-op unless an environment for that PR already exists, in which case it is still torn down. There is no opt-in for forks. This rule is implemented and unit tested; it has not yet been verified against a real fork PR. See [Pull requests from forks](../configuration.md#pull-requests-from-forks).

The user sees one PR-environment comment per project, edited in place: it shows the queued URL and, after health-gated live state, says the environment is ready. Each push updates that comment instead of adding one (a hidden `<!-- rudder:pr-environment:<project-id> -->` marker identifies it), and a GitHub failure is logged rather than failing the webhook. Ready notification delivery is persisted in an outbox and retried with backoff; GitHub outages cannot alter health or routing. Both comments build the URL with one runtime-aware helper (`domains.public_url`): HTTPS when `RUDDER_TLS_MODE=acme`, otherwise HTTP, with `RUDDER_TRAEFIK_HTTP_PORT` (default `8082`) appended on the Docker runtime unless it is `80`. Kubernetes ingress URLs carry no port.

Reaching `RUDDER_GITHUB_PR_ENVIRONMENT_LIMIT` is not a failed delivery. The new PR gets no environment, the webhook returns `202` with `"ignored: PR environment limit reached"` (so GitHub does not retry), and on `opened`/`reopened` Rudder tries to comment on the PR naming the limit and the setting. Both behaviours are implemented and unit tested; neither has been verified against GitHub yet.

## Challenges and resolutions

| Risk | Resolution |
| --- | --- |
| Half-created clone | one transaction and rollback on any copy failure |
| Production data copied into disposable preview | copy only volume declarations; no contents or affinity |
| Repeated/reordered webhooks | PR-number idempotency and idempotent destruction |
| Compose child IDs still point at source | recreate mappings and rewrite `managed_by_service_id` |
| Namespace appears deleted while stuck terminating | wait with a monotonic timeout; leave catalog state retriable |
| PRs exhaust cluster capacity | enforce a configured per-project PR limit; acknowledge the over-limit delivery and explain it on the PR |
| Fork PR builds outside code with production variables | refuse fork PRs (head repository must be the base repository); acknowledge and comment instead |

## Cloud, cost, and operations

On GKE, each clone adds namespace-scoped objects, possible PVCs after deployment, ingress/DNS/certificate work for public services, and workload resource requests. A PR with a database is not “free”: storage and backup/WAL implications can dominate. The cost control is therefore a product constraint (limit and cleanup), not merely billing reporting. Phase 5 deliberately does not clone production volume data; it protects data but means staging tests need fixtures/migrations rather than production snapshots.

## Evidence and remaining limits

Implemented coverage includes atomic copy/rollback, reference rewiring and cycles, Compose mapping cloning, PR idempotency/cleanup, fork-PR refusal, and namespace teardown error handling. The phase specification and governing transaction decision are consolidated in this retrospective.

Live proof should still exercise a real PR lifecycle: open, verify separate namespace/PVC/domain and branch deployment, close, then verify all resources are actually gone. That is stronger evidence than unit tests and is particularly important after cluster/version changes.

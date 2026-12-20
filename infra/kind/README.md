# Local Kind runtime

Phase 3's local target is an isolated Kind cluster, not the Docker/Traefik
development runtime.

```bash
make kind-up
make verify-kind
```

The verification creates a temporary Rudder project/environment and its real
persisted GitHub-import graph: public web, private worker, CloudNativePG
PostgreSQL, and Redis. It enters through the normal control-plane deployment
path, verifies the ingress at `127.0.0.1:80` (Kind's port mapping), proves
cross-namespace traffic is denied by Calico-enforced NetworkPolicy (with a
same-namespace positive control), takes a real CNPG physical backup into the
local MinIO bucket `rudder-backups`, recovers that backup to a point in time
in a scratch CloudNativePG cluster, restores a superseded immutable release by
re-pointing the Ingress, submits a deliberately broken immutable candidate,
confirms the live URL still works, then drains and removes the namespace.
Each passing check prints a `[verify-kind] ok:` line. The point-in-time
recovery drives CloudNativePG directly: Rudder has no restore API (the
endpoint returns `422`). See the dated evidence for
[2026-12-20](../../docs/evidence/kind-local-2026-12-20.md) and
[2026-12-21](../../docs/evidence/kind-local-2026-12-21.md).

`make verify-kind-gcs` runs the GCS backup path against a local
`fake-gcs-server` emulator instead of MinIO. It cannot exercise Workload
Identity or IAM.

`make verify-kind` discovers the Kind API-server endpoint the same way as
`make kind-control-plane` (CNPG Pods need that single egress rule) and passes
the local MinIO target from `docker-compose.kind.yml`. Any of those
`RUDDER_KUBERNETES_*` values can be overridden from the environment.

**Stale kube context.** That discovery runs `kubectl` through the
`kind-rudder-kind` context in your own kubeconfig, not
`infra/kind/kubeconfig`. If the context is missing, or points at a Kind
cluster you have since recreated, the lookup fails. The targets used to
continue anyway with `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR=/32`, which
leaves CloudNativePG unable to reach the API server. `make kind-control-plane`,
`make verify-kind`, and `make verify-kind-gcs` now stop with
`Kind API-server endpoint lookup failed` instead. Refresh the context with
`kind export kubeconfig --name rudder-kind`, or rerun `make kind-up`, which
also regenerates `infra/kind/kubeconfig`; then rerun `make kind-control-plane`
so the container picks up the new endpoint. `KIND_CONTEXT=<context>` overrides
the context name.

If macOS AirPlay Receiver (ControlCenter) holds host port 5000, `make kind-up`
publishes the local registry on host port 5001 instead; Kind and BuildKit
still use the in-network `kind-registry:5000` address, so nothing else changes.
Set `RUDDER_REGISTRY_PORT` to choose a port explicitly.

To make the normal development control plane use Kubernetes for real imported
releases:

```bash
make kind-up
make kind-control-plane
```

`kind-control-plane` uses the generated ignored `infra/kind/kubeconfig` and
sets `RUDDER_RUNTIME=kubernetes` plus `RUDDER_REGISTRY=kind-registry:5000`.
That registry alias is visible to both BuildKit and the Kind nodes, so Rudder
keeps one immutable image reference. Return to the Docker runtime with:

```bash
docker compose -f docker-compose.dev.yml up -d --force-recreate control-plane
```

`make kind-up` pre-pulls CloudNativePG's default PostgreSQL operand image
(pinned with the operator) into the Kind node, so the first managed-PostgreSQL
release does not depend on a cold ~274MB image pull finishing inside the
readiness window. It also enables volume expansion on Kind's `standard`
(local-path) StorageClass so CNPG can record a storage increase; local-path
volumes are not size-enforced, so this is a local-only convenience.

`make kind-up` also installs metrics-server. Once a healthy workload has run
for one collection interval, the Analytics tab displays its real Kubernetes
pod CPU and memory samples.

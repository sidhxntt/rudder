# GKE operations

This guide covers the implemented single-cluster, attach-mode GKE reference.
Terraform owns the cloud foundation; Rudder owns environment namespaces and
workloads after attachment. Normal Rudder requests never create, resize,
upgrade, or delete the cluster or its node pools.

> **Status (2026-12): the GKE controlled beta is paused for cost.** The
> [Phase 4 evidence](evidence/phase-4-controlled-beta.md) remains valid but is
> historical: it is dated through 2026-08-15 and describes a cluster that is
> no longer kept running. **Kind is the active development target**
> (`make kind-up`, `make verify-kind`). To tear the GKE foundation down, confirm
> that nothing still bills, or bring it back, follow
> [Pausing and resuming GKE](#pausing-and-resuming-gke). The numbered steps
> below describe how to operate a running cluster.

## Safety boundary

- Use a dedicated GCP project or an explicitly reviewed shared project.
- Use an operator identity with only the permissions required by Terraform and
  the bootstrap scripts.
- Keep runtime, build, backup, DNS, certificate, and secret-sync identities
  separate.
- Review `terraform plan` before applying cloud changes.
- Never bypass the quota gate by weakening workload requests, isolation, or
  placement rules.

The recorded controlled-beta environment used one regional cluster and shared
tainted platform capacity. Read the
[Phase 4 evidence record](evidence/phase-4-controlled-beta.md) before making a
production claim.

## Required operator inputs

Start from [the configuration guide](configuration.md). The GKE scripts fail
early when required `RUDDER_*` inputs are missing. In addition to GCP project,
region, cluster, registry, build, domain, and certificate values, bootstrap
requires the runtime, backup, backup-broker, secret-sync, and cert-manager
Google service accounts; an immutable control-plane image digest; and a Secret
Manager secret name.

Authenticate Application Default Credentials and configure the expected GCP
project before running Terraform or GKE scripts. Do not store credentials or
secret values in Terraform variables.

## 1. Provision or review the foundation

Terraform lives in `infra/gcp/terraform`. Initialize it with the reviewed state
backend, then inspect the proposed changes:

```bash
terraform -chdir=infra/gcp/terraform init
terraform -chdir=infra/gcp/terraform fmt -check
terraform -chdir=infra/gcp/terraform validate
terraform -chdir=infra/gcp/terraform plan
```

Apply only a reviewed plan. Rudder's attach mode assumes the cluster and cloud
foundation already exist.

## 2. Run the read-only preflight

```bash
make gke-preflight
```

The preflight checks credentials, cluster health, Workload Identity shape,
expected workload-pool selection, project-wide CPU quota, and the control-plane
runtime secret. It is deliberately read-only. A regional three-zone
`e2-standard-2` pool requires six vCPUs; the recorded project was already 12
used of 12, so the dedicated workloads pool remained disabled.

**Runtime secret check (Implemented; tested against a fake `gcloud`, not yet
run against a live project).** The preflight reads the latest version of the
Secret Manager JSON secret `rudder-control-plane-runtime` (override with
`RUDDER_CONTROL_PLANE_SECRET_NAME`). It pipes the payload straight into
`control-plane/scripts/check_runtime_secret.py`, so the payload never lands in
a shell variable, a file, or an argument. The checker prints one line per key,
with the key name and a status only, never a value:

```text
Checking Secret Manager secret rudder-control-plane-runtime (key names only; values are never printed):
RUDDER_AGENT_SHARED_SECRET: OK
RUDDER_ADMIN_PASSWORD: UNSAFE
RUDDER_JWT_SECRET: MISSING
RUDDER_SECRET_KEYS: OK
```

- `MISSING`: the key is not in the JSON object.
- `UNSAFE`: the value is empty or only whitespace, a shipped placeholder
  (`secret` for `RUDDER_AGENT_SHARED_SECRET`, `change-me` for
  `RUDDER_ADMIN_PASSWORD`), or not a string. For `RUDDER_SECRET_KEYS`, it also
  means the value is not a comma-separated list of valid Fernet keys.

Any status other than `OK` fails the preflight. The rules come from the control
plane itself. `rudder_cp.config.UNSAFE_SECRET_VALUES` drives both this check and
the startup guard that refuses a public deployment with placeholder
credentials. `build_fernet` is the function `verify_secret_keys` calls at boot.
The check therefore needs `uv` as well as `gcloud` and `jq`. The operator
identity needs `secretmanager.versions.access` on that secret.

## 3. Configure kubectl

```bash
bash infra/gcp/scripts/configure-kubectl.sh
```

Confirm the generated context names the intended project, region, and cluster
before applying anything. Do not rely on whichever kubectl context happened to
be active previously.

## 4. Bootstrap or reconcile platform components

```bash
make gke-bootstrap
```

The bootstrap script validates its inputs and installs/reconciles pinned
ingress-nginx, cert-manager, External Secrets, ExternalDNS, CloudNativePG,
backup-broker, migration, and control-plane resources. It does not provision
the GKE cluster.

## 5. Verify the platform contract

```bash
make gke-verify
```

Verification is read-only and checks the shared platform contract. A complete
release acceptance additionally exercises GitHub delivery, immutable image
publication, workload readiness, HTTPS, failed-candidate continuity, rollback,
isolation, and backup restore as described in the evidence record.

## Image architecture

GKE nodes are x86 (`linux/amd64`). Every image that runs on them must provide
`linux/amd64`. An arm64-only image fails on every node with
`exec format error`. What was checked (line numbers as of this change):

| Path | Architecture | Where |
| --- | --- | --- |
| Node pools | amd64. The temporary default pool created with the cluster and the system, platform and workloads pools all use `var.node_machine_type`, which defaults to `e2-standard-2`. A validation now rejects the Arm families `t2a`, `c4a`, `n4a` and `a4x`. | `infra/gcp/terraform/cluster.tf:35,134,176,221`, `infra/gcp/terraform/variables.tf:48-61` |
| Customer releases on GKE | amd64. `_start_cloud_build` runs `gcr.io/cloud-builders/docker build` on Cloud Build's default workers, which are x86. There is no `cloudbuild.yaml`; the request body is built in code. | `control-plane/rudder_cp/services/builder.py:427-461` |
| Customer releases on Kind | Host architecture. `buildctl` talks to the local BuildKit service, so an Apple Silicon Mac builds arm64 images for its arm64 Kind node. These images never go to Artifact Registry. | `control-plane/rudder_cp/services/builder.py:557-605` |
| Control-plane image (also used by the migration Job and the backup-identity broker) | **Risk.** No script in the repository builds or pushes it. `ARG TARGETARCH=amd64` only applies when no platform is set, as in Cloud Build's classic builder. A plain `docker build` on an Apple Silicon Mac sets `TARGETARCH=arm64` and pulls the arm64 `python:3.12-slim` base. | `control-plane/Dockerfile:1,8-15` |

**Guard (Implemented; tested against fake `gcloud` and `curl`, not yet run
against Artifact Registry).** `make gke-bootstrap` now runs
`infra/gcp/scripts/check-image-arch.sh` on `RUDDER_CONTROL_PLANE_IMAGE` before
it changes anything in the cluster (`infra/gcp/scripts/bootstrap-platform.sh:63-67`).
The script makes read-only Registry API `GET` requests for the manifest, and
for a single-platform image it also reads the config blob. It refuses an image
that does not provide `linux/amd64`, for example:

```text
Image architecture check failed: <image>@sha256:... is linux/arm64 but GKE nodes need linux/amd64.
```

The access token reaches `curl` on stdin, never in its arguments. To check an
image by hand:

```bash
bash infra/gcp/scripts/check-image-arch.sh "$RUDDER_CONTROL_PLANE_IMAGE"
```

**Building the control-plane image from a Mac.** Always set the platform and
record the pushed digest:

```bash
gcloud auth configure-docker "${RUDDER_GCP_REGION}-docker.pkg.dev"
docker buildx build --platform linux/amd64 \
  --tag "${RUDDER_REGISTRY}/rudder-control-plane:$(git rev-parse --short HEAD)" \
  --metadata-file control-plane-image.json \
  --push control-plane
export RUDDER_CONTROL_PLANE_IMAGE="${RUDDER_REGISTRY}/rudder-control-plane@$(jq -r '."containerimage.digest"' control-plane-image.json)"
```

`--platform linux/amd64` builds under emulation on Apple Silicon, which is
slower but produces the image the nodes can run. The bootstrap guard refuses
an image that skipped it.

## Capacity expansion

Do not enable a dedicated workloads pool until `CPUS_ALL_REGIONS` provides at
least 18 total vCPUs; 24 is the documented recommendation for headroom. After
enabling it through reviewed Terraform:

1. select the workloads pool through configuration;
2. rerun preflight, bootstrap, and platform verification;
3. repeat workload placement and readiness checks;
4. repeat HTTPS promotion and failed-candidate continuity;
5. repeat backup, restore, and point-in-time recovery;
6. repeat namespace isolation and workload-identity checks.

## Failure and recovery rules

- A failed candidate must leave the existing healthy route intact.
- DNS, certificate, image, migration, secret-sync, and database readiness
  failures must fail closed rather than report a live release.
- Backups require periodic restore and point-in-time recovery drills.
- Namespace deletion remains time-bounded and retryable while Kubernetes
  finalizers or resources still exist.
- Node drain must respect CloudNativePG and PodDisruptionBudget behavior.
- Alert policies are not an alerting service until notification channels are
  configured and exercised.
- Destructive cluster or node-pool changes remain explicit Terraform/operator
  work outside the Rudder API.

## Local GCS backup drill (no GKE, no cost)

`make verify-kind-gcs` runs the GKE backup path's storage half on Kind,
against [fake-gcs-server](https://github.com/fsouza/fake-gcs-server)
(`fsouza/fake-gcs-server:1.52.2`, profile `gcs-emulator` in
`docker-compose.kind.yml`). It needs `make kind-up` first and never touches
GCP. Status: **Verified on Kind** on 2026-12-21
([evidence](evidence/kind-local-2026-12-21.md#gcs-emulator-drill)).

How it works:

- `scripts/verify_kind_gcs.py` builds the control plane's own Kind
  `RuntimeSettings` with only the GCS target switched on, then calls the real
  adapter: namespace guardrails, `ensure_cnpg_backup_service_account`, and
  `apply_cloudnative_postgres`. The cluster gets the unchanged GKE rendering:
  `gs://` destination, `googleCredentials.gkeEnvironment: true`, the
  `iam.gke.io/gcp-service-account` annotation, `GOOGLE_CLOUD_PROJECT`, and the
  GCS backup-egress policy (DNS, metadata proxy 987/988, TCP 443).
- The only local seam lives in the script, not product code: it adds
  `STORAGE_EMULATOR_HOST=http://fake-gcs:443` to the CNPG Cluster `env`.
  barman-cloud 3.17.0 in the CNPG operand creates `storage.Client()` with no
  arguments, and google-cloud-storage 3.9.0 then uses the emulator endpoint
  with `AnonymousCredentials`. CNPG passes `spec.env` to instance and recovery
  Job Pods.
- The emulator serves plain HTTP on port 443, so the product's TCP 443 egress
  rule is what admits it under the default-deny policy.
- It then runs the same backup, WAL-archive, and point-in-time recovery drill
  as `make verify-kind`, and lists the base and WAL objects in the emulator
  bucket.

What it cannot prove, and what covers it instead:

| Not emulated | Why | Covered by |
| --- | --- | --- |
| Workload Identity token exchange and GCS IAM | The emulator accepts anonymous requests; the GKE metadata server cannot run on Kind | `tests/test_gke_backup_broker.py` (broker binds only the environment's `postgres` KSA, idempotent, private endpoint), `tests/test_gke_backup_identity_contract.py` (Terraform/RBAC scope), and the recorded GKE drills in the Phase 4 evidence |
| `kubernetes_target == "gke"` gating and the identity broker call | `runtime_settings_from` enables GCS only for GKE with a verified identity; the drill builds settings directly and skips the broker | `tests/test_gke_backup_settings.py` (GKE rejects static S3 keys and requires identity readiness and the private broker) |
| TLS to `storage.googleapis.com` and real GCS semantics | The emulator is HTTP and only approximates the JSON API | Phase 4 GKE evidence; repeat a real restore drill after resuming GKE |

Stop the emulator with
`docker compose -f docker-compose.dev.yml -f docker-compose.kind.yml --profile gcs-emulator rm -sf fake-gcs`.
It keeps objects in memory only.

## Cost controls

Track node-pool minimums, load balancer/public IP, NAT and egress, Artifact
Registry, Cloud Build, GCS backup/WAL retention, PVCs, DNS, and logging/metrics
ingestion. Rudder does not implement tenant billing or measured shared-cost
allocation. The shared-pool controlled-beta compromise is a documented
capacity decision, not evidence of hardened multi-tenancy.

The backups bucket keeps object versions. Its lifecycle rule deletes
noncurrent (archived) versions under the `rudder/` prefix, where CloudNativePG
writes backups and WAL, once they are older than `backup_retention_days`
(default 35, minimum 7). Each PostgreSQL cluster's own `retentionPolicy`
prunes the current backups.

## Pausing and resuming GKE

Evidence labels for this section:

- **Implemented:** the read-only leftovers check
  [`scripts/gcp-leftovers.sh`](../scripts/gcp-leftovers.sh) and this runbook.
- **Not verified:** the script has never been run against a real project, and
  the teardown and resume sequences below have not been exercised end to end.
  Treat the first real run as an acceptance run and record what happened.

### Why `terraform destroy` alone is not enough

- **Cluster deletion protection.** `google_container_cluster.rudder` sets
  `deletion_protection = var.deletion_protection`
  (`infra/gcp/terraform/cluster.tf`), and the variable defaults to `true`.
  Terraform refuses to delete the cluster until an apply has written `false`
  into state. Setting it only on the destroy command is not enough.
- **Buckets are not force-destroyed.** The backups, build-source, and
  build-logs buckets in `infra/gcp/terraform/storage.tf` all set
  `force_destroy = false`. Empty them first (including noncurrent versions),
  or deliberately keep the backups bucket by removing it from state.
- **The DNS zone must be empty.** `google_dns_managed_zone.rudder` cannot be
  deleted while ExternalDNS or cert-manager records remain in it.
- **Kubernetes creates billable resources that Terraform does not own.** The
  ingress-nginx Service of type `LoadBalancer` creates a forwarding rule and
  an external IP. CloudNativePG and Redis PersistentVolumeClaims create
  Compute Engine persistent disks. Destroying the cluster first can orphan
  those disks and load-balancer resources, and they keep billing. Delete the
  ingress-nginx Service and the CNPG/Redis PVCs **before** destroying the
  cluster, then run `scripts/gcp-leftovers.sh` to confirm.
- **Data that teardown destroys.** The platform database
  (`rudder-control-plane-db`, `infra/kubernetes/platform/control-plane-database.yaml`)
  has no object-store backup configured, so its data is lost unless you export
  it. Terraform also deletes the `rudder-control-plane-runtime` Secret Manager
  secret and its versions, and the Artifact Registry repository and its images.
- **The Terraform state bucket is outside this stack.** It was created by
  `infra/gcp/scripts/bootstrap-state.sh`, costs pennies a month, and keeping it
  makes resuming easy. Pass it to the leftovers check with `--keep-bucket` so
  it is listed but not counted.
- **Project APIs stay enabled.** `services.tf` sets
  `disable_on_destroy = false`. An enabled API with no resources does not bill.

### Teardown sequence

> **Run by the owner; Claude does not run this.** Every step below changes or
> deletes cloud resources, except steps 1 and 10, which only read. Take the
> real values from `infra/gcp/terraform/envs/production.tfvars` (the project,
> region, cluster name, and DNS zone name) and from your own records (the state
> bucket). Do not paste values from that file into this document.

1. Set the inputs and point kubectl at the right cluster:

   ```bash
   export RUDDER_GCP_PROJECT=<project-id>
   export RUDDER_GCP_REGION=<region>
   export RUDDER_GKE_CLUSTER=<cluster-name>
   export RUDDER_GCP_DNS_ZONE=<dns-zone-name>       # dns_zone_name; default rudder-subdomain
   export RUDDER_TF_STATE_BUCKET=<terraform-state-bucket>
   bash infra/gcp/scripts/configure-kubectl.sh
   ```

2. Optional: save what you want to keep. Export the platform database, and
   copy the runtime secret into your password manager. Never write it into
   the repository.

   ```bash
   primary="$(kubectl -n rudder-system get pod \
     -l cnpg.io/cluster=rudder-control-plane-db,cnpg.io/instanceRole=primary -o name)"
   kubectl -n rudder-system exec "$primary" -c postgres -- \
     pg_dump -Fc rudder > "rudder-control-plane-$(date +%F).dump"
   gcloud secrets versions access latest \
     --secret=rudder-control-plane-runtime --project "$RUDDER_GCP_PROJECT"
   ```

3. Stop the control plane so it cannot recreate workloads during teardown:

   ```bash
   kubectl -n rudder-system scale deployment/rudder-control-plane --replicas=0
   ```

4. Remove public routes while ExternalDNS is still running, so it deletes the
   DNS records it owns. Then confirm the zone holds only `NS` and `SOA`:

   ```bash
   kubectl delete ingress --all --all-namespaces --wait=true
   sleep 120
   gcloud dns record-sets list --zone "$RUDDER_GCP_DNS_ZONE" --project "$RUDDER_GCP_PROJECT"
   # Delete any remaining non-NS/SOA record by hand:
   # gcloud dns record-sets delete <name> --type=<type> --zone "$RUDDER_GCP_DNS_ZONE" --project "$RUDDER_GCP_PROJECT"
   ```

5. Delete the ingress-nginx load balancer (the Service of type
   `LoadBalancer`, its forwarding rule, and its external IP):

   ```bash
   helm uninstall ingress-nginx --namespace ingress-nginx --wait
   kubectl get services --all-namespaces --field-selector spec.type=LoadBalancer
   # Expect: No resources found
   ```

6. Delete the stateful workloads, then their PVCs, so that GKE deletes the
   backing persistent disks:

   ```bash
   kubectl delete clusters.postgresql.cnpg.io --all --all-namespaces --wait=true
   kubectl delete statefulset --all-namespaces \
     -l app.kubernetes.io/managed-by=rudder --cascade=foreground --wait=true
   kubectl delete pvc --all --all-namespaces --wait=true
   kubectl get pv
   # Expect: No resources found. A PV left in Released state with a Retain
   # policy still has a disk; the leftovers check in step 10 lists it.
   ```

7. Empty the buckets that Terraform will delete. For the backups bucket,
   choose **one** option.

   ```bash
   gcloud storage rm --recursive --all-versions \
     "gs://${RUDDER_GCP_PROJECT}-rudder-build-source/**" --project "$RUDDER_GCP_PROJECT"
   gcloud storage rm --recursive --all-versions \
     "gs://${RUDDER_GCP_PROJECT}-rudder-build-logs/**" --project "$RUDDER_GCP_PROJECT"

   # Option A: delete the backups as well.
   gcloud storage rm --recursive --all-versions \
     "gs://${RUDDER_GCP_PROJECT}-rudder-backups/**" --project "$RUDDER_GCP_PROJECT"

   # Option B: keep the backups bucket (its storage keeps billing). Do not
   # empty it; remove it from Terraform state in step 8 instead.
   ```

   A "no matches" error from an already-empty bucket is harmless.

8. Initialize Terraform, apply option B if you chose it, and clear deletion
   protection with a targeted apply. Review the plan: it should show only an
   in-place update of `deletion_protection`. On a cluster that was imported
   before the fresh-create fix, the plan may also show
   `remove_default_node_pool` changing to `true`. That change is harmless: the
   provider tries to delete `default-pool`, which no longer exists, and treats
   the not-found answer as already done.

   ```bash
   terraform -chdir=infra/gcp/terraform init \
     -backend-config="bucket=${RUDDER_TF_STATE_BUCKET}" \
     -backend-config="prefix=rudder/production"
   # Option B only: keep the backups bucket out of the destroy.
   # terraform -chdir=infra/gcp/terraform state rm google_storage_bucket.backups
   terraform -chdir=infra/gcp/terraform apply \
     -var-file=envs/production.tfvars -var deletion_protection=false \
     -target=google_container_cluster.rudder
   ```

9. Destroy the foundation from a reviewed plan:

   ```bash
   terraform -chdir=infra/gcp/terraform plan -destroy \
     -var-file=envs/production.tfvars -var deletion_protection=false \
     -out=pause.tfplan
   terraform -chdir=infra/gcp/terraform apply pause.tfplan
   ```

   Then remove the delegation `NS` records (and the `DS` record, because the
   zone used DNSSEC) for the Rudder subdomain at the parent DNS provider. A
   recreated zone gets new name servers and keys.

10. Confirm that nothing still bills. The check is read-only:

    ```bash
    bash scripts/gcp-leftovers.sh "$RUDDER_GCP_PROJECT" \
      --keep-bucket "$RUDDER_TF_STATE_BUCKET"
    # With option B in step 7, add:
    #   --keep-bucket "${RUDDER_GCP_PROJECT}-rudder-backups"
    ```

    Exit `0` means clean. Exit `1` means it listed something that can still
    bill: delete it, then rerun. Exit `2` means a usage error, a missing or
    unauthenticated `gcloud`, or a check that could not run, so the result is
    incomplete. A disabled API is reported as a note and counts as clean.

11. Add a billing budget alert so any later spend is noticed. Budgets alert
    but do not cap spending. Use the billing account's currency. The command
    may ask to enable `billingbudgets.googleapis.com`, which is free.

    ```bash
    gcloud billing accounts list
    gcloud billing budgets create \
      --billing-account=<BILLING_ACCOUNT_ID> \
      --display-name="rudder-gke-paused" \
      --budget-amount=<SMALL_AMOUNT><CURRENCY> \
      --filter-projects="projects/${RUDDER_GCP_PROJECT}" \
      --threshold-rule=percent=0.5 \
      --threshold-rule=percent=0.9 \
      --threshold-rule=percent=1.0
    ```

    For example, `--budget-amount=5USD` alerts at 2.50, 4.50, and 5.00 USD of
    actual spend in a month. By default, billing account administrators and
    users get the email.

### Resuming

Resuming reuses the normal flow in this guide:
**preflight → apply → bootstrap → verify**. It is **Planned**, not verified,
from a fully destroyed state.

1. If the state bucket was deleted, recreate it with
   `infra/gcp/scripts/bootstrap-state.sh`. The script is idempotent.
2. Run `terraform init` with the backend (see teardown step 8 or
   [section 1](#1-provision-or-review-the-foundation)). If you kept the backups
   bucket, import it before planning:
   `terraform -chdir=infra/gcp/terraform import google_storage_bucket.backups "<project-id>-rudder-backups"`.
   Do not pass `deletion_protection=false`; let it return to its default of
   `true`.
3. Plan and apply as in
   [section 1](#1-provision-or-review-the-foundation).

   **Fresh create: Implemented, not Verified.** The original cluster was
   created with `gcloud` and then imported. Afterwards `cluster.tf` was cut
   down to match the imported object, so it had no `initial_node_count`, no
   `node_pool`, and no `remove_default_node_pool`. GKE rejects a Standard
   cluster create request that has zero nodes and no node pool, so a fresh
   `terraform apply` could not succeed. The cluster now creates a temporary
   one-node-per-zone default pool on the `rudder-gke-nodes` identity and
   deletes it before the system and platform pools are created. It also no
   longer sends the legacy `enable_private_endpoint` field next to
   `control_plane_endpoints_config`. These changes pass
   `terraform validate`, but only a paid apply can prove them. Expect the plan
   to create `google_container_cluster.rudder` and both node pools. It should
   not replace anything you kept.

   **Fallback if GKE still rejects the create.** Do the same two-step
   create and import that built the original cluster. The flags below mirror
   `cluster.tf`; check them against it before you run anything.

   ```bash
   P="$RUDDER_GCP_PROJECT"; R=asia-south1; C=rudder-gke
   # a. Create the network, NAT, and node identity first.
   terraform -chdir=infra/gcp/terraform apply -var-file=envs/production.tfvars \
     -target=google_compute_subnetwork.gke \
     -target=google_compute_router_nat.rudder \
     -target=google_project_iam_member.node_registry_reader
   # b. Create the base private-node cluster with gcloud.
   gcloud container clusters create "$C" --project "$P" --region "$R" \
     --network rudder-gke-vpc --subnetwork "${C}-subnet" \
     --enable-ip-alias \
     --cluster-secondary-range-name pods --services-secondary-range-name services \
     --enable-private-nodes \
     --release-channel regular \
     --workload-pool "${P}.svc.id.goog" \
     --enable-network-policy \
     --logging SYSTEM,WORKLOAD \
     --num-nodes 1 --machine-type e2-standard-2 --disk-size 25 \
     --service-account "rudder-gke-nodes@${P}.iam.gserviceaccount.com" \
     --scopes cloud-platform
   # c. Import it, then apply everything else from a reviewed plan.
   terraform -chdir=infra/gcp/terraform import -var-file=envs/production.tfvars \
     google_container_cluster.rudder "projects/${P}/locations/${R}/clusters/${C}"
   terraform -chdir=infra/gcp/terraform plan -var-file=envs/production.tfvars -out=resume.tfplan
   terraform -chdir=infra/gcp/terraform apply resume.tfplan
   ```

   The plan after the import should update the cluster in place: it adds the
   DNS endpoint settings and sets `remove_default_node_pool`, which deletes
   `default-pool`. It then creates the system and platform pools. It must not
   replace the cluster: `initial_node_count` and `node_config` are ignored
   after creation for that reason. The new cluster runs no workloads yet, so
   the short time with no node pool is harmless.
4. Delegate DNS again: publish the new `dns_name_servers` Terraform output
   (and the new DNSSEC `DS` record) at the parent DNS provider.
5. Add a version to the `rudder-control-plane-runtime` secret. It is a JSON
   object, and it must hold unique, non-placeholder values for
   `RUDDER_AGENT_SHARED_SECRET`, `RUDDER_ADMIN_PASSWORD` and
   `RUDDER_JWT_SECRET`, plus valid Fernet keys in `RUDDER_SECRET_KEYS`. If you
   kept the old payload in step 2, reuse its `RUDDER_SECRET_KEYS`, or the
   restored database's encrypted variables will not decrypt. Then run
   `make gke-preflight` (`infra/gcp/scripts/preflight-gke.sh`). Its runtime
   secret check must print `OK` for all four keys before you continue. Then run
   `bash infra/gcp/scripts/configure-kubectl.sh`, `make gke-bootstrap`
   (`infra/gcp/scripts/bootstrap-platform.sh`), and `make gke-verify`
   (`infra/gcp/scripts/verify-gke.sh`). These are
   [sections 2–5](#2-run-the-read-only-preflight) above. The Artifact Registry
   repository was recreated empty, so before `make gke-bootstrap`, rebuild and
   push the control-plane image for `linux/amd64` and set
   `RUDDER_CONTROL_PLANE_IMAGE` to its digest. See
   [Image architecture](#image-architecture). The bootstrap refuses an image
   that does not provide `linux/amd64`.
6. Restore the platform database from the step 2 dump if you need it. Then
   repeat the acceptance checks in the
   [Phase 4 evidence record](evidence/phase-4-controlled-beta.md) before
   making any new live claim.

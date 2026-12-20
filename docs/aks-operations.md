# AKS operations

> **Status: Implemented, not Verified.** The Azure foundation
> (`infra/azure/terraform`), the platform overlays (`infra/azure/kubernetes`),
> the operator scripts (`infra/azure/scripts`) and the leftovers check
> (`scripts/azure-leftovers.sh`) pass `terraform validate` and offline contract
> tests (`control-plane/tests/test_azure_infra_*.py`, which drive the scripts
> with a fake `az`). **No real Azure run has happened.** Nothing in this
> runbook has been applied to a subscription, and no evidence record exists.
> AKS becomes Verified only after an owner-run paid session records its
> results in `docs/evidence/aks-<date>.md`.

This guide covers the single-cluster, attach-mode AKS reference. It mirrors
[the GKE runbook](gke-operations.md). Terraform owns the Azure foundation;
Rudder owns environment namespaces and workloads after attachment. Normal
Rudder requests never create, resize, upgrade or delete the cluster or its
node pools.

## What it costs

Read this before you run anything. Budgets alert; they never stop or cap
spending.

- **The AKS control plane is free on the Free tier.** `sku_tier = "Free"` (the
  default) has no control-plane charge and no uptime SLA. The Standard tier
  bills per cluster hour. This differs from EKS, whose control plane bills
  from create to delete even when idle.
- **The nodes always cost money, on every tier.** Each node is a VM in a VM
  scale set with a managed OS disk, billed per hour while it exists. The
  defaults create three pools (`system`, `platform`, `workloads`), each with
  at least one `Standard_D2s_v5` node, so at least three VMs run from the
  moment the apply finishes. The autoscaler can add more (up to 3, 3 and 5).
- **The Standard Load Balancer and its public IPs bill per hour.** AKS creates
  the load balancer for node egress (`outbound_type = "loadBalancer"`), and the
  ingress-nginx `LoadBalancer` Service adds a public IP and rules. The optional
  NAT gateway (`outbound_type = "userAssignedNATGateway"`) adds an hourly charge
  and another public IP.
- **Managed disks** back every PersistentVolumeClaim (CloudNativePG, Redis) and
  keep billing until the PVC, or the disk itself, is deleted.
- **ACR Basic bills per day for as long as the registry exists, even when it is
  idle and empty.**
- **Small standing charges:** the backups storage account (capacity plus
  transactions), the Azure DNS zone (per zone per month), Key Vault operations,
  and the Terraform state storage account.
- **Not created, so not billed:** a Log Analytics workspace or Container
  Insights. Both bill per GB ingested; add them deliberately if you need them.

Check current prices for your region in the Azure pricing calculator. This
runbook does not quote prices, because they vary by region and change.

`monitoring.tf` creates a subscription-scoped consumption budget filtered to
the Rudder resource group **and** the AKS node resource group (`MC_*`), with
alerts at 50, 90 and 100 % of `monthly_budget_amount`. A budget on the Rudder
resource group alone would miss the node VMs, disks and load balancer, which
AKS puts in the node resource group. The Terraform state resource group is
outside the budget filter.

## Safety boundary

- Use a dedicated subscription or an explicitly reviewed shared one.
- Keep runtime, backup, backup-broker, DNS, certificate and secret-sync
  identities separate. Terraform creates one user-assigned managed identity per
  job, and none has a secret.
- Review `terraform plan` before applying.
- Local accounts are disabled. Operator access is Microsoft Entra ID plus Azure
  RBAC through `kubelogin`. The principals in `operator_principal_ids` get
  `Azure Kubernetes Service RBAC Cluster Admin` and `Key Vault Secrets Officer`.
- The API server answers only `api_authorized_cidrs`, which has no default and
  refuses `0.0.0.0/0`.

## How the AKS shape maps to GKE

| Concern | GKE (Verified, Phase 4) | AKS (Implemented, not Verified) |
| --- | --- | --- |
| Control plane | Regional Standard cluster | `sku_tier = "Free"` |
| Pod identity | Workload Identity, KSA annotation | Entra Workload ID: OIDC issuer, `azure.workload.identity/client-id` annotation, `azure.workload.identity/use: "true"` Pod label, federated identity credentials (FICs) |
| NetworkPolicy | Calico | Azure CNI Overlay powered by Cilium |
| Node pools | `system`, tainted `platform`, optional `workloads` | the same labels and taint; `workloads` is on by default |
| Builds | Cloud Build | in-cluster rootless BuildKit on `workloads` (`infra/kubernetes/buildkit`) |
| Registry | Artifact Registry | ACR Basic, admin user disabled |
| Backups | GCS, `googleCredentials.gkeEnvironment` | Azure Blob, `azureCredentials.inheritFromAzureAD` |
| DNS and TLS | Cloud DNS, ExternalDNS `google`, cert-manager `cloudDNS` | Azure DNS, ExternalDNS `azure`, cert-manager `azureDNS` with `managedIdentity.clientID` |
| Runtime secret | Secret Manager | Key Vault (RBAC) through External Secrets `azurekv` |
| Deletion guard | `deletion_protection` on the cluster | `CanNotDelete` locks on the cluster and the backups storage account, `count = var.deletion_protection ? 1 : 0` |

There is deliberately no lock on the DNS zone: a lock is inherited by record
sets, so ExternalDNS and cert-manager could no longer delete their records.

## Owner-run session

> **Run by the owner only. No agent or CI job runs any command in this
> section.** Every step that is not marked read-only creates, changes or
> deletes billable Azure resources. Run one session at a time and tear it down
> the same day.

`make aks-preflight`, `make aks-bootstrap`, and `make aks-verify` run
`infra/azure/scripts/preflight-aks.sh`, `bootstrap-platform.sh`, and
`verify-aks.sh` (steps 2, 6, and 7) with the same inputs (each target's
comment in the `Makefile` lists them). They are owner-run too:
`make aks-bootstrap` bills, and `make aks-verify` rewrites your local
kubeconfig through `configure-kubectl.sh`. The scripts work without them.

### Inputs

```bash
export RUDDER_AZURE_SUBSCRIPTION_ID=<subscription-id>
export RUDDER_AZURE_LOCATION=centralindia
export RUDDER_TF_STATE_RG=<state-resource-group>
export RUDDER_TF_STATE_ACCOUNT=<globally-unique-state-account>
export RUDDER_REQUIRED_AKS_VCPUS=8   # 3 pools x 2 vCPU at minimum size, plus 1 surge node
cp infra/azure/terraform/envs/production.tfvars.example infra/azure/terraform/envs/production.tfvars
# Edit production.tfvars: subscription_id, dns_name, api_authorized_cidrs,
# operator_principal_ids, monthly_budget_amount, alert_notification_emails.
```

`production.tfvars` is ignored by Git. It holds no secret, but it holds your
subscription ID and operator addresses.

### 1. State backend (creates resources)

```bash
az login
az account set --subscription "$RUDDER_AZURE_SUBSCRIPTION_ID"
bash infra/azure/scripts/bootstrap-state.sh
```

The script is idempotent. It creates the state resource group (tagged
`purpose=terraform-state`, not `platform=rudder`), a StorageV2 LRS account with
shared keys disabled, versioning and soft delete, and a `tfstate` container. It
grants the signed-in user `Storage Blob Data Contributor` on that account,
which can take a few minutes to apply.

### 2. Preflight (read-only)

```bash
bash infra/azure/scripts/preflight-aks.sh
```

It checks the Azure CLI login (`az account show`) and the regional vCPU quota
(`az vm list-usage`): both `Total Regional vCPUs` and the VM family
(`standardDSv5Family` by default, override with `RUDDER_AKS_VM_FAMILY`) must
have `RUDDER_REQUIRED_AKS_VCPUS` free. With `RUDDER_AZURE_RESOURCE_GROUP` and
`RUDDER_AKS_CLUSTER` set and the cluster present, it also checks the cluster
shape (Running, OIDC issuer, Workload ID, local accounts disabled, Cilium,
pool labels and taints). With `RUDDER_AZURE_KEY_VAULT` set, it checks the
runtime secret with the same key-names-only checker as the GKE preflight
(`control-plane/scripts/check_runtime_secret.py`); the value only travels
through a pipe.

### 3. Plan and apply (creates resources; node billing starts here)

```bash
terraform -chdir=infra/azure/terraform init \
  -backend-config="resource_group_name=${RUDDER_TF_STATE_RG}" \
  -backend-config="storage_account_name=${RUDDER_TF_STATE_ACCOUNT}" \
  -backend-config="container_name=tfstate" \
  -backend-config="key=rudder/production.tfstate" \
  -backend-config="use_azuread_auth=true"
terraform -chdir=infra/azure/terraform plan -var-file=envs/production.tfvars -out=aks.tfplan
terraform -chdir=infra/azure/terraform apply aks.tfplan
```

Then delegate DNS: publish the `dns_name_servers` output as `NS` records for
the Rudder subdomain at the parent DNS provider.

### 4. Runtime secret (changes Key Vault)

Create the Key Vault secret `rudder-control-plane-runtime`. It is a JSON object
whose keys are `RUDDER_*` variable names, with unique, non-placeholder values
for `RUDDER_AGENT_SHARED_SECRET`, `RUDDER_ADMIN_PASSWORD` and
`RUDDER_JWT_SECRET`, and valid Fernet keys in `RUDDER_SECRET_KEYS`. Keep the
file outside the repository and delete it afterwards:

```bash
az keyvault secret set --vault-name "$(terraform -chdir=infra/azure/terraform output -raw key_vault_name)" \
  --name rudder-control-plane-runtime --file <path-outside-the-repo>/runtime.json >/dev/null
export RUDDER_AZURE_RESOURCE_GROUP="$(terraform -chdir=infra/azure/terraform output -raw resource_group_name)"
export RUDDER_AKS_CLUSTER="$(terraform -chdir=infra/azure/terraform output -raw cluster_name)"
export RUDDER_AZURE_KEY_VAULT="$(terraform -chdir=infra/azure/terraform output -raw key_vault_name)"
bash infra/azure/scripts/preflight-aks.sh   # read-only; all four keys must print OK
```

Terraform never creates the secret: Azure has no empty secret container, and a
value set by Terraform would land in its state.

### 5. Control-plane image (pushes to ACR)

AKS nodes are x86 (`Standard_D2s_v5`). Build for `linux/amd64` and pin the
digest:

```bash
export RUDDER_REGISTRY="$(terraform -chdir=infra/azure/terraform output -raw registry)"
az acr login --name "$(terraform -chdir=infra/azure/terraform output -raw registry_name)"
docker buildx build --platform linux/amd64 \
  --tag "${RUDDER_REGISTRY}/rudder-control-plane:$(git rev-parse --short HEAD)" \
  --metadata-file control-plane-image.json --push control-plane
export RUDDER_CONTROL_PLANE_IMAGE="${RUDDER_REGISTRY}/rudder-control-plane@$(jq -r '."containerimage.digest"' control-plane-image.json)"
```

The AKS bootstrap checks that the digest exists in ACR, but unlike the GKE
bootstrap it does **not** yet inspect the image architecture. An arm64 image
would crash-loop with `exec format error`.

### 6. Configure kubectl and bootstrap the platform (changes the cluster; creates a public IP and disks)

```bash
bash infra/azure/scripts/configure-kubectl.sh
bash infra/azure/scripts/bootstrap-platform.sh
```

`bootstrap-platform.sh` fails early on any missing input. Most inputs are
Terraform outputs (`tenant_id`, `oidc_issuer_url`, the `*_client_id` outputs,
`backup_identity_name`, `backup_storage_account`, `backup_container`,
`key_vault_name`, `dns_zone_name`, `registry`). The others are the domain, the
control-plane host, the ACME e-mail, the issuer name and the pinned Helm chart
versions, as for GKE. It installs ingress-nginx, cert-manager (with the
Workload ID Pod label), External Secrets, ExternalDNS (provider `azure`) and
CloudNativePG; then the portable BuildKit component in `rudder-build`; then
the secret store, the platform database, the migration, the control plane, the
backup broker, the ClusterIssuer and the control-plane Ingress.

`RUDDER_AZURE_BACKUP_IDENTITY_READY` defaults to `false`, so customer database
backups stay off until step 8 proves them.

### 7. Verify (read-only)

```bash
bash infra/azure/scripts/verify-aks.sh
```

It checks Ready nodes in all three pools, CoreDNS, the default StorageClass
(`managed-csi`, Azure Disk CSI), the control plane's Workload ID annotation and
label, that `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR` still matches the API
server endpoint, the BuildKit Deployment, and that the control plane cannot
delete PVCs.

### 8. Acceptance (records evidence)

Deploy the sample graph; exercise a failed candidate, promotion and rollback;
run the isolation probes from [multi-cloud.md](multi-cloud.md); prove a
CloudNativePG base backup, WAL archiving and a restore through Workload ID
(then rerun bootstrap with `RUDDER_AZURE_BACKUP_IDENTITY_READY=true`); and
check a TLS route. Record the results in `docs/evidence/aks-<date>.md`. Only
then may any document call AKS Verified.

Items that only a paid session can prove: that the FICs federate; that the
barman-cloud image's `azure-identity` uses Workload ID for
`inheritFromAzureAD`; how Cilium treats the API-server `/32` egress rule; how
long a new FIC takes to propagate; that deleting an environment removes its
FIC with the broker's custom role, and that the broker can read namespaces
through the AKS API server under its NetworkPolicy; and the load balancer,
DNS delegation and quota behaviour.

### 9. Teardown (same day; deletes resources)

```bash
# Stop the control plane so it cannot recreate workloads.
kubectl -n rudder-system scale deployment/rudder-control-plane --replicas=0
# Remove routes while ExternalDNS still runs, so it deletes its records.
kubectl delete ingress --all --all-namespaces --wait=true
sleep 120
az network dns record-set list --resource-group "$RUDDER_AZURE_RESOURCE_GROUP" \
  --zone-name "$(terraform -chdir=infra/azure/terraform output -raw dns_zone_name)" -o table   # read-only; expect NS and SOA
# Release the load balancer rule and the ingress public IP.
helm uninstall ingress-nginx --namespace ingress-nginx --wait
kubectl get services --all-namespaces --field-selector spec.type=LoadBalancer   # expect none
# Release the managed disks.
kubectl delete clusters.postgresql.cnpg.io --all --all-namespaces --wait=true
kubectl delete statefulset --all-namespaces -l app.kubernetes.io/managed-by=rudder --cascade=foreground --wait=true
kubectl delete pvc --all --all-namespaces --wait=true
kubectl get pv   # expect none
# Remove the deletion guards. The plan must show only the two lock deletions.
terraform -chdir=infra/azure/terraform apply -var-file=envs/production.tfvars \
  -var deletion_protection=false \
  -target=azurerm_management_lock.cluster -target=azurerm_management_lock.storage
terraform -chdir=infra/azure/terraform plan -destroy -var-file=envs/production.tfvars \
  -var deletion_protection=false -out=aks-teardown.tfplan
terraform -chdir=infra/azure/terraform apply aks-teardown.tfplan
```

Notes:

- **Deleting the storage account deletes every backup in it.** Azure has no
  `force_destroy` gate here; the management lock was the guard. To keep
  backups, copy them out of the `backups` container first. Keeping the account
  inside the Rudder resource group is not supported, because
  `prevent_deletion_if_contains_resources` then stops the group delete.
- The platform database has no object-store backup; export it first if you
  need it (the `pg_dump` step in [the GKE runbook](gke-operations.md)).
- Key Vault has purge protection off and the provider purges it on destroy, so
  the name is free again for the next session. The runtime secret goes with
  it; keep a copy in your password manager.
- AKS deletes its node resource group (`MC_*`) with the cluster.
- Remove the `NS` delegation for the Rudder subdomain at the parent provider.

### 10. Leftovers (read-only)

```bash
bash scripts/azure-leftovers.sh "$RUDDER_AZURE_SUBSCRIPTION_ID" \
  --keep-storage-account "$RUDDER_TF_STATE_ACCOUNT"
```

The script only runs `az ... list`, `az ... show` and `az acr show-usage`. It
lists AKS clusters, VMs and VM scale sets, managed disks and snapshots, public
IPs, load balancers, NAT gateways, application gateways, container registries
with their size, storage accounts, DNS zones, Key Vaults (soft-deleted vaults
as a note; they do not bill but block the name), Log Analytics workspaces, and
resource groups tagged `platform=rudder` or named `MC_*`. Add
`--resource-group <name>` to also count a group without the tag.

Exit `0` means clean. Exit `1` means something above can still bill (or a
Rudder resource group still exists): delete it and rerun. Exit `2` means a
usage error, a missing or logged-out `az`, or a check that could not run, so
the result is incomplete. An unregistered resource provider is reported as a
note and counts as clean.

The Terraform budget is destroyed with the stack. If the subscription stays
open, add a small budget in Cost Management so any later spend is noticed.

## Day-2 operations (owner-run)

### Removing the locks for a node-pool change

The `CanNotDelete` lock on the cluster is inherited by its agent pools. Scaling
and in-place upgrades are updates and still work, but anything that deletes a
pool does not: replacing a pool, or a `temporary_name_for_rotation` rotation
after changing `node_vm_size` or the OS disk. Apply with
`-var deletion_protection=false` first, make the change, then apply again
without it to restore the lock.

### The 20-FIC backup ceiling

Azure allows at most **20 federated identity credentials per managed
identity**. The backup broker adds one FIC per environment that has managed
PostgreSQL to the single `rudder-backup` identity, named
`rudder-<sha256(namespace/sa)[:16]>`. Two mechanisms keep that count down:

- **Unbind on delete.** When an environment is deleted, the control plane
  first waits until Kubernetes confirms the namespace is gone, then asks the
  broker to delete that namespace's FICs. The broker deletes only FICs it
  created: the deterministic name for that exact subject, with this cluster's
  OIDC issuer. A FIC that is already gone counts as deleted, so a repeated
  call is harmless. The call is best effort. If it fails, the control plane
  logs `could not unbind the backup identity of deleted namespace ...` and
  finishes deleting the environment anyway.
- **Reclaim at the cap.** If a twenty-first environment needs a FIC, the
  broker looks for a Rudder-created FIC whose namespace no longer exists,
  deletes it, and then adds the new one. This covers an unbind that failed or
  never ran. To tell a deleted environment from a live one, the broker reads
  namespaces, which is allowed by its `rudder-backup-identity-broker`
  ClusterRole (`get` on `namespaces` and nothing else).

Both need the `.../federatedIdentityCredentials/delete` action, which the
broker's custom role has (`infra/azure/terraform/identity.tf`). If every FIC
belongs to a live environment or was made by hand, binding fails closed with
"Azure backup identity capacity reached".

**Where the errors appear.** The capacity error, and any FIC delete or
throttling error, appears in the **broker Pod's logs**. The deploy log and
the control plane only say that the backup identity broker "could not bind
the CNPG service account":

```bash
kubectl -n rudder-system logs deployment/rudder-backup-identity-broker --since=1h   # read-only
```

**Timing.** The broker retries a FIC write or delete that Azure rejects with
409 (a concurrent write on the identity) or 429 (throttling), waiting 1, 2
and 4 seconds: about 7 seconds in all. The control plane's HTTP timeout for a
broker call is 10 seconds, and the whole unbind call is capped at 15 seconds.
A heavily throttled identity can therefore still time out. On a bind, the
deploy fails and can be retried. On an unbind, the FIC is left behind for
reclaim at the cap.

To inspect the FICs, or to remove one by hand (for example one you made
yourself, which the broker never touches):

```bash
az identity federated-credential list --identity-name rudder-backup \
  --resource-group "$RUDDER_AZURE_RESOURCE_GROUP" -o table          # read-only
az identity federated-credential delete --identity-name rudder-backup \
  --resource-group "$RUDDER_AZURE_RESOURCE_GROUP" --name <stale-fic-name> --yes
```

Twenty environments with managed PostgreSQL that exist at the same time are
still the hard limit. Sharding across several backup identities is a future
change.

### BuildKit certificate renewal

`buildkitd` does not reload its certificates. After cert-manager renews the
server certificate (it renews 90 days before expiry), restart it:

```bash
kubectl -n rudder-build rollout restart deployment/buildkitd
```

### Backup lifecycle

The backups account keeps blob versions. The management policy deletes
versions under `backups/rudder/` (the container plus the `rudder/` prefix
CloudNativePG writes to) once they are older than `backup_retention_days`
(default 35, minimum 7). Each PostgreSQL cluster's own `retentionPolicy`
prunes the current backups.

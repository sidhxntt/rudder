# EKS operations

This guide covers the single-cluster, attach-mode EKS (AWS) foundation.
Terraform owns the cloud foundation; Rudder owns environment namespaces and
workloads after attachment. Normal Rudder requests never create, resize,
upgrade, or delete the cluster or its node groups. It mirrors
[GKE operations](gke-operations.md).

> **Status: Implemented, not verified.** The Terraform root
> (`infra/aws/terraform`), the platform overlays (`infra/aws/kubernetes`), the
> operator scripts (`infra/aws/scripts`) and the leftovers check
> (`scripts/aws-leftovers.sh`) exist. They pass `terraform validate`,
> `bash -n` and the offline contract tests in
> `control-plane/tests/test_aws_infra_*.py`, which run the scripts against a
> fake `aws` CLI only. **Nothing here has ever run against a real AWS
> account.** No `terraform plan` or `apply`, no bootstrap, no backup and no
> leftovers check has been executed. Only an owner-run paid session, recorded
> in `docs/evidence/eks-<date>.md`, can move this guide to Verified.

## What it costs

**The EKS control plane bills about $0.10 per hour from create to delete,
even when idle: with zero nodes and zero workloads.** That is about $2.40 a
day, or about $73 a month, for the cluster alone. On top of that come:

- EC2 nodes (three `t3.large` by default: system, platform, workloads);
- the NAT gateway (hourly, plus per GB processed);
- the Network Load Balancer that the ingress-nginx Service creates (hourly,
  plus capacity units);
- every public IPv4 address (hourly each, attached or not): the NAT gateway's
  Elastic IP and the NLB's addresses;
- EBS volumes: node root disks and every PVC (CloudNativePG, Redis);
- CloudWatch Logs ingestion and storage (control-plane `api` and `audit` logs,
  7-day retention);
- small monthly charges while they exist: the Route 53 hosted zone, the
  Secrets Manager secret, ECR image storage and the S3 backups bucket.

Extended Kubernetes version support would multiply the control-plane rate by
about six; the cluster sets `upgrade_policy.support_type = "STANDARD"` to
avoid it. Terraform creates a monthly cost budget with email alerts at 50, 90
and 100 % of `monthly_budget_amount`. **Budgets alert; they do not cap
spending.** Tear the cluster down the same day you create it unless you mean
to keep paying.

## Who runs what

Every command in this guide that talks to AWS or to the cluster is **run by
the owner only.** Claude and CI never run them. Agents only run
`terraform fmt`, `terraform init -backend=false`, `terraform validate`,
`bash -n` and the offline tests.

| Script | Changes anything? | Run by |
|---|---|---|
| `infra/aws/scripts/bootstrap-state.sh` | Creates and configures the S3 state bucket | Owner only |
| `infra/aws/scripts/preflight-eks.sh` | No (read-only) | Owner only (needs credentials) |
| `infra/aws/scripts/configure-kubectl.sh` | Writes the local kubeconfig | Owner only |
| `infra/aws/scripts/bootstrap-platform.sh` | Installs into the cluster; creates an NLB | Owner only |
| `infra/aws/scripts/verify-eks.sh` | No (read-only) | Owner only (needs credentials) |
| `scripts/aws-leftovers.sh` | No (read-only) | Owner only (needs credentials) |

`make eks-preflight`, `make eks-bootstrap`, and `make eks-verify` run
`preflight-eks.sh`, `bootstrap-platform.sh`, and `verify-eks.sh` with the same
inputs (each target's comment in the `Makefile` lists them). They are
owner-run too: `make eks-bootstrap` bills, and `make eks-verify` needs
`configure-kubectl.sh` to have run first, because it refuses any other kube
context. The scripts work without them.

## Safety boundary

- Use a dedicated AWS account, or an explicitly reviewed shared one. The
  budget and the leftovers check are account-wide.
- Use an operator identity with only the permissions Terraform and the
  bootstrap need. Prefer IAM Identity Center (short-lived) credentials; never
  create IAM users or access keys for Rudder.
- Keep runtime, backup, backup-broker, DNS, certificate and secret-sync
  identities separate. Terraform creates one IAM role for each, reachable only
  through an EKS Pod Identity association.
- Review `terraform plan` before every apply.
- Do not commit `envs/production.tfvars`, state, plans, or secret values.

## Identity model

| Component | Kubernetes ServiceAccount | IAM role (Pod Identity) | Can do |
|---|---|---|---|
| Control plane | `rudder-system/rudder-control-plane` | `<cluster>-runtime` | ECR auth token; push, pull, `CreateRepository`, `DescribeRepositories` on `repository/rudder/*` |
| Backup broker | `rudder-system/rudder-backup-identity-broker` | `<cluster>-backup-identity-broker` | Create, list, describe and delete Pod Identity associations on this cluster; `iam:PassRole` on the backup role only, to `pods.eks.amazonaws.com` only |
| CNPG backups (per environment) | `<rudder-env-ns>/<cnpg-cluster>` (association made by the broker) | `<cluster>-backup` | S3 list, get, put and delete only below `rudder/<own namespace>/`, enforced with the `kubernetes-namespace` session tag |
| cert-manager | `cert-manager/cert-manager` | `<cluster>-cert-manager` | TXT records in the Rudder hosted zone |
| ExternalDNS | `external-dns/external-dns` | `<cluster>-external-dns` | Records in the Rudder hosted zone; list zones |
| External Secrets | `external-secrets/external-secrets` | `<cluster>-secret-sync` | Read the one `rudder-control-plane-runtime` secret |
| EBS CSI driver | `kube-system/ebs-csi-controller-sa` | `<cluster>-ebs-csi` | AWS managed `AmazonEBSCSIDriverPolicy` |

Each role's trust policy allows only `pods.eks.amazonaws.com` with
`sts:AssumeRole` and `sts:TagSession`, and pins the session tags
`eks-cluster-name`, `kubernetes-namespace` and (for the platform roles)
`kubernetes-service-account`. Nodes require IMDSv2 with a hop limit of 1, so
Pods cannot read the node role's credentials. There is no IRSA OIDC provider
and no static key anywhere.

External Secrets uses its controller's identity because its AWS provider does
not support Pod Identity through a SecretStore `serviceAccountRef`. That is
why the association is on `external-secrets/external-secrets`, and why that
role can read exactly one secret.

## Required operator inputs

Terraform variables (copy `infra/aws/terraform/envs/production.tfvars.example`
to `envs/production.tfvars`, which Git ignores):

| Variable | Required | Notes |
|---|---|---|
| `dns_name` | yes | Delegated domain with a trailing dot |
| `api_authorized_cidrs` | yes | Operator networks for the public API endpoint; `0.0.0.0/0` is refused |
| `cluster_admin_principal_arns` | yes | IAM roles that get cluster-admin access entries; the `terraform apply` identity gets none implicitly |
| `alert_notification_emails` | yes | Budget alert recipients |
| `monthly_budget_amount` | no (150) | USD |
| `region`, `cluster_name` | no | `ap-south-1`, `rudder-eks` |
| `enable_workloads_pool` | no (true) | The workloads group runs customer workloads and BuildKit |
| `deletion_protection` | no (true) | Leave true; teardown flips it with a targeted apply |

Bootstrap environment variables, mostly from `terraform output`:

| Variable | Source |
|---|---|
| `RUDDER_AWS_REGION`, `RUDDER_EKS_CLUSTER` | `cluster_region`, `cluster_name` |
| `RUDDER_REGISTRY` | `ecr_repository_prefix` |
| `RUDDER_BACKUP_BUCKET` | `backup_bucket` |
| `RUDDER_BACKUP_ROLE_ARN` | `backup_role_arn` |
| `RUDDER_ROUTE53_ZONE_ID` | `dns_zone_id` |
| `RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR` | `control_plane_endpoint_cidr` (never a /32) |
| `RUDDER_CONTROL_PLANE_SECRET_NAME` | `control_plane_runtime_secret_name` |
| `RUDDER_CONTROL_PLANE_IMAGE` | the pushed digest, see [Control-plane image](#5-build-and-push-the-control-plane-image) |
| `RUDDER_CONTROL_PLANE_HOST`, `RUDDER_KUBERNETES_PUBLIC_DOMAIN`, `RUDDER_DNS_NAME` | your domain plan |
| `RUDDER_ACME_EMAIL`, `RUDDER_KUBERNETES_CERTIFICATE_ISSUER` | your ACME account and issuer name |
| `INGRESS_NGINX_CHART_VERSION`, `CERT_MANAGER_CHART_VERSION`, `EXTERNAL_SECRETS_CHART_VERSION`, `EXTERNAL_DNS_CHART_VERSION`, `CNPG_CHART_VERSION` | pinned, reviewed chart versions |
| `RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY` | optional, default `false`; see [Backups](#backups) |

## 0. Create the Terraform state bucket

> **Run by the owner only.** This creates a billable S3 bucket.

```bash
export RUDDER_AWS_REGION=ap-south-1
export RUDDER_TF_STATE_BUCKET=<globally-unique-state-bucket>
bash infra/aws/scripts/bootstrap-state.sh
```

The script is idempotent. It creates the bucket if it is missing, then
enforces bucket-owner object ownership, the public-access block, versioning,
SSE-S3 encryption and a TLS-only bucket policy. It prints the `init` command.

## 1. Run the read-only preflight

> **Run by the owner only** (it needs AWS credentials). It is read-only.

```bash
export RUDDER_EKS_CLUSTER=rudder-eks
export RUDDER_REQUIRED_EKS_VCPUS=6   # three t3.large nodes at one node per group
bash infra/aws/scripts/preflight-eks.sh
```

Before the first apply it checks the caller identity and the EC2 quota
`L-1216C47A` (Running On-Demand Standard instances, in vCPUs) against the
vCPUs already in use. Once the cluster exists it also checks that the cluster
is `ACTIVE`, uses access entries (`API`) and `STANDARD` support, has all five
add-ons with network policy enforcement on, that the platform node group has
its label and taint, and that the runtime secret passes the same
`check_runtime_secret.py` check as on GKE (key names only; values are never
printed).

## 2. Plan and apply the foundation

> **Run by the owner only.** `apply` starts EKS control-plane billing.

```bash
terraform -chdir=infra/aws/terraform init \
  -backend-config="bucket=${RUDDER_TF_STATE_BUCKET}" \
  -backend-config="key=rudder/production.tfstate" \
  -backend-config="region=${RUDDER_AWS_REGION}" \
  -backend-config="use_lockfile=true"
terraform -chdir=infra/aws/terraform plan -var-file=envs/production.tfvars -out=eks.tfplan
terraform -chdir=infra/aws/terraform apply eks.tfplan
terraform -chdir=infra/aws/terraform output
```

`use_lockfile` (S3-native state locking) needs Terraform 1.10 or later on the
owner's machine. It is passed at `init` rather than written into
`versions.tf`, because CI validates the root with Terraform 1.9.8.

Then delegate DNS: publish the `dns_name_servers` output as `NS` records for
the Rudder subdomain at the parent DNS provider. The zone does not use DNSSEC
(Route 53 signing needs a customer-managed KMS key; that is a later decision).

## 3. Configure kubectl

> **Run by the owner only.**

```bash
bash infra/aws/scripts/configure-kubectl.sh
```

It runs `aws eks update-kubeconfig` and refuses to continue unless the
current context is the cluster's ARN. Access works only for principals in
`cluster_admin_principal_arns`.

## 4. Add the runtime secret value

> **Run by the owner only.** Never paste secret values into the repository or
> into shell history; write the JSON to a private temporary file and delete it.

Terraform creates the `rudder-control-plane-runtime` secret without a value.
Add a JSON object with unique, non-placeholder `RUDDER_AGENT_SHARED_SECRET`,
`RUDDER_ADMIN_PASSWORD` and `RUDDER_JWT_SECRET`, valid Fernet keys in
`RUDDER_SECRET_KEYS`, and your GitHub App credentials:

```bash
aws secretsmanager put-secret-value --region "$RUDDER_AWS_REGION" \
  --secret-id rudder-control-plane-runtime --secret-string "file://${PRIVATE_JSON_FILE}"
bash infra/aws/scripts/preflight-eks.sh   # must print OK for all four keys
```

## 5. Build and push the control-plane image

> **Run by the owner only.** Pushing stores billable images in ECR.

The node groups are x86 (`linux/amd64`); `node_instance_type` refuses
Graviton (arm64) types. On an Apple Silicon Mac, always set the platform:

```bash
aws ecr get-login-password --region "$RUDDER_AWS_REGION" |
  docker login --username AWS --password-stdin "${RUDDER_REGISTRY%%/*}"
docker buildx build --platform linux/amd64 \
  --tag "${RUDDER_REGISTRY}/control-plane:$(git rev-parse --short HEAD)" \
  --metadata-file control-plane-image.json \
  --push control-plane
export RUDDER_CONTROL_PLANE_IMAGE="${RUDDER_REGISTRY}/control-plane@$(jq -r '."containerimage.digest"' control-plane-image.json)"
```

`rudder/control-plane` has immutable tags, so every push needs a new tag. The
EKS bootstrap does not yet have an automated architecture check like GKE's
`check-image-arch.sh`; the `--platform` flag is the guard.

## 6. Bootstrap the platform

> **Run by the owner only.** It installs into the cluster, and the
> ingress-nginx Service creates a billable Network Load Balancer.

```bash
bash infra/aws/scripts/bootstrap-platform.sh
```

It validates its inputs (ECR registry in this region, immutable digest,
hostnames below the delegated suffix, an endpoint CIDR that is not a /32 and
holds every current API server address), checks that the runtime secret
exists, then:

1. applies the portable `namespace`, `rbac`, `ingress-nginx` and
   `cert-manager` manifests and the `gp3` default StorageClass;
2. installs the pinned charts: ingress-nginx (NLB, platform nodes), cert-manager,
   External Secrets, ExternalDNS (`aws` provider, pinned to the zone ID) and
   CloudNativePG;
3. installs the portable BuildKit component (`infra/kubernetes/buildkit`):
   namespace, certificates, then `buildkitd` rendered with
   `envsubst '${RUDDER_BUILDKIT_POOL}'` (`workloads`), service and
   NetworkPolicy;
4. syncs the runtime secret, creates the platform database, runs the
   migration, then applies the control plane, backup broker, ClusterIssuer
   (`route53` DNS-01), ingress and CNPG contract.

It is safe to rerun after a transient failure.

## 7. Verify the platform contract

> **Run by the owner only** (it needs credentials). It is read-only.

```bash
export RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$(terraform -chdir=infra/aws/terraform output -raw control_plane_endpoint_cidr)"
bash infra/aws/scripts/verify-eks.sh
```

It checks the kube context, the pool labels and platform taint, CoreDNS and
the Pod Identity agent, the default `gp3` StorageClass, that the control plane
cannot delete PVCs, that the API server endpoints sit inside the configured
CIDR, and that BuildKit and its client certificate exist.

A complete acceptance run also needs, and none of these has happened yet:
the sample graph deploy, candidate failure, promotion and rollback; the
isolation probes in [multi-cloud.md](multi-cloud.md) section 8; a CNPG base
backup, WAL archiving and a restore drill; and a TLS route. Record the results
in `docs/evidence/eks-<date>.md`.

## Backups

Backups stay off (`RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY=false`) until a
paid session proves them. CNPG's documentation describes IRSA; this
foundation uses EKS Pod Identity, which barman-cloud must pick up through the
AWS SDK default credential chain. That is the first item to prove: a base
backup, WAL archiving and a restore, all through the broker-created
association. If Pod Identity does not work with the pinned CNPG image, the
documented fallback is IRSA through the ServiceAccount annotation
`eks.amazonaws.com/role-arn`, which needs an OIDC provider and a different
trust policy.

The backups bucket keeps object versions. Its lifecycle rule deletes
noncurrent versions under the `rudder/` prefix, where CloudNativePG writes,
after `backup_retention_days` (default 35, minimum 7). Each PostgreSQL
cluster's own `retentionPolicy` prunes the current backups.

### Pod Identity associations and environment deletion

The broker creates one Pod Identity association per environment
ServiceAccount, all with the shared backup role. EKS limits the number of
associations per cluster, so they must not outlive their environments. When
an environment is deleted, the control plane waits until Kubernetes confirms
the namespace is gone, then asks the broker to remove the associations in
that namespace. The broker deletes only associations that use the backup
role, and leaves any other association in the namespace alone. An
association that is already gone (404) counts as deleted, so a repeated call
is harmless. The broker role's `eks:DeletePodIdentityAssociation` is scoped to
`podidentityassociation/<cluster>/*`.

The call is best effort and never blocks the deletion. If it fails, the
control plane logs `could not unbind the backup identity of deleted namespace
...` and finishes deleting the environment. The broker Pod's own logs hold the
AWS error:

```bash
kubectl -n rudder-system logs deployment/rudder-backup-identity-broker --since=1h   # read-only
```

Nothing reclaims a leftover association later. Binding stays safe regardless:
the broker reuses an existing association with the backup role and never
overwrites one with another role. To find leftovers, list the associations of
`rudder-*` namespaces that no longer exist in the cluster, and delete them by
hand (**run by the owner only**):

```bash
aws eks list-pod-identity-associations --cluster-name "$RUDDER_EKS_CLUSTER"   # read-only
kubectl get namespaces -o name | grep '/rudder-'                               # read-only
aws eks delete-pod-identity-association --cluster-name "$RUDDER_EKS_CLUSTER" \
  --association-id <association-id>
```

## BuildKit certificate rotation

`buildkitd` reads its key pair and CA once at start-up and does not reload
them. cert-manager renews the server certificate 90 days before it expires.
Within that window, restart BuildKit (**run by the owner only**):

```bash
kubectl -n rudder-build rollout restart deployment/buildkitd
```

The control plane re-reads its client certificate for every build, so it
needs no restart.

## Failure and recovery rules

- A failed candidate must leave the existing healthy route intact.
- DNS, certificate, image, migration, secret-sync, and database readiness
  failures must fail closed rather than report a live release.
- EKS replaces its API server ENIs during upgrades. CNPG's API egress rule
  uses the control-plane subnet CIDR for that reason; `verify-eks.sh` checks
  it after every upgrade.
- If the NAT gateway's availability zone fails, nodes in the other zones lose
  outbound internet access (one NAT gateway is a deliberate cost choice).
- Node drain must respect CloudNativePG and PodDisruptionBudget behaviour.
- No cluster autoscaler is installed. Node group `max_size` is a ceiling for
  a future autoscaler; capacity changes are explicit Terraform or operator
  work outside the Rudder API.

## Teardown

> **Run by the owner only.** Every step below changes or deletes cloud
> resources, except the final leftovers check, which only reads.

### Why `terraform destroy` alone is not enough

- **Cluster deletion protection.** `aws_eks_cluster.rudder` sets
  `deletion_protection = var.deletion_protection` (default `true`). EKS
  refuses to delete the cluster until an apply has turned it off.
- **Deletion guards that are always on.** The backups bucket has
  `force_destroy = false`, the `rudder/control-plane` ECR repository has
  `force_delete = false`, and the hosted zone has `force_destroy = false`.
  Empty them first, or keep them deliberately.
- **Kubernetes creates billable resources that Terraform does not own.**
  The ingress-nginx Service of type `LoadBalancer` creates an NLB (and its
  public IPv4 addresses). CloudNativePG and Redis PVCs create EBS volumes.
  **Delete the LoadBalancer Services and the PVCs before destroying the
  cluster**; otherwise the NLB and the EBS volumes are orphaned and keep
  billing, and the VPC cannot be deleted while the NLB holds its subnets.
- **Repositories the control plane created.** Every built service has an ECR
  repository `rudder/<service_id>` outside Terraform. Delete them by hand.
- **The secret name stays reserved.** The runtime secret has a 7-day recovery
  window. A re-apply within 7 days fails on the name until you restore the
  secret (`aws secretsmanager restore-secret`) and import it, or wait.
- **Data that teardown destroys.** The platform database has no object-store
  backup, so export it first if you need it.
- **The state bucket is outside this stack.** Keep it and pass it to the
  leftovers check with `--keep-bucket`.

### Sequence

1. Set the inputs and point kubectl at the cluster:

   ```bash
   export RUDDER_AWS_REGION=<region> RUDDER_EKS_CLUSTER=<cluster-name>
   export RUDDER_TF_STATE_BUCKET=<state-bucket>
   bash infra/aws/scripts/configure-kubectl.sh
   ```

2. Optional: export the platform database (`pg_dump`, as in
   [GKE teardown step 2](gke-operations.md#teardown-sequence)) and keep a copy
   of the runtime secret in your password manager.

3. Stop the control plane so it cannot recreate workloads:

   ```bash
   kubectl -n rudder-system scale deployment/rudder-control-plane --replicas=0
   ```

4. Remove public routes while ExternalDNS still runs, so it deletes its
   records, then check the zone holds only `NS` and `SOA`:

   ```bash
   kubectl delete ingress --all --all-namespaces --wait=true
   sleep 120
   aws route53 list-resource-record-sets --hosted-zone-id "$(terraform -chdir=infra/aws/terraform output -raw dns_zone_id)"
   ```

5. Delete the load balancer and confirm none remain:

   ```bash
   helm uninstall ingress-nginx --namespace ingress-nginx --wait
   kubectl get services --all-namespaces --field-selector spec.type=LoadBalancer
   # Expect: No resources found
   ```

6. Delete the stateful workloads, then their PVCs, so the EBS CSI driver
   deletes the volumes:

   ```bash
   kubectl delete clusters.postgresql.cnpg.io --all --all-namespaces --wait=true
   kubectl delete statefulset --all-namespaces \
     -l app.kubernetes.io/managed-by=rudder --cascade=foreground --wait=true
   kubectl delete pvc --all --all-namespaces --wait=true
   kubectl get pv
   # Expect: No resources found
   ```

7. Empty what Terraform cannot delete. For the backups bucket choose **one**
   option: delete every object version (A), or keep it (B) with
   `terraform -chdir=infra/aws/terraform state rm aws_s3_bucket.backups`
   (and the bucket's `aws_s3_bucket_*` configuration resources) and later
   `--keep-bucket`. Delete every image in `rudder/control-plane`, and delete
   each `rudder/<service_id>` repository the control plane created.

8. Turn off deletion protection with a targeted apply. The plan should show
   only an in-place update of `deletion_protection`:

   ```bash
   terraform -chdir=infra/aws/terraform apply -var-file=envs/production.tfvars \
     -var deletion_protection=false -target=aws_eks_cluster.rudder
   ```

9. Destroy from a reviewed plan:

   ```bash
   terraform -chdir=infra/aws/terraform plan -destroy -var-file=envs/production.tfvars \
     -var deletion_protection=false -out=eks-teardown.tfplan
   terraform -chdir=infra/aws/terraform apply eks-teardown.tfplan
   ```

   Then remove the delegation `NS` records at the parent DNS provider.

10. Confirm that nothing still bills (read-only, see below):

    ```bash
    bash scripts/aws-leftovers.sh "$RUDDER_AWS_REGION" --keep-bucket "$RUDDER_TF_STATE_BUCKET"
    ```

## Leftovers check

`scripts/aws-leftovers.sh REGION [--keep-bucket NAME]... [--profile NAME]`
is read-only: it calls only `describe-`, `list-` and `get-` operations, sets
`AWS_PAGER=""` and never prompts. It lists, in `REGION`: EKS clusters and
node groups, EC2 instances that are not terminated, NAT gateways, Elastic
IPs, ALB/NLB and classic load balancers, EBS volumes and self-owned
snapshots, interface VPC endpoints, ECR repositories with their size,
Secrets Manager secrets and CloudWatch log groups. Account-wide, it lists S3
buckets (with region) and Route 53 hosted zones.

| Exit | Meaning |
|---|---|
| `0` | Clean: nothing billable found (kept buckets excluded) |
| `1` | Something listed can still bill: delete it and rerun |
| `2` | Usage error, missing or unauthenticated `aws`, or a check that could not run: the result is incomplete |

Other workloads in the same account and region show up too; the check is
account-wide by design. Run it once per region you used.

## Not yet verified

These are the first items for the owner-run paid session, in order:

1. CNPG barman-cloud backup, WAL archiving and restore through an EKS Pod
   Identity association created by the broker (see [Backups](#backups)).
2. The VPC CNI network policy agent enforcing Rudder's default-deny,
   API-server egress (control-plane subnet CIDR) and Pod Identity agent egress
   (`169.254.170.23:80`) rules; the isolation probes from
   [multi-cloud.md](multi-cloud.md) section 8.
3. That IMDS hop limit 1 blocks Pods from node credentials while the EBS CSI
   node plugin still starts.
4. That `CreatePodIdentityAssociation` and, on environment deletion,
   `DeletePodIdentityAssociation` succeed with the broker policy as
   written. The AWS Service Authorization Reference also lists
   `iam:PassWorkloadIdentityTemplate` as a possible dependent action; add it
   only if the call is denied without it.
5. The in-tree NLB from the ingress-nginx Service, DNS delegation, ExternalDNS
   and cert-manager DNS-01 with Pod Identity.
6. EKS deletion protection blocking a destroy until the targeted apply.
7. A full teardown that ends with `scripts/aws-leftovers.sh` exiting `0`.

## Vendor facts checked while writing this

- `aws_eks_cluster.deletion_protection` exists from `hashicorp/aws` 6.9.0
  (provider CHANGELOG) and is present in the pinned 6.75.0 schema
  (`terraform providers schema`). The provider is pinned `~> 6.9`.
- `aws_eks_addon.pod_identity_association` exists in the pinned schema.
- Pod Identity trust (`pods.eks.amazonaws.com`, `sts:AssumeRole`,
  `sts:TagSession`) and the session tags (`eks-cluster-name`,
  `kubernetes-namespace`, `kubernetes-service-account`, ...): AWS EKS User
  Guide, "Create IAM role with trust policy required by EKS Pod Identity" and
  "Grant Pods access to AWS resources based on tags".
- `iam:PassRole` with `iam:PassedToService = pods.eks.amazonaws.com` for
  `CreatePodIdentityAssociation`, and the `podidentityassociation` ARN
  format: AWS Service Authorization Reference for Amazon EKS.
- cert-manager Route 53 with EKS Pod Identity as ambient credentials, region
  ignored, `hostedZoneID` optional: cert-manager Route53 documentation.
- External Secrets AWS provider with Pod Identity uses the controller's
  credentials, not `serviceAccountRef`: external-secrets.io AWS access
  documentation.

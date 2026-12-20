#!/usr/bin/env bash
# OWNER-RUN ONLY. Installs the Rudder platform on an existing AKS cluster. It
# changes the cluster and creates Azure load balancer rules and public IPs
# (through the ingress-nginx Service) and managed disks (through PVCs), all of
# which bill. No agent or CI job runs it. Status: Implemented, not Verified.
#
# The AKS counterpart of infra/gcp/scripts/bootstrap-platform.sh. The
# control-plane image and every Helm chart version are explicit inputs, so an
# operator command cannot silently move the cluster to a different chart
# release or run an unreviewed image. Most inputs are Terraform outputs of
# infra/azure/terraform (see docs/aks-operations.md).
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$script_dir/../../.." && pwd)"
platform_dir="$repo_root/infra/kubernetes/platform"
overlay_dir="$repo_root/infra/azure/kubernetes"
buildkit_dir="$repo_root/infra/kubernetes/buildkit"

: "${RUDDER_AZURE_SUBSCRIPTION_ID:?Set RUDDER_AZURE_SUBSCRIPTION_ID}"
: "${RUDDER_AZURE_TENANT_ID:?Set RUDDER_AZURE_TENANT_ID (terraform output tenant_id)}"
: "${RUDDER_AZURE_RESOURCE_GROUP:?Set RUDDER_AZURE_RESOURCE_GROUP (terraform output resource_group_name)}"
: "${RUDDER_AKS_CLUSTER:?Set RUDDER_AKS_CLUSTER (terraform output cluster_name)}"
: "${RUDDER_AZURE_AKS_OIDC_ISSUER_URL:?Set RUDDER_AZURE_AKS_OIDC_ISSUER_URL (terraform output oidc_issuer_url)}"
: "${RUDDER_RUNTIME_CLIENT_ID:?Set RUDDER_RUNTIME_CLIENT_ID (terraform output runtime_client_id)}"
: "${RUDDER_BACKUP_CLIENT_ID:?Set RUDDER_BACKUP_CLIENT_ID (terraform output backup_client_id)}"
: "${RUDDER_AZURE_BACKUP_IDENTITY_NAME:?Set RUDDER_AZURE_BACKUP_IDENTITY_NAME (terraform output backup_identity_name)}"
: "${RUDDER_BACKUP_IDENTITY_BROKER_CLIENT_ID:?Set RUDDER_BACKUP_IDENTITY_BROKER_CLIENT_ID (terraform output backup_identity_broker_client_id)}"
: "${RUDDER_CERT_MANAGER_CLIENT_ID:?Set RUDDER_CERT_MANAGER_CLIENT_ID (terraform output cert_manager_client_id)}"
: "${RUDDER_EXTERNAL_DNS_CLIENT_ID:?Set RUDDER_EXTERNAL_DNS_CLIENT_ID (terraform output external_dns_client_id)}"
: "${RUDDER_SECRET_SYNC_CLIENT_ID:?Set RUDDER_SECRET_SYNC_CLIENT_ID (terraform output secret_sync_client_id)}"
: "${RUDDER_BACKUP_STORAGE_ACCOUNT:?Set RUDDER_BACKUP_STORAGE_ACCOUNT (terraform output backup_storage_account)}"
: "${RUDDER_BACKUP_CONTAINER:?Set RUDDER_BACKUP_CONTAINER (terraform output backup_container)}"
: "${RUDDER_AZURE_KEY_VAULT:?Set RUDDER_AZURE_KEY_VAULT (terraform output key_vault_name)}"
: "${RUDDER_AZURE_DNS_ZONE:?Set RUDDER_AZURE_DNS_ZONE (terraform output dns_zone_name)}"
: "${RUDDER_CONTROL_PLANE_IMAGE:?Set RUDDER_CONTROL_PLANE_IMAGE to an immutable ACR digest}"
: "${RUDDER_CONTROL_PLANE_HOST:?Set RUDDER_CONTROL_PLANE_HOST to the public HTTPS control-plane hostname}"
: "${RUDDER_KUBERNETES_PUBLIC_DOMAIN:?Set RUDDER_KUBERNETES_PUBLIC_DOMAIN to the delegated public Rudder suffix}"
: "${RUDDER_REGISTRY:?Set RUDDER_REGISTRY (terraform output registry)}"
: "${RUDDER_CONTROL_PLANE_SECRET_NAME:?Set RUDDER_CONTROL_PLANE_SECRET_NAME to the Key Vault JSON secret name}"
: "${RUDDER_ACME_EMAIL:?Set RUDDER_ACME_EMAIL for the ACME account}"
: "${RUDDER_KUBERNETES_CERTIFICATE_ISSUER:?Set RUDDER_KUBERNETES_CERTIFICATE_ISSUER}"
: "${RUDDER_DNS_NAME:?Set RUDDER_DNS_NAME to the delegated Rudder DNS suffix}"
: "${INGRESS_NGINX_CHART_VERSION:?Set INGRESS_NGINX_CHART_VERSION}"
: "${CERT_MANAGER_CHART_VERSION:?Set CERT_MANAGER_CHART_VERSION}"
: "${EXTERNAL_SECRETS_CHART_VERSION:?Set EXTERNAL_SECRETS_CHART_VERSION}"
: "${EXTERNAL_DNS_CHART_VERSION:?Set EXTERNAL_DNS_CHART_VERSION}"
: "${CNPG_CHART_VERSION:?Set CNPG_CHART_VERSION}"

# Backups stay off until a paid session proves base backup, WAL archiving and
# a restore through Workload ID. The owner flips this to true afterwards.
: "${RUDDER_AZURE_BACKUP_IDENTITY_READY:=false}"
# BuildKit runs on the workloads pool, never on platform.
: "${RUDDER_BUILDKIT_POOL:=workloads}"

fail() {
  printf 'AKS bootstrap preflight failed: %s\n' "$*" >&2
  exit 1
}

# The manifests cannot validate operator inputs. Fail before installing a
# platform component when the image is mutable, the registry is not ACR, or a
# hostname falls outside the delegated Rudder DNS suffix.
[[ "$RUDDER_REGISTRY" =~ ^[a-z0-9]{5,50}\.azurecr\.io/[a-z0-9._/-]+$ ]] || fail \
  "RUDDER_REGISTRY must be an ACR repository prefix such as <name>.azurecr.io/rudder."
[[ "$RUDDER_CONTROL_PLANE_IMAGE" =~ ^${RUDDER_REGISTRY}/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$ ]] || fail \
  "RUDDER_CONTROL_PLANE_IMAGE must be an immutable digest in RUDDER_REGISTRY."
[[ "$RUDDER_AZURE_BACKUP_IDENTITY_READY" == "true" || "$RUDDER_AZURE_BACKUP_IDENTITY_READY" == "false" ]] ||
  fail "RUDDER_AZURE_BACKUP_IDENTITY_READY must be true or false."

public_domain="${RUDDER_KUBERNETES_PUBLIC_DOMAIN%.}"
dns_suffix="${RUDDER_DNS_NAME%.}"
[[ "$public_domain" == "$dns_suffix" || "$public_domain" == *".${dns_suffix}" ]] || fail \
  "RUDDER_KUBERNETES_PUBLIC_DOMAIN must equal or be below RUDDER_DNS_NAME."
[[ "$RUDDER_CONTROL_PLANE_HOST" == *".${public_domain}" ]] || fail \
  "RUDDER_CONTROL_PLANE_HOST must be a hostname below RUDDER_KUBERNETES_PUBLIC_DOMAIN."
[[ "$RUDDER_AZURE_DNS_ZONE" == "$dns_suffix" ]] || fail \
  "RUDDER_AZURE_DNS_ZONE must be the Azure DNS zone for RUDDER_DNS_NAME."

for tool in az kubectl helm envsubst; do
  command -v "$tool" >/dev/null || fail "$tool is required."
done
[[ -f "$buildkit_dir/buildkitd.yaml" ]] || fail \
  "infra/kubernetes/buildkit is missing; the AKS target builds with in-cluster BuildKit."

export AZURE_CORE_ONLY_SHOW_ERRORS=true
sub=(--subscription "$RUDDER_AZURE_SUBSCRIPTION_ID")

# Read-only: the digest must exist in the registry. AKS nodes are x86
# (Standard_D2s_v5), so the image must provide linux/amd64. This script does
# not inspect the architecture yet; build with --platform linux/amd64
# (docs/aks-operations.md).
registry_host="${RUDDER_REGISTRY%%/*}"
az acr repository show --name "${registry_host%%.*}" \
  --image "${RUDDER_CONTROL_PLANE_IMAGE#"${registry_host}"/}" "${sub[@]}" >/dev/null || fail \
  "RUDDER_CONTROL_PLANE_IMAGE was not found in ${registry_host}."

# Read-only: the runtime secret must exist. --query id keeps the value out of
# this shell.
az keyvault secret show --vault-name "$RUDDER_AZURE_KEY_VAULT" \
  --name "$RUDDER_CONTROL_PLANE_SECRET_NAME" "${sub[@]}" --query id -o tsv >/dev/null || fail \
  "Key Vault secret ${RUDDER_CONTROL_PLANE_SECRET_NAME} does not exist in ${RUDDER_AZURE_KEY_VAULT} or is not readable."

"$script_dir/configure-kubectl.sh"

# CNPG reconciles through the kubernetes Service. Permit it only to the API
# server address that Service points at. verify-aks.sh rechecks this after
# upgrades; whether Cilium matches this ipBlock for API server traffic is a
# paid-session check.
api_endpoint="$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].addresses[0].ip}')"
[[ "$api_endpoint" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "the AKS API server endpoint is unavailable."
RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="${api_endpoint}/32"

kubectl apply -f "$platform_dir/namespace.yaml"
kubectl apply -f "$platform_dir/rbac.yaml"
kubectl apply -f "$platform_dir/ingress-nginx.yaml"
kubectl apply -f "$platform_dir/cert-manager.yaml"

# Rudder's PVCs use the default StorageClass. AKS ships managed-csi as the
# default; only create it when it is missing, because AKS owns the built-in
# object and StorageClass parameters are immutable.
if kubectl get storageclass managed-csi >/dev/null 2>&1; then
  [[ "$(kubectl get storageclass managed-csi -o jsonpath='{.provisioner}')" == "disk.csi.azure.com" ]] ||
    fail "StorageClass managed-csi is not the Azure Disk CSI driver."
  [[ "$(kubectl get storageclass managed-csi \
    -o jsonpath='{.metadata.annotations.storageclass\.kubernetes\.io/is-default-class}')" == "true" ]] ||
    fail "StorageClass managed-csi is not the default class."
else
  kubectl apply -f "$overlay_dir/storageclass.yaml"
fi

# Bootstrap is intentionally safe to resume after a transient failure.
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx --force-update >/dev/null
helm repo add jetstack https://charts.jetstack.io --force-update >/dev/null
helm repo add external-secrets https://charts.external-secrets.io --force-update >/dev/null
helm repo add external-dns https://kubernetes-sigs.github.io/external-dns/ --force-update >/dev/null
helm repo add cloudnative-pg https://cloudnative-pg.github.io/charts --force-update >/dev/null
helm repo update >/dev/null

# The Azure load balancer probes the controller over HTTP; without the probe
# path annotation it probes "/" and can mark every node unhealthy.
helm upgrade --install ingress-nginx ingress-nginx/ingress-nginx \
  --namespace ingress-nginx --create-namespace \
  --version "$INGRESS_NGINX_CHART_VERSION" \
  --set controller.nodeSelector.rudder\\.pool=platform \
  --set 'controller.tolerations[0].key=rudder.pool' \
  --set 'controller.tolerations[0].operator=Equal' \
  --set 'controller.tolerations[0].value=platform' \
  --set 'controller.tolerations[0].effect=NoSchedule' \
  --set controller.service.externalTrafficPolicy=Local \
  --set controller.service.annotations."service\\.beta\\.kubernetes\\.io/azure-load-balancer-health-probe-request-path"=/healthz \
  --wait --timeout 10m
# cert-manager authenticates to Azure DNS through Workload ID: the Pod label
# makes the webhook inject the projected token, and the ServiceAccount
# annotation names the rudder-cert-manager identity.
helm upgrade --install cert-manager jetstack/cert-manager \
  --namespace cert-manager --create-namespace \
  --version "$CERT_MANAGER_CHART_VERSION" \
  --set nodeSelector.rudder\\.pool=platform \
  --set 'tolerations[0].key=rudder.pool' \
  --set 'tolerations[0].operator=Equal' \
  --set 'tolerations[0].value=platform' \
  --set 'tolerations[0].effect=NoSchedule' \
  --set podLabels."azure\\.workload\\.identity/use"=true \
  --set serviceAccount.annotations."azure\\.workload\\.identity/client-id"="$RUDDER_CERT_MANAGER_CLIENT_ID" \
  --set crds.enabled=true \
  --wait --timeout 10m
helm upgrade --install external-secrets external-secrets/external-secrets \
  --namespace external-secrets --create-namespace \
  --version "$EXTERNAL_SECRETS_CHART_VERSION" \
  --wait --timeout 10m

export RUDDER_AZURE_SUBSCRIPTION_ID RUDDER_AZURE_TENANT_ID RUDDER_AZURE_RESOURCE_GROUP
export RUDDER_AKS_CLUSTER RUDDER_DNS_NAME RUDDER_EXTERNAL_DNS_CLIENT_ID
kubectl create namespace external-dns --dry-run=client -o yaml | kubectl apply -f -
envsubst < "$overlay_dir/external-dns-azure-config.yaml" | kubectl apply -f -
envsubst < "$overlay_dir/external-dns-values.yaml" | helm upgrade --install external-dns external-dns/external-dns \
  --namespace external-dns \
  --version "$EXTERNAL_DNS_CHART_VERSION" \
  --values - \
  --wait --timeout 10m
helm upgrade --install cloudnative-pg cloudnative-pg/cloudnative-pg \
  --namespace cnpg-system --create-namespace \
  --version "$CNPG_CHART_VERSION" \
  --wait --timeout 10m

for deployment in \
  'ingress-nginx/ingress-nginx-controller' \
  'cert-manager/cert-manager' \
  'cert-manager/cert-manager-webhook' \
  'external-secrets/external-secrets' \
  'external-dns/external-dns' \
  'cnpg-system/cloudnative-pg'; do
  namespace="${deployment%%/*}"
  name="${deployment##*/}"
  kubectl -n "$namespace" wait --for=condition=Available "deployment/$name" --timeout=10m
done

# In-cluster rootless BuildKit (infra/kubernetes/buildkit). cert-manager and
# the rudder-system namespace exist by now, so the CA, the server certificate
# and the control plane's client certificate can be issued. Only the pool
# placeholder is expanded in buildkitd.yaml.
export RUDDER_BUILDKIT_POOL
kubectl apply -f "$buildkit_dir/namespace.yaml"
kubectl apply -f "$buildkit_dir/certificates.yaml"
envsubst '${RUDDER_BUILDKIT_POOL}' < "$buildkit_dir/buildkitd.yaml" | kubectl apply -f -
kubectl apply -f "$buildkit_dir/service.yaml"
kubectl apply -f "$buildkit_dir/networkpolicy.yaml"
kubectl -n rudder-system wait --for=create secret/rudder-buildkit-client-tls --timeout=5m
kubectl -n rudder-build wait --for=condition=Available deployment/buildkitd --timeout=10m

export RUDDER_RUNTIME_CLIENT_ID RUDDER_BACKUP_CLIENT_ID RUDDER_AZURE_BACKUP_IDENTITY_NAME
export RUDDER_BACKUP_IDENTITY_BROKER_CLIENT_ID RUDDER_CERT_MANAGER_CLIENT_ID RUDDER_SECRET_SYNC_CLIENT_ID
export RUDDER_AZURE_AKS_OIDC_ISSUER_URL RUDDER_BACKUP_STORAGE_ACCOUNT RUDDER_BACKUP_CONTAINER
export RUDDER_AZURE_KEY_VAULT RUDDER_AZURE_DNS_ZONE RUDDER_AZURE_BACKUP_IDENTITY_READY
export RUDDER_CONTROL_PLANE_IMAGE RUDDER_CONTROL_PLANE_SECRET_NAME RUDDER_CONTROL_PLANE_HOST
export RUDDER_KUBERNETES_PUBLIC_DOMAIN RUDDER_REGISTRY RUDDER_ACME_EMAIL
export RUDDER_KUBERNETES_CERTIFICATE_ISSUER RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR

# Sync runtime credentials before creating an API Pod. The Key Vault secret
# itself is an explicit operator-managed prerequisite.
envsubst < "$overlay_dir/secret-store.yaml" | kubectl apply -f -
kubectl -n rudder-system wait --for=condition=Ready secretstore/rudder-azure-key-vault --timeout=5m
kubectl -n rudder-system wait --for=condition=Ready externalsecret/rudder-control-plane-runtime --timeout=5m
kubectl -n rudder-system wait --for=create secret/rudder-control-plane-runtime --timeout=5m

# The platform database and its schema are first-class prerequisites. The
# migration Job runs as rudder-control-plane, so that ServiceAccount exists
# before it.
envsubst < "$overlay_dir/control-plane-serviceaccount.yaml" | kubectl apply -f -
envsubst < "$platform_dir/control-plane-database.yaml" | kubectl apply -f -
kubectl -n rudder-system wait --for=condition=Ready cluster.postgresql.cnpg.io/rudder-control-plane-db --timeout=15m
kubectl -n rudder-system wait --for=create secret/rudder-control-plane-db-app --timeout=5m
kubectl -n rudder-system delete job/rudder-control-plane-migrate --ignore-not-found --wait=true
envsubst < "$platform_dir/control-plane-migration.yaml" | kubectl apply -f -
kubectl -n rudder-system wait --for=condition=complete job/rudder-control-plane-migrate --timeout=10m

# Only a migrated, configured API receives a Service and public Ingress.
envsubst < "$overlay_dir/control-plane.yaml" | kubectl apply -f -
envsubst < "$overlay_dir/backup-identity-broker.yaml" | kubectl apply -f -
envsubst < "$overlay_dir/cluster-issuer.yaml" | kubectl apply -f -
envsubst < "$platform_dir/control-plane-ingress.yaml" | kubectl apply -f -
kubectl apply -f "$platform_dir/cloudnativepg.yaml"

kubectl -n rudder-system wait --for=condition=Available deployment/rudder-control-plane --timeout=10m
kubectl -n rudder-system wait --for=condition=Available deployment/rudder-backup-identity-broker --timeout=10m
kubectl wait --for=condition=Ready "clusterissuer/$RUDDER_KUBERNETES_CERTIFICATE_ISSUER" --timeout=5m
kubectl auth can-i delete persistentvolumeclaims \
  --as=system:serviceaccount:rudder-system:rudder-control-plane \
  --all-namespaces | grep -qx no

printf 'Rudder AKS platform is ready.\n'

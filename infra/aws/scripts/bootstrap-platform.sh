#!/usr/bin/env bash
# OWNER-RUN ONLY. This script installs and changes resources in a running
# (billing) EKS cluster, and the ingress-nginx Service it installs creates an
# AWS Network Load Balancer that bills by the hour. Agents and CI never run it.
#
# Install the portable, cluster-wide Rudder platform prerequisites on EKS:
# the pinned Helm charts, the portable infra/kubernetes/platform manifests,
# the AWS overlays in infra/aws/kubernetes, and the portable BuildKit
# component in infra/kubernetes/buildkit.
#
# The control-plane image and every Helm chart version are explicit inputs.
# This prevents an operator command from silently moving a production cluster
# to a different chart release or running an unreviewed image. Most inputs are
# Terraform outputs of infra/aws/terraform (see docs/eks-operations.md).
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$script_dir/../../.." && pwd)"
platform_dir="$repo_root/infra/kubernetes/platform"
overlay_dir="$repo_root/infra/aws/kubernetes"
buildkit_dir="$repo_root/infra/kubernetes/buildkit"

: "${RUDDER_AWS_REGION:?Set RUDDER_AWS_REGION}"
: "${RUDDER_EKS_CLUSTER:?Set RUDDER_EKS_CLUSTER}"
: "${RUDDER_BACKUP_BUCKET:?Set RUDDER_BACKUP_BUCKET to the Terraform output backup_bucket}"
: "${RUDDER_BACKUP_ROLE_ARN:?Set RUDDER_BACKUP_ROLE_ARN to the Terraform output backup_role_arn}"
: "${RUDDER_ROUTE53_ZONE_ID:?Set RUDDER_ROUTE53_ZONE_ID to the Terraform output dns_zone_id}"
: "${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR:?Set RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR to the Terraform output control_plane_endpoint_cidr}"
: "${RUDDER_CONTROL_PLANE_IMAGE:?Set RUDDER_CONTROL_PLANE_IMAGE to an immutable ECR digest}"
: "${RUDDER_CONTROL_PLANE_HOST:?Set RUDDER_CONTROL_PLANE_HOST to the public HTTPS control-plane hostname}"
: "${RUDDER_KUBERNETES_PUBLIC_DOMAIN:?Set RUDDER_KUBERNETES_PUBLIC_DOMAIN to the delegated public Rudder suffix}"
: "${RUDDER_REGISTRY:?Set RUDDER_REGISTRY to the Terraform output ecr_repository_prefix}"
: "${RUDDER_CONTROL_PLANE_SECRET_NAME:?Set RUDDER_CONTROL_PLANE_SECRET_NAME to the Secrets Manager JSON secret name}"
: "${RUDDER_ACME_EMAIL:?Set RUDDER_ACME_EMAIL for the ACME account}"
: "${RUDDER_KUBERNETES_CERTIFICATE_ISSUER:?Set RUDDER_KUBERNETES_CERTIFICATE_ISSUER}"
: "${RUDDER_DNS_NAME:?Set RUDDER_DNS_NAME to the delegated Rudder DNS suffix}"
: "${INGRESS_NGINX_CHART_VERSION:?Set INGRESS_NGINX_CHART_VERSION}"
: "${CERT_MANAGER_CHART_VERSION:?Set CERT_MANAGER_CHART_VERSION}"
: "${EXTERNAL_SECRETS_CHART_VERSION:?Set EXTERNAL_SECRETS_CHART_VERSION}"
: "${EXTERNAL_DNS_CHART_VERSION:?Set EXTERNAL_DNS_CHART_VERSION}"
: "${CNPG_CHART_VERSION:?Set CNPG_CHART_VERSION}"

# Backups stay off until a paid session has proven a base backup, WAL
# archiving and a restore through Pod Identity (docs/eks-operations.md).
RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY="${RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY:-false}"
# BuildKit runs untrusted Dockerfile steps, so it belongs on the workloads
# node group, never on platform.
RUDDER_BUILDKIT_POOL="${RUDDER_BUILDKIT_POOL:-workloads}"

export AWS_PAGER=""
export AWS_CLI_AUTO_PROMPT=off

fail() {
  printf 'EKS bootstrap preflight failed: %s\n' "$*" >&2
  exit 1
}

# The manifests cannot validate operator inputs. Fail before installing a
# platform component when the image is mutable, the registry is not ECR in
# this region, or a hostname falls outside the delegated Rudder DNS suffix.
[[ "$RUDDER_REGISTRY" =~ ^[0-9]{12}\.dkr\.ecr\.${RUDDER_AWS_REGION}\.amazonaws\.com/[a-z0-9._/-]+$ ]] || fail \
  "RUDDER_REGISTRY must be an ECR repository prefix in ${RUDDER_AWS_REGION}, for example 111122223333.dkr.ecr.${RUDDER_AWS_REGION}.amazonaws.com/rudder."
[[ "$RUDDER_CONTROL_PLANE_IMAGE" == "$RUDDER_REGISTRY/"*"@sha256:"* ]] || fail \
  "RUDDER_CONTROL_PLANE_IMAGE must be an immutable digest in RUDDER_REGISTRY."
[[ "$RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY" == "true" || "$RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY" == "false" ]] ||
  fail "RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY must be true or false."
[[ "$RUDDER_BUILDKIT_POOL" == "workloads" ]] ||
  fail "RUDDER_BUILDKIT_POOL must be workloads: BuildKit runs untrusted build steps and must not share the platform nodes."
[[ "$RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] ||
  fail "RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR must be an IPv4 CIDR."
[[ "$RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR" != */32 ]] || fail \
  "RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR must cover the control-plane subnets, not a /32: EKS replaces its API ENIs on upgrades."

public_domain="${RUDDER_KUBERNETES_PUBLIC_DOMAIN%.}"
dns_suffix="${RUDDER_DNS_NAME%.}"
[[ "$public_domain" == "$dns_suffix" || "$public_domain" == *".${dns_suffix}" ]] || fail \
  "RUDDER_KUBERNETES_PUBLIC_DOMAIN must equal or be below RUDDER_DNS_NAME."
[[ "$RUDDER_CONTROL_PLANE_HOST" == *".${public_domain}" ]] || fail \
  "RUDDER_CONTROL_PLANE_HOST must be a hostname below RUDDER_KUBERNETES_PUBLIC_DOMAIN."

for tool in aws kubectl helm envsubst python3; do
  command -v "$tool" >/dev/null || fail "$tool is required."
done
[[ -d "$buildkit_dir" ]] || fail "infra/kubernetes/buildkit is missing; EKS builds need the in-cluster BuildKit component."

# Node groups are x86 (amd64; see node_instance_type in
# infra/aws/terraform/variables.tf). Build the control-plane image with
# `docker buildx build --platform linux/amd64` (docs/eks-operations.md).

aws secretsmanager describe-secret \
  --region "$RUDDER_AWS_REGION" \
  --secret-id "$RUDDER_CONTROL_PLANE_SECRET_NAME" >/dev/null || fail \
  "Secrets Manager secret ${RUDDER_CONTROL_PLANE_SECRET_NAME} does not exist or is not readable."

"$script_dir/configure-kubectl.sh"

# The VPC CNI network policy agent evaluates CNPG's API-server egress rule
# against the API server's private ENI addresses. Refuse a CIDR that does not
# hold every current endpoint.
endpoint_ips="$(kubectl get endpoints kubernetes -n default \
  -o jsonpath='{range .subsets[*].addresses[*]}{.ip}{"\n"}{end}')"
[[ -n "$endpoint_ips" ]] || fail "the kubernetes Service has no endpoints."
python3 -I -c '
import ipaddress, sys
network = ipaddress.ip_network(sys.argv[1])
outside = [ip for ip in sys.argv[2].split() if ipaddress.ip_address(ip) not in network]
if outside:
    sys.exit("API server endpoints outside %s: %s" % (network, ", ".join(outside)))
' "$RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR" "$endpoint_ips" || fail \
  "RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR does not cover the EKS API server endpoints."

RUDDER_KUBE_DNS_SERVICE_IP="$(kubectl -n kube-system get service kube-dns -o jsonpath='{.spec.clusterIP}')"
[[ -n "$RUDDER_KUBE_DNS_SERVICE_IP" ]] || fail "the kube-dns Service has no ClusterIP."

kubectl apply -f "$platform_dir/namespace.yaml"
kubectl apply -f "$platform_dir/rbac.yaml"
kubectl apply -f "$platform_dir/ingress-nginx.yaml"
kubectl apply -f "$platform_dir/cert-manager.yaml"
# The default StorageClass must exist before CNPG creates its first PVC.
kubectl apply -f "$overlay_dir/storageclass.yaml"

# Bootstrap is intentionally safe to resume after a transient failure. Helm
# otherwise treats an already-configured repository as an error and aborts
# before it can resume the database migration or control-plane rollout.
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx --force-update >/dev/null
helm repo add jetstack https://charts.jetstack.io --force-update >/dev/null
helm repo add external-secrets https://charts.external-secrets.io --force-update >/dev/null
helm repo add external-dns https://kubernetes-sigs.github.io/external-dns/ --force-update >/dev/null
helm repo add cloudnative-pg https://cloudnative-pg.github.io/charts --force-update >/dev/null
helm repo update >/dev/null

# The in-tree AWS load balancer controller creates a Classic ELB unless the
# Service asks for an NLB. externalTrafficPolicy Local keeps client addresses.
helm upgrade --install ingress-nginx ingress-nginx/ingress-nginx \
  --namespace ingress-nginx --create-namespace \
  --version "$INGRESS_NGINX_CHART_VERSION" \
  --set controller.nodeSelector.rudder\\.pool=platform \
  --set 'controller.tolerations[0].key=rudder.pool' \
  --set 'controller.tolerations[0].operator=Equal' \
  --set 'controller.tolerations[0].value=platform' \
  --set 'controller.tolerations[0].effect=NoSchedule' \
  --set controller.service.externalTrafficPolicy=Local \
  --set-string 'controller.service.annotations.service\.beta\.kubernetes\.io/aws-load-balancer-type=nlb' \
  --wait --timeout 10m
# cert-manager/cert-manager has a Pod Identity association (Terraform), so no
# ServiceAccount annotation is set.
helm upgrade --install cert-manager jetstack/cert-manager \
  --namespace cert-manager --create-namespace \
  --version "$CERT_MANAGER_CHART_VERSION" \
  --set crds.enabled=true \
  --wait --timeout 10m
# external-secrets/external-secrets has the Pod Identity association that can
# read the one runtime secret (see infra/aws/kubernetes/secret-store.yaml).
helm upgrade --install external-secrets external-secrets/external-secrets \
  --namespace external-secrets --create-namespace \
  --version "$EXTERNAL_SECRETS_CHART_VERSION" \
  --wait --timeout 10m
export RUDDER_AWS_REGION RUDDER_EKS_CLUSTER RUDDER_DNS_NAME RUDDER_ROUTE53_ZONE_ID
envsubst < "$overlay_dir/external-dns-values.yaml" | helm upgrade --install external-dns external-dns/external-dns \
  --namespace external-dns --create-namespace \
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

# In-cluster rootless BuildKit with mutual TLS. Order matters: cert-manager is
# installed above and rudder-system exists (namespace.yaml), so the CA chain
# can issue the server certificate in rudder-build and the client certificate
# in rudder-system before buildkitd starts.
export RUDDER_BUILDKIT_POOL
kubectl apply -f "$buildkit_dir/namespace.yaml"
kubectl apply -f "$buildkit_dir/certificates.yaml"
kubectl -n rudder-build wait --for=condition=Ready certificate/buildkitd-server --timeout=5m
kubectl -n rudder-system wait --for=condition=Ready certificate/rudder-buildkit-client --timeout=5m
# shellcheck disable=SC2016 # envsubst receives the literal variable name.
envsubst '${RUDDER_BUILDKIT_POOL}' < "$buildkit_dir/buildkitd.yaml" | kubectl apply -f -
kubectl apply -f "$buildkit_dir/service.yaml"
kubectl apply -f "$buildkit_dir/networkpolicy.yaml"
kubectl -n rudder-build wait --for=condition=Available deployment/buildkitd --timeout=10m

export RUDDER_BACKUP_BUCKET RUDDER_BACKUP_ROLE_ARN RUDDER_CONTROL_PLANE_IMAGE
export RUDDER_CONTROL_PLANE_SECRET_NAME RUDDER_CONTROL_PLANE_HOST
export RUDDER_KUBERNETES_PUBLIC_DOMAIN RUDDER_REGISTRY RUDDER_ACME_EMAIL
export RUDDER_KUBERNETES_CERTIFICATE_ISSUER RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR
export RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY RUDDER_KUBE_DNS_SERVICE_IP

# Sync runtime credentials before creating an API Pod. The Secrets Manager
# value itself is an explicit operator-managed prerequisite; a missing value
# fails here rather than producing an opaque CrashLoopBackOff later.
envsubst < "$overlay_dir/secret-store.yaml" | kubectl apply -f -
kubectl -n rudder-system wait --for=condition=Ready secretstore/rudder-aws-secrets-manager --timeout=5m
kubectl -n rudder-system wait --for=condition=Ready externalsecret/rudder-control-plane-runtime --timeout=5m
kubectl -n rudder-system wait --for=create secret/rudder-control-plane-runtime --timeout=5m

# The platform database and its schema are first-class prerequisites. CNPG
# publishes the application URI only after its writable service is ready.
envsubst < "$platform_dir/control-plane-database.yaml" | kubectl apply -f -
kubectl -n rudder-system wait --for=condition=Ready cluster.postgresql.cnpg.io/rudder-control-plane-db --timeout=15m
kubectl -n rudder-system wait --for=create secret/rudder-control-plane-db-app --timeout=5m
# The migration Job runs as rudder-control-plane, which control-plane.yaml
# defines below. Create the bare ServiceAccount first, so the Job can start
# on a fresh cluster.
kubectl -n rudder-system create serviceaccount rudder-control-plane --dry-run=client -o yaml |
  kubectl apply -f -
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

printf 'Rudder EKS platform is ready.\n'

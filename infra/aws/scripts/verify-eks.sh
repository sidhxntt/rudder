#!/usr/bin/env bash
# Read-only EKS platform acceptance checks. It intentionally creates, changes
# and deletes nothing: it only describes the cluster and reads Kubernetes
# objects. It does not write a kubeconfig either; run configure-kubectl.sh
# first, and this script refuses any other current context.
set -euo pipefail

: "${RUDDER_AWS_REGION:?Set RUDDER_AWS_REGION}"
: "${RUDDER_EKS_CLUSTER:?Set RUDDER_EKS_CLUSTER}"
: "${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR:?Set RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR to the Terraform output control_plane_endpoint_cidr}"

export AWS_PAGER=""
export AWS_CLI_AUTO_PROMPT=off

fail() {
  printf 'EKS verification failed: %s\n' "$*" >&2
  exit 1
}

for tool in aws kubectl python3; do
  command -v "$tool" >/dev/null || fail "$tool is required."
done

cluster_arn="$(aws eks describe-cluster --region "$RUDDER_AWS_REGION" \
  --name "$RUDDER_EKS_CLUSTER" --query cluster.arn --output text)" ||
  fail "could not describe EKS cluster ${RUDDER_EKS_CLUSTER}."
current_context="$(kubectl config current-context)"
[[ "$current_context" == "$cluster_arn" ]] ||
  fail "kubectl context is ${current_context}; expected ${cluster_arn}. Run infra/aws/scripts/configure-kubectl.sh."

kubectl get nodes -L rudder.pool
for pool in system platform; do
  [[ -n "$(kubectl get nodes -l "rudder.pool=${pool}" -o name)" ]] ||
    fail "no node carries rudder.pool=${pool}."
done
platform_taints="$(kubectl get nodes -l rudder.pool=platform \
  -o jsonpath='{range .items[*]}{.spec.taints[?(@.key=="rudder.pool")].effect}{"\n"}{end}')"
while IFS= read -r effect; do
  [[ "$effect" == "NoSchedule" ]] || fail "a platform node lacks the rudder.pool=platform:NoSchedule taint."
done <<<"$platform_taints"

kubectl get pods -A

# A cluster with Ready nodes is not usable if CoreDNS cannot schedule. Check
# it before treating the Rudder platform deployment as an acceptance failure.
kubectl -n kube-system rollout status deployment/coredns --timeout=5m
kubectl -n kube-system wait --for=condition=Ready pod -l k8s-app=kube-dns --timeout=5m
kubectl -n kube-system rollout status daemonset/eks-pod-identity-agent --timeout=5m

[[ "$(kubectl get storageclass gp3 \
  -o jsonpath='{.metadata.annotations.storageclass\.kubernetes\.io/is-default-class}')" == "true" ]] ||
  fail "StorageClass gp3 must exist and be the default."

kubectl -n rudder-system get serviceaccount rudder-control-plane
kubectl auth can-i delete persistentvolumeclaims \
  --as=system:serviceaccount:rudder-system:rudder-control-plane \
  --all-namespaces | grep -qx no

# CNPG reaches the API server through RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR.
# EKS moves its control-plane ENIs on upgrades, so the CIDR must be the
# control-plane subnets, not a /32, and must hold every current endpoint.
[[ "$RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR" != */32 ]] ||
  fail "RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR must not be a /32; use the control-plane subnet CIDR."
configured_cidr="$(kubectl -n rudder-system get deployment rudder-control-plane \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR")].value}')"
[[ "$configured_cidr" == "$RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR" ]] ||
  fail "the control plane uses endpoint CIDR '${configured_cidr}', expected ${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR}."
endpoint_ips="$(kubectl get endpoints kubernetes -n default \
  -o jsonpath='{range .subsets[*].addresses[*]}{.ip}{"\n"}{end}')"
[[ -n "$endpoint_ips" ]] || fail "the kubernetes Service has no endpoints."
python3 -I -c '
import ipaddress, sys
network = ipaddress.ip_network(sys.argv[1])
outside = [ip for ip in sys.argv[2].split() if ipaddress.ip_address(ip) not in network]
if outside:
    sys.exit("API server endpoints outside %s: %s" % (network, ", ".join(outside)))
' "$RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR" "$endpoint_ips" ||
  fail "an API server endpoint is outside RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR."

kubectl -n rudder-build get deployment buildkitd
kubectl -n rudder-system get secret rudder-buildkit-client-tls -o name

printf 'EKS read-only verification passed.\n'

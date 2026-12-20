#!/usr/bin/env bash
# Read-only AKS platform acceptance checks. It refreshes the local kubeconfig
# (configure-kubectl.sh) and then only reads the cluster; it creates, changes
# and deletes nothing in Azure or Kubernetes. Status: Implemented, not
# Verified against a real cluster.
set -euo pipefail

: "${RUDDER_AZURE_SUBSCRIPTION_ID:?Set RUDDER_AZURE_SUBSCRIPTION_ID}"
: "${RUDDER_AZURE_RESOURCE_GROUP:?Set RUDDER_AZURE_RESOURCE_GROUP}"
: "${RUDDER_AKS_CLUSTER:?Set RUDDER_AKS_CLUSTER}"

"$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/configure-kubectl.sh"

fail() {
  printf 'AKS verification failed: %s\n' "$*" >&2
  exit 1
}

kubectl get nodes -L rudder.pool
for pool in system platform workloads; do
  [[ -n "$(kubectl get nodes -l "rudder.pool=${pool}" -o name)" ]] || fail "no Ready node carries rudder.pool=${pool}."
done
kubectl get pods -A

# A cluster with Ready nodes is not usable if CoreDNS cannot schedule.
kubectl -n kube-system rollout status deployment/coredns --timeout=5m
kubectl -n kube-system wait --for=condition=Ready pod -l k8s-app=kube-dns --timeout=5m

# Rudder's PVCs rely on the default StorageClass being Azure Disk CSI.
default_class="$(kubectl get storageclass \
  -o jsonpath='{range .items[?(@.metadata.annotations.storageclass\.kubernetes\.io/is-default-class=="true")]}{.metadata.name}{" "}{.provisioner}{"\n"}{end}')"
[[ "$default_class" == "managed-csi disk.csi.azure.com" ]] || fail \
  "the default StorageClass must be managed-csi (disk.csi.azure.com); got: ${default_class:-none}."

kubectl -n rudder-system get serviceaccount rudder-control-plane \
  -o jsonpath='{.metadata.annotations.azure\.workload\.identity/client-id}' | grep -Eq '^[0-9a-f-]{36}$' ||
  fail "rudder-control-plane has no azure.workload.identity/client-id annotation."
kubectl -n rudder-system get deployment rudder-control-plane \
  -o jsonpath='{.spec.template.metadata.labels.azure\.workload\.identity/use}' | grep -qx true ||
  fail "rudder-control-plane Pods do not carry azure.workload.identity/use=true."

# CNPG egress to the API server is a /32 NetworkPolicy rule. It must still
# match the address the kubernetes Service points at.
configured_cidr="$(kubectl -n rudder-system get deployment rudder-control-plane \
  -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR")].value}')"
api_ip="$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].addresses[0].ip}')"
[[ "$configured_cidr" == "${api_ip}/32" ]] || fail \
  "RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR is ${configured_cidr}, but the API server endpoint is ${api_ip}. Rerun bootstrap."

kubectl -n rudder-build get deployment buildkitd
kubectl auth can-i delete persistentvolumeclaims \
  --as=system:serviceaccount:rudder-system:rudder-control-plane \
  --all-namespaces | grep -qx no

printf 'AKS read-only verification passed.\n'

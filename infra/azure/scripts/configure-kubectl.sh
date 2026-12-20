#!/usr/bin/env bash
# OWNER-RUN ONLY. Configure an operator kubeconfig for the Rudder AKS cluster.
# It writes the local kubeconfig and changes nothing in Azure. The deployed
# control plane authenticates in-cluster through its ServiceAccount instead.
#
# Local accounts are disabled on the cluster, so there is no admin
# kubeconfig. kubelogin converts the user kubeconfig to use the Azure CLI
# login (Microsoft Entra ID), and Azure RBAC decides what the operator may do.
set -euo pipefail

: "${RUDDER_AZURE_SUBSCRIPTION_ID:?Set RUDDER_AZURE_SUBSCRIPTION_ID}"
: "${RUDDER_AZURE_RESOURCE_GROUP:?Set RUDDER_AZURE_RESOURCE_GROUP}"
: "${RUDDER_AKS_CLUSTER:?Set RUDDER_AKS_CLUSTER}"

command -v kubelogin >/dev/null || {
  printf 'kubelogin is required (az aks install-cli installs it).\n' >&2
  exit 1
}

az aks get-credentials \
  --subscription "$RUDDER_AZURE_SUBSCRIPTION_ID" \
  --resource-group "$RUDDER_AZURE_RESOURCE_GROUP" \
  --name "$RUDDER_AKS_CLUSTER" \
  --overwrite-existing \
  --only-show-errors
kubelogin convert-kubeconfig -l azurecli

expected_context="$RUDDER_AKS_CLUSTER"
actual_context="$(kubectl config current-context)"
if [[ "$actual_context" != "$expected_context" ]]; then
  printf 'Expected kube context %s, got %s\n' "$expected_context" "$actual_context" >&2
  exit 1
fi

printf 'kubectl is configured for %s\n' "$actual_context"

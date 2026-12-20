#!/usr/bin/env bash
# OWNER-RUN ONLY. It needs live AWS credentials for a running (billing) EKS
# cluster and writes the operator's local kubeconfig.
# Agents and CI never run it.
#
# Configure an operator kubeconfig for the Rudder EKS cluster. The deployed
# control plane authenticates in-cluster with its ServiceAccount instead.
# Cluster access comes from an EKS access entry for the operator's IAM
# principal (cluster_admin_principal_arns in Terraform).
set -euo pipefail

: "${RUDDER_AWS_REGION:?Set RUDDER_AWS_REGION}"
: "${RUDDER_EKS_CLUSTER:?Set RUDDER_EKS_CLUSTER}"

export AWS_PAGER=""

aws eks update-kubeconfig \
  --region "$RUDDER_AWS_REGION" \
  --name "$RUDDER_EKS_CLUSTER" >/dev/null

# update-kubeconfig names the context after the cluster ARN.
expected_context="$(aws eks describe-cluster \
  --region "$RUDDER_AWS_REGION" \
  --name "$RUDDER_EKS_CLUSTER" \
  --query cluster.arn --output text)"
actual_context="$(kubectl config current-context)"
if [[ "$actual_context" != "$expected_context" ]]; then
  printf 'Expected kube context %s, got %s\n' "$expected_context" "$actual_context" >&2
  exit 1
fi

printf 'kubectl is configured for %s\n' "$actual_context"

#!/usr/bin/env bash
# Read-only EKS preflight: operator identity, EC2 vCPU quota, and, when the
# cluster already exists, its shape, add-ons, node groups and the
# control-plane runtime secret. It only calls get-, describe- and list-
# operations; it creates, changes and deletes nothing. Run it before
# `terraform apply` (quota) and again before bootstrap (cluster and secret).
#
# RUDDER_REQUIRED_EKS_VCPUS is the number of vCPUs the node groups need at
# their current size, for example 6 for three t3.large nodes (system,
# platform and workloads at one node each).
set -euo pipefail

: "${RUDDER_AWS_REGION:?Set RUDDER_AWS_REGION}"
: "${RUDDER_EKS_CLUSTER:?Set RUDDER_EKS_CLUSTER}"
: "${RUDDER_REQUIRED_EKS_VCPUS:?Set RUDDER_REQUIRED_EKS_VCPUS to the vCPUs the node groups need (6 for three t3.large nodes)}"

workload_pool="${RUDDER_KUBERNETES_WORKLOAD_POOL:-workloads}"
runtime_secret="${RUDDER_CONTROL_PLANE_SECRET_NAME:-rudder-control-plane-runtime}"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
control_plane_dir="$(cd "${script_dir}/../../../control-plane" && pwd)"

# Never page or prompt.
export AWS_PAGER=""
export AWS_CLI_AUTO_PROMPT=off

fail() {
  printf 'EKS preflight failed: %s\n' "$*" >&2
  exit 1
}

command -v aws >/dev/null || fail "aws CLI v2 is required."
command -v jq >/dev/null || fail "jq is required."

[[ "$RUDDER_REQUIRED_EKS_VCPUS" =~ ^[0-9]+$ ]] || fail "RUDDER_REQUIRED_EKS_VCPUS must be a whole number."
[[ "$workload_pool" == "platform" || "$workload_pool" == "workloads" ]] ||
  fail "RUDDER_KUBERNETES_WORKLOAD_POOL must be platform or workloads."

# Terraform and the scripts use the same credential chain as the aws CLI.
caller_arn="$(aws sts get-caller-identity --query Arn --output text 2>/dev/null)" || fail \
  "no usable AWS credentials. Sign in (for example with AWS IAM Identity Center for your profile) and rerun; signing in only refreshes local operator credentials."
printf 'Operator identity: %s\n' "$caller_arn"

# EKS managed node groups count against the regional "Running On-Demand
# Standard (A, C, D, H, I, M, R, T, Z) instances" vCPU quota, L-1216C47A.
quota_value="$(aws service-quotas get-service-quota \
  --region "$RUDDER_AWS_REGION" \
  --service-code ec2 --quota-code L-1216C47A \
  --query Quota.Value --output text)" || fail "could not read the EC2 vCPU quota L-1216C47A."
quota_limit="${quota_value%%.*}"
[[ "$quota_limit" =~ ^[0-9]+$ ]] || fail "unexpected quota value: ${quota_value}"

# vCPUs already used by pending or running standard-family instances.
instances="$(aws ec2 describe-instances \
  --region "$RUDDER_AWS_REGION" \
  --filters Name=instance-state-name,Values=pending,running \
  --query 'Reservations[].Instances[].{type: InstanceType, cores: CpuOptions.CoreCount, threads: CpuOptions.ThreadsPerCore}' \
  --output json)" || fail "could not list EC2 instances."
used_vcpus="$(jq '[.[] | select(.type | test("^[acdhimrtz]"))
  | ((.cores // 1) * (.threads // 1))] | add // 0' <<<"$instances")"
available_vcpus="$((quota_limit - used_vcpus))"
printf 'EC2 standard vCPUs in %s: %s used / %s limit (%s available).\n' \
  "$RUDDER_AWS_REGION" "$used_vcpus" "$quota_limit" "$available_vcpus"

cluster_error="$(mktemp)"
trap 'rm -f "$cluster_error"' EXIT
if ! cluster="$(aws eks describe-cluster \
  --region "$RUDDER_AWS_REGION" --name "$RUDDER_EKS_CLUSTER" \
  --output json 2>"$cluster_error")"; then
  if grep -q 'ResourceNotFoundException' "$cluster_error"; then
    # Before the first apply: the node groups will need fresh capacity.
    if ((available_vcpus < RUDDER_REQUIRED_EKS_VCPUS)); then
      fail "only ${available_vcpus} standard vCPUs are free in ${RUDDER_AWS_REGION}; the node groups need ${RUDDER_REQUIRED_EKS_VCPUS}. Request a quota increase for L-1216C47A before the first Terraform run."
    fi
    printf 'Cluster %s does not exist yet; quota allows the node groups. Preflight passed (pre-apply).\n' \
      "$RUDDER_EKS_CLUSTER"
    exit 0
  fi
  cat "$cluster_error" >&2
  fail "could not describe EKS cluster ${RUDDER_EKS_CLUSTER}."
fi

# The cluster exists, so its nodes are already in the used count.
((quota_limit >= RUDDER_REQUIRED_EKS_VCPUS)) ||
  fail "the vCPU quota (${quota_limit}) is below the ${RUDDER_REQUIRED_EKS_VCPUS} vCPUs the node groups need."

status="$(jq -r '.cluster.status' <<<"$cluster")"
[[ "$status" == "ACTIVE" ]] || fail "cluster ${RUDDER_EKS_CLUSTER} is ${status}; expected ACTIVE."
[[ "$(jq -r '.cluster.accessConfig.authenticationMode' <<<"$cluster")" == "API" ]] ||
  fail "cluster authentication mode must be API (EKS access entries only)."
[[ "$(jq -r '.cluster.upgradePolicy.supportType // empty' <<<"$cluster")" == "STANDARD" ]] ||
  fail "upgrade support type must be STANDARD; extended support bills about six times more per hour."
printf 'Deletion protection: %s\n' "$(jq -r '.cluster.deletionProtection // "unknown"' <<<"$cluster")"

addons="$(aws eks list-addons --region "$RUDDER_AWS_REGION" \
  --cluster-name "$RUDDER_EKS_CLUSTER" --query addons --output json)" ||
  fail "could not list cluster add-ons."
for addon in vpc-cni kube-proxy coredns eks-pod-identity-agent aws-ebs-csi-driver; do
  jq -e --arg addon "$addon" 'index($addon) != null' >/dev/null <<<"$addons" ||
    fail "add-on ${addon} is missing."
done
vpc_cni_config="$(aws eks describe-addon --region "$RUDDER_AWS_REGION" \
  --cluster-name "$RUDDER_EKS_CLUSTER" --addon-name vpc-cni \
  --query addon.configurationValues --output text)" || fail "could not describe vpc-cni."
[[ "$vpc_cni_config" == *'"enableNetworkPolicy"'*'"true"'* ]] ||
  fail "vpc-cni must set enableNetworkPolicy=true, or Rudder NetworkPolicies are not enforced."

platform_group="$(aws eks describe-nodegroup --region "$RUDDER_AWS_REGION" \
  --cluster-name "$RUDDER_EKS_CLUSTER" --nodegroup-name platform --output json)" ||
  fail "node group platform is missing."
[[ "$(jq -r '.nodegroup.labels["rudder.pool"] // empty' <<<"$platform_group")" == "platform" ]] ||
  fail "node group platform must carry the label rudder.pool=platform."
[[ "$(jq '[.nodegroup.taints[]? | select(.key == "rudder.pool" and .value == "platform" and .effect == "NO_SCHEDULE")] | length' <<<"$platform_group")" == "1" ]] ||
  fail "node group platform must carry the rudder.pool=platform:NoSchedule taint."
if [[ "$workload_pool" == "workloads" ]]; then
  aws eks describe-nodegroup --region "$RUDDER_AWS_REGION" \
    --cluster-name "$RUDDER_EKS_CLUSTER" --nodegroup-name workloads >/dev/null ||
    fail "RUDDER_KUBERNETES_WORKLOAD_POOL=workloads but node group workloads is missing (enable_workloads_pool)."
fi

# The control plane refuses to start on a managed target when a credential is
# empty or a shipped placeholder, or when RUDDER_SECRET_KEYS is unusable. The
# payload only travels through this pipe: it is never stored in a shell
# variable, a file, or an argument, and the checker prints key names with
# OK/MISSING/UNSAFE only (control-plane/scripts/check_runtime_secret.py).
command -v uv >/dev/null || fail "uv is required for the runtime-secret check."
printf 'Checking Secrets Manager secret %s (key names only; values are never printed):\n' \
  "$runtime_secret"
if ! aws secretsmanager get-secret-value \
  --region "$RUDDER_AWS_REGION" \
  --secret-id "$runtime_secret" \
  --query SecretString --output text |
  uv run --quiet --locked --project "$control_plane_dir" \
    python "${control_plane_dir}/scripts/check_runtime_secret.py"; then
  fail "the runtime secret ${runtime_secret} is missing a value, or a key is MISSING or UNSAFE. Put a corrected JSON value, then rerun."
fi

printf 'EKS preflight passed: %s is ACTIVE with access entries, STANDARD support and NetworkPolicy enforcement.\n' \
  "$RUDDER_EKS_CLUSTER"

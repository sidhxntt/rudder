#!/usr/bin/env bash
# Read-only AKS preflight: account, regional vCPU quota, the cluster shape if
# it exists, and the control-plane runtime secret if the vault is named. It
# only runs `az ... show` and `az ... list-usage`; it creates, changes and
# deletes nothing. Status: Implemented (tested against a fake az), not
# Verified against a real subscription.
set -euo pipefail

: "${RUDDER_AZURE_SUBSCRIPTION_ID:?Set RUDDER_AZURE_SUBSCRIPTION_ID}"
: "${RUDDER_AZURE_LOCATION:?Set RUDDER_AZURE_LOCATION}"
: "${RUDDER_REQUIRED_AKS_VCPUS:?Set RUDDER_REQUIRED_AKS_VCPUS to the vCPUs the node pools need (for example 8: three 2-vCPU pools at minimum size plus one surge node)}"

# Standard_D2s_v5 (the Terraform default) counts against this family quota.
vm_family="${RUDDER_AKS_VM_FAMILY:-standardDSv5Family}"
runtime_secret="${RUDDER_CONTROL_PLANE_SECRET_NAME:-rudder-control-plane-runtime}"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
control_plane_dir="$(cd "${script_dir}/../../../control-plane" && pwd)"

for tool in az jq; do
  command -v "$tool" >/dev/null || {
    printf '%s is required for the AKS preflight.\n' "$tool" >&2
    exit 1
  }
done

export AZURE_CORE_ONLY_SHOW_ERRORS=true
export AZURE_EXTENSION_USE_DYNAMIC_INSTALL=no
sub=(--subscription "$RUDDER_AZURE_SUBSCRIPTION_ID")

# Terraform's azurerm provider uses the Azure CLI login. Check it first so a
# plan does not fail later with an opaque authentication error.
if ! account="$(az account show "${sub[@]}" -o json 2>/dev/null)"; then
  cat >&2 <<'EOF'
The Azure CLI is not logged in, or this subscription is not visible to it.
Run `az login`, then rerun this preflight. Logging in changes no Azure
resource.
EOF
  exit 1
fi
printf 'Subscription %s (%s), tenant %s\n' \
  "$(jq -r '.id' <<<"$account")" "$(jq -r '.name' <<<"$account")" "$(jq -r '.tenantId' <<<"$account")"

# AKS node pools draw from two regional quotas: the total regional vCPUs and
# the VM family. Both must have room, or a node pool create fails mid-apply.
usage="$(az vm list-usage --location "$RUDDER_AZURE_LOCATION" "${sub[@]}" -o json)"
check_quota() {
  local metric="$1" label="$2" limit current available
  limit="$(jq -er --arg m "$metric" '.[] | select(.name.value == $m) | (.limit | tostring | tonumber | floor)' <<<"$usage")"
  current="$(jq -er --arg m "$metric" '.[] | select(.name.value == $m) | (.currentValue | tostring | tonumber | floor)' <<<"$usage")"
  available="$((limit - current))"
  printf '%s in %s: %s used / %s limit (%s available)\n' \
    "$label" "$RUDDER_AZURE_LOCATION" "$current" "$limit" "$available"
  if ((available < RUDDER_REQUIRED_AKS_VCPUS)); then
    printf 'Need %s available vCPUs for %s. Request a quota increase before terraform apply.\n' \
      "$RUDDER_REQUIRED_AKS_VCPUS" "$label" >&2
    return 1
  fi
}
quota_ok=1
check_quota cores 'Total Regional vCPUs' || quota_ok=0
check_quota "$vm_family" "$vm_family vCPUs" || quota_ok=0

# Cluster checks run only once the cluster exists (after terraform apply).
if [[ -n "${RUDDER_AZURE_RESOURCE_GROUP:-}" && -n "${RUDDER_AKS_CLUSTER:-}" ]]; then
  if cluster="$(az aks show --resource-group "$RUDDER_AZURE_RESOURCE_GROUP" \
    --name "$RUDDER_AKS_CLUSTER" "${sub[@]}" -o json 2>/dev/null)"; then
    expect() {
      local query="$1" want="$2" message="$3" got
      got="$(jq -r "$query" <<<"$cluster")"
      if [[ "$got" != "$want" ]]; then
        printf 'AKS check failed: %s (got %s, want %s).\n' "$message" "$got" "$want" >&2
        exit 1
      fi
    }
    expect '.provisioningState' 'Succeeded' 'cluster provisioning state'
    expect '.powerState.code' 'Running' 'cluster power state'
    expect '.oidcIssuerProfile.enabled' 'true' 'OIDC issuer enabled'
    expect '.securityProfile.workloadIdentity.enabled' 'true' 'workload identity enabled'
    expect '.disableLocalAccounts' 'true' 'local accounts disabled'
    expect '.networkProfile.networkPolicy' 'cilium' 'NetworkPolicy engine'
    expect '.networkProfile.networkDataplane' 'cilium' 'network dataplane'
    expect '[.agentPoolProfiles[] | select(.name == "platform") | .nodeLabels["rudder.pool"]] | first' \
      'platform' 'platform pool label rudder.pool=platform'
    expect '[.agentPoolProfiles[] | select(.name == "platform") | .nodeTaints[]? | select(. == "rudder.pool=platform:NoSchedule")] | length' \
      '1' 'platform pool taint rudder.pool=platform:NoSchedule'
    expect '[.agentPoolProfiles[] | select(.name == "system") | .nodeTaints[]?] | length' \
      '0' 'system pool is untainted'
    expect '[.agentPoolProfiles[] | select(.name == "workloads")] | length' \
      '1' 'workloads pool exists (RUDDER_KUBERNETES_WORKLOAD_POOL=workloads)'
    printf 'AKS cluster %s is Running with OIDC, Workload ID and Cilium policy.\n' "$RUDDER_AKS_CLUSTER"
  else
    printf 'note: AKS cluster %s not found; cluster checks skipped (expected before terraform apply).\n' \
      "$RUDDER_AKS_CLUSTER"
  fi
fi

# The control plane refuses to start on a managed target when a credential is
# empty or a shipped placeholder, or when RUDDER_SECRET_KEYS is unusable.
# Check the Key Vault secret that External Secrets syncs before a rollout does.
# The payload only travels through this pipe: never a shell variable, a file
# or an argument. The checker prints key names with OK/MISSING/UNSAFE only.
if [[ -n "${RUDDER_AZURE_KEY_VAULT:-}" ]]; then
  command -v uv >/dev/null || {
    printf 'uv is required for the runtime-secret check.\n' >&2
    exit 1
  }
  printf 'Checking Key Vault secret %s (key names only; values are never printed):\n' "$runtime_secret"
  if ! az keyvault secret show --vault-name "$RUDDER_AZURE_KEY_VAULT" \
    --name "$runtime_secret" "${sub[@]}" --query value -o tsv |
    uv run --quiet --locked --project "$control_plane_dir" \
      python "${control_plane_dir}/scripts/check_runtime_secret.py"; then
    cat >&2 <<EOF
The runtime secret ${runtime_secret} is not ready for the control plane.
MISSING means the key is absent from the JSON payload. UNSAFE means it is
empty, a shipped placeholder, not a string, or (for RUDDER_SECRET_KEYS) not a
comma-separated list of valid Fernet keys. Set a corrected secret version,
then rerun this preflight. An access error above means the secret could not
be read (the operator needs Key Vault Secrets Officer or User on the vault).
EOF
    exit 1
  fi
else
  printf 'note: RUDDER_AZURE_KEY_VAULT is not set; runtime-secret check skipped. Set it after terraform apply and rerun before bootstrap.\n'
fi

if ((quota_ok == 0)); then
  exit 1
fi
printf 'AKS preflight passed.\n'

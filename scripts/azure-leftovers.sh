#!/usr/bin/env bash
# Read-only check for Azure resources that can still bill after the AKS
# foundation is torn down. It only runs `az ... list`, `az ... show` and
# `az acr show-usage`; it never creates, modifies, starts, stops or deletes
# anything.
#
# Exit status:
#   0  nothing billable found
#   1  at least one billable resource or Rudder resource group found (kept
#      storage accounts excluded)
#   2  usage error, az missing/unauthenticated, or a check could not run
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/azure-leftovers.sh SUBSCRIPTION_ID [--keep-storage-account NAME]... [--resource-group NAME]...

Lists Azure resources in SUBSCRIPTION_ID that can still bill after an AKS
teardown: AKS clusters, VMs and VM scale sets, managed disks and snapshots,
public IPs, load balancers, NAT gateways, application gateways, container
registries (with size), storage accounts, DNS zones, Key Vaults, Log
Analytics workspaces, and resource groups tagged platform=rudder or named
MC_* (AKS node resource groups). Soft-deleted Key Vaults are shown as a note.

  --keep-storage-account NAME  Storage account you deliberately keep (for
                               example the Terraform state account from
                               infra/azure/scripts/bootstrap-state.sh). It is
                               still listed but not counted. Repeatable.
  --resource-group NAME        Also count this resource group if it exists,
                               even without the platform=rudder tag (for
                               example rudder-aks-rg). Repeatable.
  -h, --help                   Show this help.

The script is read-only. An unregistered resource provider is reported as a
note and treated as nothing found, because nothing of that type can exist.
EOF
}

usage_error() {
  printf '%s\n\n' "$*" >&2
  usage >&2
  exit 2
}

subscription=""
keep_accounts=()
extra_groups=()

while (($#)); do
  case "$1" in
    -h | --help)
      usage
      exit 0
      ;;
    --keep-storage-account)
      [[ $# -ge 2 && -n "$2" ]] || usage_error "--keep-storage-account requires an account name."
      keep_accounts+=("$2")
      shift 2
      ;;
    --keep-storage-account=*)
      [[ -n "${1#*=}" ]] || usage_error "--keep-storage-account requires an account name."
      keep_accounts+=("${1#*=}")
      shift
      ;;
    --resource-group)
      [[ $# -ge 2 && -n "$2" ]] || usage_error "--resource-group requires a resource group name."
      extra_groups+=("$2")
      shift 2
      ;;
    --resource-group=*)
      [[ -n "${1#*=}" ]] || usage_error "--resource-group requires a resource group name."
      extra_groups+=("${1#*=}")
      shift
      ;;
    -*)
      usage_error "Unknown option: $1"
      ;;
    *)
      [[ -z "$subscription" ]] || usage_error "Unexpected extra argument: $1"
      subscription="$1"
      shift
      ;;
  esac
done

[[ -n "$subscription" ]] || usage_error "An Azure subscription ID is required."

command -v az >/dev/null || {
  printf 'az is required for the leftovers check.\n' >&2
  exit 2
}

# Never let az prompt, install an extension, or print warnings into the
# parsed output.
export AZURE_CORE_ONLY_SHOW_ERRORS=true
export AZURE_CORE_NO_COLOR=true
export AZURE_EXTENSION_USE_DYNAMIC_INSTALL=no

account_name="$(az account show --subscription "$subscription" --query name -o tsv </dev/null 2>/dev/null || true)"
if [[ -z "$account_name" ]]; then
  printf 'The Azure CLI is not logged in or cannot see subscription %s. Run "az login" and rerun this read-only check.\n' \
    "$subscription" >&2
  exit 2
fi

err_file="$(mktemp)"
trap 'rm -f "$err_file"' EXIT

findings=0
kept=0
check_errors=0
query_output=""

section() {
  printf '\n== %s ==\n' "$1"
}

# Run one read-only az query against the subscription and store its TSV
# stdout in query_output. An unregistered resource provider counts as success
# with empty output. Any other failure is recorded so the run cannot report
# a false "clean".
query() {
  query_output=""
  if query_output="$(az "$@" --subscription "$subscription" -o tsv </dev/null 2>"$err_file")"; then
    return 0
  fi
  query_output=""
  if grep -Eqi 'MissingSubscriptionRegistration|is not registered to use namespace|SubscriptionNotRegistered' "$err_file"; then
    printf '  note: the resource provider behind "az %s %s" is not registered; nothing of this type can exist.\n' "$1" "$2"
    return 0
  fi
  printf '  error: "az %s" failed:\n' "$*" >&2
  sed 's/^/    /' "$err_file" >&2
  check_errors=$((check_errors + 1))
  return 1
}

# Print a TSV query result under a header and count its rows.
report_rows() {
  local header="$1" rows
  if [[ -z "$query_output" ]]; then
    printf '  none\n'
    return 0
  fi
  rows="$(printf '%s\n' "$query_output" | grep -c .)"
  printf '  %s\n' "$header"
  printf '%s\n' "$query_output" | sed 's/^/  /'
  findings=$((findings + rows))
}

rows_section() {
  local title="$1" header="$2"
  shift 2
  section "$title"
  if query "$@"; then
    report_rows "$header"
  fi
}

contains() {
  local candidate="$1" item
  shift
  for item in "$@"; do
    [[ "$item" == "$candidate" ]] && return 0
  done
  return 1
}

printf 'Read-only Azure leftovers check for subscription %s (%s)\n' "$subscription" "$account_name"

rows_section 'AKS clusters' $'NAME\tRESOURCE_GROUP\tLOCATION\tSKU_TIER\tPOWER_STATE' \
  aks list --query '[].[name,resourceGroup,location,sku.tier,powerState.code]'

rows_section 'Virtual machines' $'NAME\tRESOURCE_GROUP\tLOCATION\tSIZE' \
  vm list --query '[].[name,resourceGroup,location,hardwareProfile.vmSize]'

# AKS node pools are VM scale sets in the MC_* node resource group.
rows_section 'VM scale sets (AKS node pools)' $'NAME\tRESOURCE_GROUP\tLOCATION\tSIZE\tCAPACITY' \
  vmss list --query '[].[name,resourceGroup,location,sku.name,sku.capacity]'

# PVCs (CloudNativePG, Redis) create managed disks outside Terraform. An
# Unattached disk keeps billing after its cluster is gone.
rows_section 'Managed disks' $'NAME\tRESOURCE_GROUP\tLOCATION\tSIZE_GB\tSTATE' \
  disk list --query '[].[name,resourceGroup,location,diskSizeGB,diskState]'

rows_section 'Disk snapshots' $'NAME\tRESOURCE_GROUP\tLOCATION\tSIZE_GB' \
  snapshot list --query '[].[name,resourceGroup,location,diskSizeGB]'

# The ingress-nginx Service of type LoadBalancer adds a public IP and rules
# to the AKS Standard Load Balancer.
rows_section 'Public IP addresses' $'NAME\tRESOURCE_GROUP\tLOCATION\tADDRESS\tSKU' \
  network public-ip list --query '[].[name,resourceGroup,location,ipAddress,sku.name]'

rows_section 'Load balancers' $'NAME\tRESOURCE_GROUP\tLOCATION\tSKU' \
  network lb list --query '[].[name,resourceGroup,location,sku.name]'

rows_section 'NAT gateways' $'NAME\tRESOURCE_GROUP\tLOCATION' \
  network nat gateway list --query '[].[name,resourceGroup,location]'

rows_section 'Application gateways' $'NAME\tRESOURCE_GROUP\tLOCATION\tSKU' \
  network application-gateway list --query '[].[name,resourceGroup,location,sku.name]'

# ACR bills per day for as long as the registry exists, even when empty.
section 'Container registries (with size)'
if query acr list --query '[].[name,resourceGroup,location,sku.name]'; then
  registries="$query_output"
  if [[ -z "$registries" ]]; then
    printf '  none\n'
  else
    while IFS=$'\t' read -r registry registry_group registry_location registry_sku; do
      [[ -n "$registry" ]] || continue
      # The size is informational: a failed read still lists and counts the
      # registry, so it does not make the run incomplete.
      size_bytes="$(az acr show-usage --name "$registry" --resource-group "$registry_group" \
        --subscription "$subscription" --query "value[?name=='Size'].currentValue | [0]" \
        -o tsv </dev/null 2>/dev/null || true)"
      if [[ "$size_bytes" =~ ^[0-9]+$ ]]; then
        size="$((size_bytes / 1048576)) MiB"
      else
        size="size unavailable"
      fi
      printf '  %s  %s  %s  %s  %s\n' "$registry" "$registry_group" "$registry_location" "$registry_sku" "$size"
      findings=$((findings + 1))
    done <<<"$registries"
  fi
fi

section 'Storage accounts'
if query storage account list --query '[].[name,resourceGroup,location,sku.name]'; then
  accounts="$query_output"
  if [[ -z "$accounts" ]]; then
    printf '  none\n'
  else
    while IFS=$'\t' read -r account account_group account_location account_sku; do
      [[ -n "$account" ]] || continue
      if contains "$account" ${keep_accounts[@]+"${keep_accounts[@]}"}; then
        printf '  %s  %s  %s  %s  (kept by --keep-storage-account; not counted)\n' \
          "$account" "$account_group" "$account_location" "$account_sku"
        kept=$((kept + 1))
      else
        printf '  %s  %s  %s  %s\n' "$account" "$account_group" "$account_location" "$account_sku"
        findings=$((findings + 1))
      fi
    done <<<"$accounts"
  fi
fi

rows_section 'DNS zones' $'NAME\tRESOURCE_GROUP\tRECORD_SETS' \
  network dns zone list --query '[].[name,resourceGroup,numberOfRecordSets]'

rows_section 'Key Vaults' $'NAME\tRESOURCE_GROUP\tLOCATION' \
  keyvault list --query '[].[name,resourceGroup,location]'

# Soft-deleted vaults do not bill, but they reserve the name until purged.
section 'Soft-deleted Key Vaults (note only; not counted)'
if query keyvault list-deleted --query '[].[name,properties.location,properties.scheduledPurgeDate]'; then
  if [[ -z "$query_output" ]]; then
    printf '  none\n'
  else
    printf '%s\n' "$query_output" | sed 's/^/  /'
  fi
fi

rows_section 'Log Analytics workspaces' $'NAME\tRESOURCE_GROUP\tLOCATION' \
  monitor log-analytics workspace list --query '[].[name,resourceGroup,location]'

# Resource groups do not bill themselves, but a Rudder or AKS node group that
# still exists means the teardown is unfinished.
section 'Resource groups (platform=rudder tag, MC_* node groups, --resource-group)'
if query group list --query '[].[name,location,tags.platform]'; then
  groups="$query_output"
  matched=0
  while IFS=$'\t' read -r group group_location group_platform; do
    [[ -n "$group" ]] || continue
    if [[ "$group_platform" == "rudder" || "$group" == MC_* ]] ||
      contains "$group" ${extra_groups[@]+"${extra_groups[@]}"}; then
      printf '  %s  %s\n' "$group" "$group_location"
      findings=$((findings + 1))
      matched=$((matched + 1))
    fi
  done <<<"$groups"
  ((matched > 0)) || printf '  none\n'
fi

section 'Summary'
printf '  billable findings: %s\n' "$findings"
printf '  kept storage accounts (listed, not counted): %s\n' "$kept"
printf '  checks that could not run: %s\n' "$check_errors"

if ((check_errors > 0)); then
  printf 'INCOMPLETE: at least one check failed, so this run cannot confirm the subscription is clean.\n' >&2
  exit 2
fi

if ((findings > 0)); then
  printf 'NOT CLEAN: %s resource(s) above can still bill or belong to an unfinished teardown.\n' "$findings"
  exit 1
fi

printf 'CLEAN: no billable leftovers found in subscription %s.\n' "$subscription"

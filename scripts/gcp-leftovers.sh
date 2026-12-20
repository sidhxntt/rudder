#!/usr/bin/env bash
# Read-only check for Google Cloud resources that can still bill after the GKE
# controlled beta is paused. It only lists and describes; it never creates,
# modifies, enables, or deletes anything.
#
# Exit status:
#   0  nothing billable found
#   1  at least one billable resource found (kept buckets excluded)
#   2  usage error, gcloud missing/unauthenticated, or a check could not run
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/gcp-leftovers.sh PROJECT_ID [--keep-bucket NAME]...

Lists GCP resources in PROJECT_ID that can still bill after a GKE teardown:
GKE clusters, VM instances, forwarding rules, static addresses, persistent
disks, Cloud Routers and Cloud NAT, Cloud DNS zones, Artifact Registry
repositories, Cloud Storage buckets, and Secret Manager secrets.

  --keep-bucket NAME  Bucket you deliberately keep (for example the Terraform
                      state bucket from infra/gcp/scripts/bootstrap-state.sh).
                      It is still listed but not counted as a finding.
                      Repeatable.
  -h, --help          Show this help.

The script is read-only. A disabled API is reported as a note and treated as
nothing found, because a disabled API cannot bill.
EOF
}

usage_error() {
  printf '%s\n\n' "$*" >&2
  usage >&2
  exit 2
}

project=""
keep_buckets=()

while (($#)); do
  case "$1" in
    -h | --help)
      usage
      exit 0
      ;;
    --keep-bucket)
      [[ $# -ge 2 && -n "$2" ]] || usage_error "--keep-bucket requires a bucket name."
      keep_bucket="${2#gs://}"
      keep_buckets+=("${keep_bucket%/}")
      shift 2
      ;;
    --keep-bucket=*)
      keep_bucket="${1#--keep-bucket=}"
      [[ -n "$keep_bucket" ]] || usage_error "--keep-bucket requires a bucket name."
      keep_bucket="${keep_bucket#gs://}"
      keep_buckets+=("${keep_bucket%/}")
      shift
      ;;
    -*)
      usage_error "Unknown option: $1"
      ;;
    *)
      [[ -z "$project" ]] || usage_error "Unexpected extra argument: $1"
      project="$1"
      shift
      ;;
  esac
done

[[ -n "$project" ]] || usage_error "A GCP project ID is required."

command -v gcloud >/dev/null || {
  printf 'gcloud is required for the leftovers check.\n' >&2
  exit 2
}

# Never let gcloud offer to enable an API or otherwise wait for input.
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

active_account="$(gcloud auth list --filter=status:ACTIVE --format='value(account)' --quiet 2>/dev/null || true)"
if [[ -z "$active_account" ]]; then
  printf 'No active gcloud account. Run "gcloud auth login" and rerun this read-only check.\n' >&2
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

# Run one read-only gcloud query against the project and store stdout in
# query_output. A disabled API counts as success with empty output. Any other
# failure is recorded so the run cannot report a false "clean".
query() {
  query_output=""
  if query_output="$(gcloud "$@" --project "$project" --quiet </dev/null 2>"$err_file")"; then
    return 0
  fi
  query_output=""
  if grep -Eqi 'SERVICE_DISABLED|has not been used in project|not enabled on project|it is disabled' "$err_file"; then
    printf '  note: the API behind "gcloud %s %s" is not enabled; nothing here can bill.\n' "$1" "$2"
    return 0
  fi
  printf '  error: "gcloud %s" failed:\n' "$*" >&2
  sed 's/^/    /' "$err_file" >&2
  check_errors=$((check_errors + 1))
  return 1
}

# Print a table-format query result and count its rows (the first line is the
# table header; an empty result prints nothing).
report_table() {
  local rows
  if [[ -z "$query_output" ]]; then
    printf '  none\n'
    return 0
  fi
  rows="$(($(printf '%s\n' "$query_output" | wc -l) - 1))"
  printf '%s\n' "$query_output" | sed 's/^/  /'
  findings=$((findings + rows))
}

table_section() {
  local title="$1"
  shift
  section "$title"
  if query "$@"; then
    report_table
  fi
}

is_kept_bucket() {
  local candidate="$1" kept_name
  for kept_name in ${keep_buckets[@]+"${keep_buckets[@]}"}; do
    [[ "$kept_name" == "$candidate" ]] && return 0
  done
  return 1
}

printf 'Read-only GCP leftovers check for project %s (account %s)\n' "$project" "$active_account"

table_section 'GKE clusters (all locations)' \
  container clusters list \
  --format='table(name,location,status,currentNodeCount:label=NODES)'

table_section 'Compute Engine VM instances (all zones)' \
  compute instances list \
  --format='table(name,zone.basename():label=ZONE,status,machineType.basename():label=MACHINE_TYPE)'

# The ingress-nginx Service of type LoadBalancer creates these outside
# Terraform. A blank REGION column means a global rule.
table_section 'Forwarding rules / load balancers (global + regional)' \
  compute forwarding-rules list \
  --format='table(name,region.basename():label=REGION,IPAddress:label=IP_ADDRESS,IPProtocol:label=PROTOCOL,target.basename():label=TARGET)'

# Reserved addresses bill while they exist, and more when unattached. A blank
# REGION column means a global address.
table_section 'Reserved/static IP addresses (global + regional)' \
  compute addresses list \
  --format='table(name,region.basename():label=REGION,address,addressType:label=TYPE,status)'

# CNPG and Redis PVCs are dynamically provisioned disks outside Terraform.
table_section 'Persistent disks (zonal + regional)' \
  compute disks list \
  --format='table(name,zone.basename():label=ZONE,region.basename():label=REGION,sizeGb:label=SIZE_GB,type.basename():label=TYPE,status)'

section 'Cloud Routers and Cloud NAT'
if query compute routers list --format='value(name,region.basename())'; then
  routers="$query_output"
  if [[ -z "$routers" ]]; then
    printf '  none\n'
  else
    while IFS=$'\t' read -r router router_region; do
      [[ -n "$router" ]] || continue
      printf '  router %s (region %s)\n' "$router" "$router_region"
      findings=$((findings + 1))
      if query compute routers nats list --router "$router" --region "$router_region" --format='value(name)'; then
        while IFS= read -r nat; do
          [[ -n "$nat" ]] || continue
          printf '    NAT %s\n' "$nat"
          findings=$((findings + 1))
        done <<<"$query_output"
      fi
    done <<<"$routers"
  fi
fi

table_section 'Cloud DNS managed zones' \
  dns managed-zones list \
  --format='table(name,dnsName:label=DNS_NAME,visibility)'

# Repository names are projects/PROJECT/locations/LOCATION/repositories/NAME.
section 'Artifact Registry repositories (all locations, with size)'
if query artifacts repositories list --format='value(name,format,sizeBytes)'; then
  repositories="$query_output"
  if [[ -z "$repositories" ]]; then
    printf '  none\n'
  else
    while IFS=$'\t' read -r repository repository_format size_bytes; do
      [[ -n "$repository" ]] || continue
      repository_location="${repository#*/locations/}"
      repository_location="${repository_location%%/*}"
      size_bytes="${size_bytes:-0}"
      [[ "$size_bytes" =~ ^[0-9]+$ ]] || size_bytes=0
      printf '  %s  %s  %s  %s MiB\n' "${repository##*/}" "$repository_location" \
        "$repository_format" "$((size_bytes / 1048576))"
      findings=$((findings + 1))
    done <<<"$repositories"
  fi
fi

section 'Cloud Storage buckets (sizes include noncurrent versions)'
if query storage buckets list --format='value(name)'; then
  buckets="$query_output"
  if [[ -z "$buckets" ]]; then
    printf '  none\n'
  else
    while IFS= read -r bucket; do
      [[ -n "$bucket" ]] || continue
      # The size is informational: a failed read still lists and counts the
      # bucket, so it does not make the run incomplete.
      size="size unavailable"
      if du_output="$(gcloud storage du "gs://${bucket}" --summarize --all-versions \
        --readable-sizes --project "$project" --quiet </dev/null 2>/dev/null)"; then
        size="${du_output%%gs://*}"
        size="${size%"${size##*[![:space:]]}"}"
        [[ -n "$size" ]] || size="0 B"
      fi
      if is_kept_bucket "$bucket"; then
        printf '  gs://%s  %s  (kept by --keep-bucket; not counted)\n' "$bucket" "$size"
        kept=$((kept + 1))
      else
        printf '  gs://%s  %s\n' "$bucket" "$size"
        findings=$((findings + 1))
      fi
    done <<<"$buckets"
  fi
fi

table_section 'Secret Manager secrets' \
  secrets list \
  --format='table(name.basename():label=SECRET,createTime.date("%Y-%m-%d"):label=CREATED)'

section 'Summary'
printf '  billable findings: %s\n' "$findings"
printf '  kept buckets (listed, not counted): %s\n' "$kept"
printf '  checks that could not run: %s\n' "$check_errors"

if ((check_errors > 0)); then
  printf 'INCOMPLETE: at least one check failed, so this run cannot confirm the project is clean.\n' >&2
  exit 2
fi

if ((findings > 0)); then
  printf 'NOT CLEAN: %s resource(s) above can still bill.\n' "$findings"
  exit 1
fi

printf 'CLEAN: no billable leftovers found in %s.\n' "$project"

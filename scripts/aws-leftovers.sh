#!/usr/bin/env bash
# Read-only check for AWS resources that can still bill after the EKS
# foundation is torn down. It only calls describe-, list- and get- operations;
# it never creates, modifies, tags, or deletes anything.
#
# Exit status:
#   0  nothing billable found
#   1  at least one billable resource found (kept buckets excluded)
#   2  usage error, aws missing/unauthenticated, or a check could not run
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: scripts/aws-leftovers.sh REGION [--keep-bucket NAME]... [--profile NAME]

Lists AWS resources that can still bill after an EKS teardown. Regional
checks run in REGION: EKS clusters and node groups, EC2 instances that are not
terminated, NAT gateways, Elastic IPs, ELBv2 (ALB/NLB) and classic load
balancers, EBS volumes and self-owned snapshots, interface VPC endpoints, ECR
repositories (with size), Secrets Manager secrets, and CloudWatch log groups.
Account-wide checks: S3 buckets and Route 53 hosted zones.

  --keep-bucket NAME  Bucket you deliberately keep (for example the Terraform
                      state bucket from infra/aws/scripts/bootstrap-state.sh).
                      It is still listed but not counted as a finding.
                      Repeatable.
  --profile NAME      AWS CLI profile to use (default: AWS_PROFILE or the
                      default credential chain).
  -h, --help          Show this help.

The script is read-only and never prompts.
EOF
}

usage_error() {
  printf '%s\n\n' "$*" >&2
  usage >&2
  exit 2
}

region=""
keep_buckets=()

add_keep_bucket() {
  local name="${1#s3://}"
  name="${name%/}"
  [[ -n "$name" ]] || usage_error "--keep-bucket requires a bucket name."
  keep_buckets+=("$name")
}

while (($#)); do
  case "$1" in
    -h | --help)
      usage
      exit 0
      ;;
    --keep-bucket)
      [[ $# -ge 2 && -n "$2" ]] || usage_error "--keep-bucket requires a bucket name."
      add_keep_bucket "$2"
      shift 2
      ;;
    --keep-bucket=*)
      add_keep_bucket "${1#--keep-bucket=}"
      shift
      ;;
    --profile)
      [[ $# -ge 2 && -n "$2" ]] || usage_error "--profile requires a profile name."
      export AWS_PROFILE="$2"
      shift 2
      ;;
    --profile=*)
      [[ -n "${1#--profile=}" ]] || usage_error "--profile requires a profile name."
      export AWS_PROFILE="${1#--profile=}"
      shift
      ;;
    -*)
      usage_error "Unknown option: $1"
      ;;
    *)
      [[ -z "$region" ]] || usage_error "Unexpected extra argument: $1"
      region="$1"
      shift
      ;;
  esac
done

[[ -n "$region" ]] || usage_error "An AWS region is required, for example ap-south-1."
[[ "$region" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]+$ ]] || usage_error "Not an AWS region name: $region"

command -v aws >/dev/null || {
  printf 'aws CLI v2 is required for the leftovers check.\n' >&2
  exit 2
}

# Never page output and never open the interactive auto-prompt.
export AWS_PAGER=""
export AWS_CLI_AUTO_PROMPT=off

if ! caller="$(aws sts get-caller-identity --region "$region" \
  --query '[Account, Arn]' --output text </dev/null 2>/dev/null)" || [[ -z "$caller" ]]; then
  printf 'No usable AWS credentials. Sign in (for example with AWS IAM Identity Center) and rerun this read-only check.\n' >&2
  exit 2
fi
account="${caller%%$'\t'*}"
caller_arn="${caller#*$'\t'}"

err_file="$(mktemp)"
trap 'rm -f "$err_file"' EXIT

findings=0
kept=0
check_errors=0
query_output=""

section() {
  printf '\n== %s ==\n' "$1"
}

# Run one read-only aws query (SERVICE OPERATION ARGS...) in the region and
# store its text output in query_output, without "None" placeholders. Any
# failure is recorded so the run cannot report a false "clean".
aws_query() {
  query_output=""
  case "$2" in
    describe-* | list-* | get-*) ;;
    *)
      printf '  error: refusing non-read-only operation "%s %s".\n' "$1" "$2" >&2
      check_errors=$((check_errors + 1))
      return 1
      ;;
  esac
  if query_output="$(aws "$@" --region "$region" --output text </dev/null 2>"$err_file")"; then
    query_output="$(printf '%s\n' "$query_output" | grep -v -x -e 'None' -e '' || true)"
    return 0
  fi
  query_output=""
  printf '  error: "aws %s %s" failed:\n' "$1" "$2" >&2
  sed 's/^/    /' "$err_file" >&2
  check_errors=$((check_errors + 1))
  return 1
}

# Print each line of query_output as one finding.
report_rows() {
  local line
  if [[ -z "$query_output" ]]; then
    printf '  none\n'
    return 0
  fi
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    printf '  %s\n' "$line"
    findings=$((findings + 1))
  done <<<"$query_output"
}

rows_section() {
  local title="$1"
  shift
  section "$title"
  if aws_query "$@"; then
    report_rows
  fi
}

is_kept_bucket() {
  local candidate="$1" kept_name
  for kept_name in ${keep_buckets[@]+"${keep_buckets[@]}"}; do
    [[ "$kept_name" == "$candidate" ]] && return 0
  done
  return 1
}

printf 'Read-only AWS leftovers check for account %s in %s (identity %s)\n' \
  "$account" "$region" "$caller_arn"

# The EKS control plane bills about $0.10 per hour even with zero nodes.
section 'EKS clusters and managed node groups'
if aws_query eks list-clusters --query 'clusters[]'; then
  clusters="$query_output"
  if [[ -z "$clusters" ]]; then
    printf '  none\n'
  else
    for cluster in $clusters; do
      printf '  cluster %s\n' "$cluster"
      findings=$((findings + 1))
      if aws_query eks list-nodegroups --cluster-name "$cluster" --query 'nodegroups[]'; then
        for nodegroup in $query_output; do
          printf '    node group %s\n' "$nodegroup"
          findings=$((findings + 1))
        done
      fi
    done
  fi
fi

# Stopped instances no longer bill compute, but their EBS volumes and any
# public IPv4 addresses still do, so every non-terminated instance counts.
rows_section 'EC2 instances (not terminated)' \
  ec2 describe-instances \
  --filters 'Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped' \
  --query 'Reservations[].Instances[].[InstanceId, InstanceType, State.Name, Placement.AvailabilityZone]'

rows_section 'NAT gateways (pending or available)' \
  ec2 describe-nat-gateways \
  --filter 'Name=state,Values=pending,available' \
  --query 'NatGateways[].[NatGatewayId, VpcId, State]'

# Public IPv4 addresses bill per hour, attached or not.
rows_section 'Elastic IP addresses' \
  ec2 describe-addresses \
  --query 'Addresses[].[PublicIp, AllocationId, AssociationId || `unassociated`]'

# The ingress-nginx Service of type LoadBalancer creates these outside
# Terraform.
rows_section 'Load balancers (ALB / NLB / GWLB)' \
  elbv2 describe-load-balancers \
  --query 'LoadBalancers[].[LoadBalancerName, Type, State.Code]'

rows_section 'Classic load balancers' \
  elb describe-load-balancers \
  --query 'LoadBalancerDescriptions[].[LoadBalancerName, DNSName]'

# CNPG and other PVCs are EBS volumes outside Terraform.
rows_section 'EBS volumes (id, GiB, type, state)' \
  ec2 describe-volumes \
  --query 'Volumes[].[VolumeId, Size, VolumeType, State]'

rows_section 'EBS snapshots owned by this account (id, GiB, started)' \
  ec2 describe-snapshots \
  --owner-ids self \
  --query 'Snapshots[].[SnapshotId, VolumeSize, StartTime]'

# Gateway endpoints (S3, DynamoDB) are free; interface endpoints bill hourly.
rows_section 'Interface VPC endpoints' \
  ec2 describe-vpc-endpoints \
  --filters 'Name=vpc-endpoint-type,Values=Interface,GatewayLoadBalancer' \
  --query 'VpcEndpoints[?State != `deleted`].[VpcEndpointId, ServiceName, State]'

# The control plane creates one repository per service (rudder/<service_id>)
# outside Terraform. Storage bills per GB-month.
section 'ECR repositories (with size)'
if aws_query ecr describe-repositories --query 'repositories[].repositoryName'; then
  repositories="$query_output"
  if [[ -z "$repositories" ]]; then
    printf '  none\n'
  else
    for repository in $repositories; do
      # The size is informational: a failed read still lists and counts the
      # repository, so it does not make the run incomplete.
      size="size unavailable"
      if size_bytes="$(aws ecr describe-images --repository-name "$repository" \
        --region "$region" --query 'sum(imageDetails[].imageSizeInBytes)' \
        --output text </dev/null 2>/dev/null)"; then
        [[ "$size_bytes" =~ ^[0-9]+$ ]] || size_bytes=0
        size="$((size_bytes / 1048576)) MiB"
      fi
      printf '  %s  %s\n' "$repository" "$size"
      findings=$((findings + 1))
    done
  fi
fi

# list-buckets is account-wide: it returns buckets in every region.
section 'S3 buckets (all regions; storage includes noncurrent versions)'
if aws_query s3api list-buckets --query 'Buckets[].Name'; then
  buckets="$query_output"
  if [[ -z "$buckets" ]]; then
    printf '  none\n'
  else
    for bucket in $buckets; do
      location="region unavailable"
      if bucket_region="$(aws s3api get-bucket-location --bucket "$bucket" \
        --region "$region" --query LocationConstraint --output text </dev/null 2>/dev/null)"; then
        # S3 reports us-east-1 as an empty (None) location constraint.
        [[ "$bucket_region" == "None" || -z "$bucket_region" ]] && bucket_region="us-east-1"
        location="$bucket_region"
      fi
      if is_kept_bucket "$bucket"; then
        printf '  s3://%s  %s  (kept by --keep-bucket; not counted)\n' "$bucket" "$location"
        kept=$((kept + 1))
      else
        printf '  s3://%s  %s\n' "$bucket" "$location"
        findings=$((findings + 1))
      fi
    done
  fi
fi

# Hosted zones are global and bill per zone per month.
rows_section 'Route 53 hosted zones, account-wide (name, id, records)' \
  route53 list-hosted-zones \
  --query 'HostedZones[].[Name, Id, ResourceRecordSetCount]'

# Secrets scheduled for deletion are not listed (they do not bill), but their
# names stay reserved until the recovery window ends.
rows_section 'Secrets Manager secrets' \
  secretsmanager list-secrets \
  --query 'SecretList[].[Name, LastChangedDate]'

# The EKS cluster log group is created by Terraform with 7-day retention; a
# group with no retention keeps billing for storage indefinitely.
rows_section 'CloudWatch log groups (name, stored bytes, retention days)' \
  logs describe-log-groups \
  --query 'logGroups[].[logGroupName, storedBytes, retentionInDays]'

section 'Summary'
printf '  billable findings: %s\n' "$findings"
printf '  kept buckets (listed, not counted): %s\n' "$kept"
printf '  checks that could not run: %s\n' "$check_errors"

if ((check_errors > 0)); then
  printf 'INCOMPLETE: at least one check failed, so this run cannot confirm the account is clean.\n' >&2
  exit 2
fi

if ((findings > 0)); then
  printf 'NOT CLEAN: %s resource(s) above can still bill.\n' "$findings"
  exit 1
fi

printf 'CLEAN: no billable leftovers found in %s for account %s.\n' "$region" "$account"

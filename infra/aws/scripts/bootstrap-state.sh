#!/usr/bin/env bash
# OWNER-RUN ONLY. This script creates and changes a cloud resource (the
# Terraform state bucket) and can bill. Agents and CI never run it.
#
# Create, or bring back into shape, the versioned, encrypted,
# public-access-blocked S3 bucket that holds infra/aws/terraform state. It is
# idempotent: every step is safe to repeat. The bucket costs pennies a month
# and is deliberately outside the Terraform root, so a teardown keeps it; pass
# it to scripts/aws-leftovers.sh with --keep-bucket.
set -euo pipefail

: "${RUDDER_TF_STATE_BUCKET:?Set RUDDER_TF_STATE_BUCKET to a globally unique bucket name}"
: "${RUDDER_AWS_REGION:=ap-south-1}"

export AWS_PAGER=""

command -v aws >/dev/null || {
  printf 'aws CLI v2 is required.\n' >&2
  exit 1
}

aws sts get-caller-identity --query Arn --output text >/dev/null || {
  printf 'No usable AWS credentials. Sign in (for example with AWS IAM Identity Center) and rerun.\n' >&2
  exit 1
}

if ! aws s3api head-bucket --bucket "$RUDDER_TF_STATE_BUCKET" >/dev/null 2>&1; then
  if [[ "$RUDDER_AWS_REGION" == "us-east-1" ]]; then
    aws s3api create-bucket --bucket "$RUDDER_TF_STATE_BUCKET" --region "$RUDDER_AWS_REGION"
  else
    aws s3api create-bucket --bucket "$RUDDER_TF_STATE_BUCKET" --region "$RUDDER_AWS_REGION" \
      --create-bucket-configuration "LocationConstraint=${RUDDER_AWS_REGION}"
  fi
fi

aws s3api put-bucket-ownership-controls --bucket "$RUDDER_TF_STATE_BUCKET" \
  --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
aws s3api put-public-access-block --bucket "$RUDDER_TF_STATE_BUCKET" \
  --public-access-block-configuration \
  'BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true'
aws s3api put-bucket-versioning --bucket "$RUDDER_TF_STATE_BUCKET" \
  --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$RUDDER_TF_STATE_BUCKET" \
  --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-bucket-policy --bucket "$RUDDER_TF_STATE_BUCKET" --policy "$(cat <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "DenyInsecureTransport",
      "Effect": "Deny",
      "Principal": "*",
      "Action": "s3:*",
      "Resource": [
        "arn:aws:s3:::${RUDDER_TF_STATE_BUCKET}",
        "arn:aws:s3:::${RUDDER_TF_STATE_BUCKET}/*"
      ],
      "Condition": {"Bool": {"aws:SecureTransport": "false"}}
    }
  ]
}
EOF
)"

printf 'Initialise Terraform with:\n\n'
printf '  terraform -chdir=infra/aws/terraform init \\\n'
printf '    -backend-config="bucket=%s" \\\n' "$RUDDER_TF_STATE_BUCKET"
printf '    -backend-config="key=rudder/production.tfstate" \\\n'
printf '    -backend-config="region=%s" \\\n' "$RUDDER_AWS_REGION"
printf '    -backend-config="use_lockfile=true"\n'

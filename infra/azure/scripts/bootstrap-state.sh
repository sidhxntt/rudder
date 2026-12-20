#!/usr/bin/env bash
# OWNER-RUN ONLY. This script creates billable Azure resources (a resource
# group and a storage account for Terraform state). No agent or CI job runs it.
#
# Creates the Terraform state backend for infra/azure/terraform: a resource
# group, a StorageV2 LRS account with shared keys disabled, blob versioning
# and soft delete, and a private "tfstate" container. It is idempotent: every
# step checks before it creates. Status: Implemented, not Verified.
set -euo pipefail

: "${RUDDER_AZURE_SUBSCRIPTION_ID:?Set RUDDER_AZURE_SUBSCRIPTION_ID}"
: "${RUDDER_TF_STATE_RG:?Set RUDDER_TF_STATE_RG to the state resource group name}"
: "${RUDDER_TF_STATE_ACCOUNT:?Set RUDDER_TF_STATE_ACCOUNT to a globally unique storage account name}"
: "${RUDDER_AZURE_LOCATION:=centralindia}"

export AZURE_CORE_ONLY_SHOW_ERRORS=true
sub=(--subscription "$RUDDER_AZURE_SUBSCRIPTION_ID")

# The state group is tagged purpose=terraform-state, not platform=rudder, so
# scripts/azure-leftovers.sh does not count it after a teardown. Keep the
# account with --keep-storage-account instead.
if [[ "$(az group exists --name "$RUDDER_TF_STATE_RG" "${sub[@]}")" != "true" ]]; then
  az group create --name "$RUDDER_TF_STATE_RG" --location "$RUDDER_AZURE_LOCATION" \
    --tags purpose=terraform-state "${sub[@]}" >/dev/null
fi

if ! az storage account show --name "$RUDDER_TF_STATE_ACCOUNT" \
  --resource-group "$RUDDER_TF_STATE_RG" "${sub[@]}" >/dev/null 2>&1; then
  az storage account create --name "$RUDDER_TF_STATE_ACCOUNT" \
    --resource-group "$RUDDER_TF_STATE_RG" --location "$RUDDER_AZURE_LOCATION" \
    --sku Standard_LRS --kind StorageV2 \
    --allow-shared-key-access false --allow-blob-public-access false \
    --min-tls-version TLS1_2 --https-only true \
    --tags purpose=terraform-state "${sub[@]}" >/dev/null
fi

az storage account blob-service-properties update \
  --account-name "$RUDDER_TF_STATE_ACCOUNT" --resource-group "$RUDDER_TF_STATE_RG" \
  --enable-versioning true --enable-delete-retention true --delete-retention-days 7 \
  "${sub[@]}" >/dev/null

# Resource Manager container create: no account key and no data-plane role
# are needed for this step.
if ! az storage container-rm show --name tfstate \
  --storage-account "$RUDDER_TF_STATE_ACCOUNT" --resource-group "$RUDDER_TF_STATE_RG" \
  "${sub[@]}" >/dev/null 2>&1; then
  az storage container-rm create --name tfstate \
    --storage-account "$RUDDER_TF_STATE_ACCOUNT" --resource-group "$RUDDER_TF_STATE_RG" \
    --public-access off "${sub[@]}" >/dev/null
fi

# Terraform reads and writes state with Entra ID (use_azuread_auth=true), so
# the signed-in operator needs a blob data role on this account.
account_id="$(az storage account show --name "$RUDDER_TF_STATE_ACCOUNT" \
  --resource-group "$RUDDER_TF_STATE_RG" "${sub[@]}" --query id -o tsv)"
operator_id="$(az ad signed-in-user show --query id -o tsv)"
existing="$(az role assignment list --assignee "$operator_id" \
  --role "Storage Blob Data Contributor" --scope "$account_id" "${sub[@]}" \
  --query 'length(@)' -o tsv)"
if [[ "$existing" == "0" ]]; then
  az role assignment create --assignee-object-id "$operator_id" \
    --assignee-principal-type User --role "Storage Blob Data Contributor" \
    --scope "$account_id" "${sub[@]}" >/dev/null
  printf 'Granted Storage Blob Data Contributor; it can take a few minutes to apply.\n'
fi

printf 'Initialise Terraform with:\n\n'
printf '  terraform -chdir=infra/azure/terraform init \\\n'
printf '    -backend-config="resource_group_name=%s" \\\n' "$RUDDER_TF_STATE_RG"
printf '    -backend-config="storage_account_name=%s" \\\n' "$RUDDER_TF_STATE_ACCOUNT"
printf '    -backend-config="container_name=tfstate" \\\n'
printf '    -backend-config="key=rudder/production.tfstate" \\\n'
printf '    -backend-config="use_azuread_auth=true"\n'

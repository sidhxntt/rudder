.PHONY: reset-local reset-history kind-up kind-down kind-control-plane verify-kind verify-kind-standalone verify-kind-gcs gke-preflight gke-bootstrap gke-verify eks-preflight eks-bootstrap eks-verify aks-preflight aks-bootstrap aks-verify

## Remove all local Rudder release history and restart the development stack.
## This is intentionally local-only: it acts on docker-compose.dev.yml and
## release projects created by the local Rudder agent.
reset-local:
	bash scripts/reset-local.sh

## Backwards-friendly name for the same destructive local reset.
reset-history: reset-local

## Create the isolated local Kind cluster, local registry bridge, and ingress.
kind-up:
	bash infra/kind/bootstrap.sh

## Delete only the local Kind cluster. The normal Docker development stack is untouched.
kind-down:
	kind delete cluster --name rudder-kind

## Kube context the Kind recipes read the API-server endpoint from.
KIND_CONTEXT ?= kind-rudder-kind

# Shell fragment shared by the Kind recipes. It sets api_server_endpoint and
# api_server_endpoint_port from the Kind cluster's `kubernetes` Endpoints and
# exits non-zero with a message when the lookup fails or returns anything other
# than an IPv4 address and a TCP port. A stale or missing Kind kube context must
# stop the recipe here; it must never continue with
# RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR=/32.
KIND_API_SERVER_ENDPOINT = set -eu; \
	kind_endpoint_fail() { printf 'Kind API-server endpoint lookup failed: %s\nRefresh the kube context with: kind export kubeconfig --name rudder-kind\n' "$$1" >&2; exit 1; }; \
	api_server_endpoint=$$(kubectl -n default get endpoints kubernetes --context "$(KIND_CONTEXT)" -o jsonpath='{.subsets[0].addresses[0].ip}') || kind_endpoint_fail "kubectl could not read the kubernetes Endpoints through context $(KIND_CONTEXT)"; \
	api_server_endpoint_port=$$(kubectl -n default get endpoints kubernetes --context "$(KIND_CONTEXT)" -o jsonpath='{.subsets[0].ports[0].port}') || kind_endpoint_fail "kubectl could not read the kubernetes Endpoints port through context $(KIND_CONTEXT)"; \
	printf '%s\n' "$$api_server_endpoint" | grep -Eqx '([0-9]{1,3}\.){3}[0-9]{1,3}' || kind_endpoint_fail "endpoint address '$$api_server_endpoint' is not an IPv4 address"; \
	case "$$api_server_endpoint_port" in ''|*[!0-9]*) kind_endpoint_fail "endpoint port '$$api_server_endpoint_port' is not a number";; esac; \
	{ [ "$$api_server_endpoint_port" -ge 1 ] && [ "$$api_server_endpoint_port" -le 65535 ]; } || kind_endpoint_fail "endpoint port $$api_server_endpoint_port is out of range"; \
	printf 'Kind API-server endpoint: %s/32, port %s\n' "$$api_server_endpoint" "$$api_server_endpoint_port"

## Restart the control plane and its local accounting agent with the Kubernetes runtime selected.
## Fails before touching Compose when the Kind API-server endpoint cannot be read.
kind-control-plane:
	$(KIND_API_SERVER_ENDPOINT); \
	RUDDER_RUNTIME=kubernetes RUDDER_REGISTRY=kind-registry:5000 RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$$api_server_endpoint/32" RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT="$$api_server_endpoint_port" docker compose -f docker-compose.dev.yml -f docker-compose.kind.yml up -d --build --force-recreate control-plane agent

## Exercise the real Kubernetes adapter against Kind and verify a public ingress.
## The verifier runs on the host, so pass it the same API-server egress endpoint
## as kind-control-plane (CNPG pods cannot reconcile without it) and the
## local-only MinIO backup target from docker-compose.kind.yml. Every value can
## be overridden from the environment. The Kind endpoint is still read (and the
## recipe stops if it cannot be) so a stale kube context fails loudly.
## Readiness and backup waits default to 300 s; on a loaded host raise them with
## RUDDER_VERIFY_KIND_TIMEOUT_SECONDS=600 make verify-kind (verify-kind-gcs too).
verify-kind:
	$(KIND_API_SERVER_ENDPOINT); \
	cd control-plane; \
	RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR:-$$api_server_endpoint/32}" RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT:-$$api_server_endpoint_port}" RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT="$${RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT:-http://minio:9000}" RUDDER_KUBERNETES_BACKUP_S3_BUCKET="$${RUDDER_KUBERNETES_BACKUP_S3_BUCKET:-rudder-backups}" RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY="$${RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY:-rudder-local}" RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY="$${RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY:-rudder-local-backup-password}" RUDDER_KUBERNETES_BACKUP_S3_REGION="$${RUDDER_KUBERNETES_BACKUP_S3_REGION:-us-east-1}" uv run python scripts/verify_kind.py

## Prove directly created services (no GitHub import) run on Kind: a
## traefik/whoami Docker-image service and a Postgres template, deployed through
## the real Kubernetes adapter into a fresh environment namespace, with a public
## ingress, name-based reachability, a scale operation, a template backup (MinIO)
## and service deletion. Only that namespace is created and removed. Same
## endpoint, backup and timeout variables as verify-kind.
verify-kind-standalone:
	$(KIND_API_SERVER_ENDPOINT); \
	cd control-plane; \
	RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR:-$$api_server_endpoint/32}" RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT:-$$api_server_endpoint_port}" RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT="$${RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT:-http://minio:9000}" RUDDER_KUBERNETES_BACKUP_S3_BUCKET="$${RUDDER_KUBERNETES_BACKUP_S3_BUCKET:-rudder-backups}" RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY="$${RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY:-rudder-local}" RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY="$${RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY:-rudder-local-backup-password}" RUDDER_KUBERNETES_BACKUP_S3_REGION="$${RUDDER_KUBERNETES_BACKUP_S3_REGION:-us-east-1}" uv run python scripts/verify_kind_standalone.py

## Local-only drill of the GKE (GCS) backup path: CNPG backup, WAL archiving and
## point-in-time recovery against fsouza/fake-gcs-server on the Kind network.
## Workload Identity and IAM are NOT exercised (the emulator is anonymous).
verify-kind-gcs:
	docker compose -f docker-compose.dev.yml -f docker-compose.kind.yml --profile gcs-emulator up -d fake-gcs
	fake_gcs_id=$$(docker compose -f docker-compose.dev.yml -f docker-compose.kind.yml --profile gcs-emulator ps -q fake-gcs) && test -n "$$fake_gcs_id" || { printf 'The fake-gcs container is not running.\n' >&2; exit 1; }; docker inspect "$$fake_gcs_id" --format '{{range $$network, $$_ := .NetworkSettings.Networks}}{{println $$network}}{{end}}' | grep -Fxq kind || docker network connect --alias fake-gcs kind "$$fake_gcs_id"
	$(KIND_API_SERVER_ENDPOINT); \
	cd control-plane; \
	RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR:-$$api_server_endpoint/32}" RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT:-$$api_server_endpoint_port}" RUDDER_KIND_GCS_EMULATOR_HOST="$${RUDDER_KIND_GCS_EMULATOR_HOST:-http://fake-gcs:443}" RUDDER_KIND_GCS_EMULATOR_URL="$${RUDDER_KIND_GCS_EMULATOR_URL:-http://127.0.0.1:4443}" uv run python scripts/verify_kind_gcs.py

## Read-only production gate: verifies Terraform ADC, live GKE health, CPU quota,
## and the Secret Manager runtime secret (key names and OK/MISSING/UNSAFE only).
gke-preflight:
	bash infra/gcp/scripts/preflight-gke.sh

## Install or reconcile shared GKE platform components from explicit operator inputs.
## Required RUDDER_* and pinned chart-version variables are validated by the script.
gke-bootstrap:
	bash infra/gcp/scripts/bootstrap-platform.sh

## Read-only verification of the shared Phase 4 GKE platform contract.
gke-verify:
	bash infra/gcp/scripts/verify-gke.sh

# --- AWS (EKS) and Azure (AKS) ------------------------------------------------
# Status: Implemented (contract-tested), not Verified. Every target below talks
# to a real cloud account: owner-run only, never run by an agent or CI. The
# bootstrap targets change a running cluster and create resources that bill.
# Each script checks its own required variables and stops before calling the
# cloud when one is missing. See docs/eks-operations.md and
# docs/aks-operations.md.

## Owner-run; touches a real AWS account (read-only). EKS preflight: operator
## identity, EC2 vCPU quota and, when they exist, the cluster, add-ons, node
## groups and the runtime secret.
## Requires RUDDER_AWS_REGION, RUDDER_EKS_CLUSTER, RUDDER_REQUIRED_EKS_VCPUS.
## Optional RUDDER_KUBERNETES_WORKLOAD_POOL, RUDDER_CONTROL_PLANE_SECRET_NAME.
eks-preflight:
	bash infra/aws/scripts/preflight-eks.sh

## Owner-run; bills. Installs the Rudder platform on a running EKS cluster (the
## ingress-nginx Network Load Balancer bills hourly) and refreshes the
## kubeconfig itself. Requires RUDDER_AWS_REGION, RUDDER_EKS_CLUSTER,
## RUDDER_BACKUP_BUCKET, RUDDER_BACKUP_ROLE_ARN, RUDDER_ROUTE53_ZONE_ID,
## RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR, RUDDER_CONTROL_PLANE_IMAGE,
## RUDDER_CONTROL_PLANE_HOST, RUDDER_KUBERNETES_PUBLIC_DOMAIN, RUDDER_REGISTRY,
## RUDDER_CONTROL_PLANE_SECRET_NAME, RUDDER_ACME_EMAIL,
## RUDDER_KUBERNETES_CERTIFICATE_ISSUER, RUDDER_DNS_NAME and the five
## *_CHART_VERSION variables. Optional RUDDER_KUBERNETES_BACKUP_AWS_IDENTITY_READY
## (default false) and RUDDER_BUILDKIT_POOL (default workloads).
eks-bootstrap:
	bash infra/aws/scripts/bootstrap-platform.sh

## Owner-run; touches a real EKS cluster (read-only). Run
## infra/aws/scripts/configure-kubectl.sh first; it refuses any other context.
## Requires RUDDER_AWS_REGION, RUDDER_EKS_CLUSTER,
## RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR.
eks-verify:
	bash infra/aws/scripts/verify-eks.sh

## Owner-run; touches a real Azure subscription (read-only). AKS preflight:
## account, regional vCPU quota and, when named, the cluster shape and the
## runtime secret in Key Vault.
## Requires RUDDER_AZURE_SUBSCRIPTION_ID, RUDDER_AZURE_LOCATION,
## RUDDER_REQUIRED_AKS_VCPUS. Optional RUDDER_AZURE_RESOURCE_GROUP with
## RUDDER_AKS_CLUSTER, RUDDER_AZURE_KEY_VAULT, RUDDER_AKS_VM_FAMILY,
## RUDDER_CONTROL_PLANE_SECRET_NAME.
aks-preflight:
	bash infra/azure/scripts/preflight-aks.sh

## Owner-run; bills. Installs the Rudder platform on a running AKS cluster (load
## balancer rules, public IPs and managed disks bill) and refreshes the
## kubeconfig itself. Requires RUDDER_AZURE_SUBSCRIPTION_ID,
## RUDDER_AZURE_TENANT_ID, RUDDER_AZURE_RESOURCE_GROUP, RUDDER_AKS_CLUSTER,
## RUDDER_AZURE_AKS_OIDC_ISSUER_URL, RUDDER_RUNTIME_CLIENT_ID,
## RUDDER_BACKUP_CLIENT_ID, RUDDER_AZURE_BACKUP_IDENTITY_NAME,
## RUDDER_BACKUP_IDENTITY_BROKER_CLIENT_ID, RUDDER_CERT_MANAGER_CLIENT_ID,
## RUDDER_EXTERNAL_DNS_CLIENT_ID, RUDDER_SECRET_SYNC_CLIENT_ID,
## RUDDER_BACKUP_STORAGE_ACCOUNT, RUDDER_BACKUP_CONTAINER,
## RUDDER_AZURE_KEY_VAULT, RUDDER_AZURE_DNS_ZONE, RUDDER_CONTROL_PLANE_IMAGE,
## RUDDER_CONTROL_PLANE_HOST, RUDDER_KUBERNETES_PUBLIC_DOMAIN, RUDDER_REGISTRY,
## RUDDER_CONTROL_PLANE_SECRET_NAME, RUDDER_ACME_EMAIL,
## RUDDER_KUBERNETES_CERTIFICATE_ISSUER, RUDDER_DNS_NAME and the five
## *_CHART_VERSION variables. Optional RUDDER_AZURE_BACKUP_IDENTITY_READY
## (default false) and RUDDER_BUILDKIT_POOL (default workloads).
aks-bootstrap:
	bash infra/azure/scripts/bootstrap-platform.sh

## Owner-run; touches a real AKS cluster (read-only in Azure and Kubernetes, but
## it rewrites the local kubeconfig through configure-kubectl.sh).
## Requires RUDDER_AZURE_SUBSCRIPTION_ID, RUDDER_AZURE_RESOURCE_GROUP,
## RUDDER_AKS_CLUSTER.
aks-verify:
	bash infra/azure/scripts/verify-aks.sh

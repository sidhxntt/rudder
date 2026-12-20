.PHONY: reset-local reset-history kind-up kind-down kind-control-plane verify-kind verify-kind-gcs gke-preflight gke-bootstrap gke-verify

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

## Restart the control plane and its local accounting agent with the Kubernetes runtime selected.
kind-control-plane:
	api_server_endpoint=$$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].addresses[0].ip}'); api_server_endpoint_port=$$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].ports[0].port}'); test -n "$$api_server_endpoint"; test -n "$$api_server_endpoint_port"; RUDDER_RUNTIME=kubernetes RUDDER_REGISTRY=kind-registry:5000 RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$$api_server_endpoint/32" RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT="$$api_server_endpoint_port" docker compose -f docker-compose.dev.yml -f docker-compose.kind.yml up -d --build --force-recreate control-plane agent

## Exercise the real Kubernetes adapter against Kind and verify a public ingress.
## The verifier runs on the host, so pass it the same API-server egress endpoint
## as kind-control-plane (CNPG pods cannot reconcile without it) and the
## local-only MinIO backup target from docker-compose.kind.yml. Every value can
## be overridden from the environment.
verify-kind:
	api_server_endpoint=$$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].addresses[0].ip}'); api_server_endpoint_port=$$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].ports[0].port}'); test -n "$$api_server_endpoint"; test -n "$$api_server_endpoint_port"; cd control-plane && RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR:-$$api_server_endpoint/32}" RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT:-$$api_server_endpoint_port}" RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT="$${RUDDER_KUBERNETES_BACKUP_S3_ENDPOINT:-http://minio:9000}" RUDDER_KUBERNETES_BACKUP_S3_BUCKET="$${RUDDER_KUBERNETES_BACKUP_S3_BUCKET:-rudder-backups}" RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY="$${RUDDER_KUBERNETES_BACKUP_S3_ACCESS_KEY:-rudder-local}" RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY="$${RUDDER_KUBERNETES_BACKUP_S3_SECRET_KEY:-rudder-local-backup-password}" RUDDER_KUBERNETES_BACKUP_S3_REGION="$${RUDDER_KUBERNETES_BACKUP_S3_REGION:-us-east-1}" uv run python scripts/verify_kind.py

## Local-only drill of the GKE (GCS) backup path: CNPG backup, WAL archiving and
## point-in-time recovery against fsouza/fake-gcs-server on the Kind network.
## Workload Identity and IAM are NOT exercised (the emulator is anonymous).
verify-kind-gcs:
	docker compose -f docker-compose.dev.yml -f docker-compose.kind.yml --profile gcs-emulator up -d fake-gcs
	fake_gcs_id=$$(docker compose -f docker-compose.dev.yml -f docker-compose.kind.yml --profile gcs-emulator ps -q fake-gcs); test -n "$$fake_gcs_id"; docker inspect "$$fake_gcs_id" --format '{{range $$network, $$_ := .NetworkSettings.Networks}}{{println $$network}}{{end}}' | grep -Fxq kind || docker network connect --alias fake-gcs kind "$$fake_gcs_id"
	api_server_endpoint=$$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].addresses[0].ip}'); api_server_endpoint_port=$$(kubectl -n default get endpoints kubernetes -o jsonpath='{.subsets[0].ports[0].port}'); test -n "$$api_server_endpoint"; test -n "$$api_server_endpoint_port"; cd control-plane && RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR:-$$api_server_endpoint/32}" RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT="$${RUDDER_KUBERNETES_API_SERVER_ENDPOINT_PORT:-$$api_server_endpoint_port}" RUDDER_KIND_GCS_EMULATOR_HOST="$${RUDDER_KIND_GCS_EMULATOR_HOST:-http://fake-gcs:443}" RUDDER_KIND_GCS_EMULATOR_URL="$${RUDDER_KIND_GCS_EMULATOR_URL:-http://127.0.0.1:4443}" uv run python scripts/verify_kind_gcs.py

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

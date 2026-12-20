"""Private, separately-authorised backup identity broker.

This app runs in its own Pod and is the sole Rudder workload permitted to add
and remove per-environment workload identity bindings for CloudNativePG
backups (GKE: Workload Identity members on the dedicated backup GSA; EKS: Pod
Identity associations with the backup role; AKS: federated identity
credentials on the backup identity).  It has no public Service or Ingress; a
NetworkPolicy admits only the control plane.

Both routes apply the same guards before any cloud call: the namespace must
be a ``rudder-`` environment namespace and a DNS label, and the ServiceAccount
a DNS label.  The control plane calls DELETE after it has deleted an
environment's namespace; removal is idempotent.

The target comes from ``RUDDER_KUBERNETES_TARGET`` and defaults to ``gke``:
the shared platform manifest sets none, while the EKS and AKS overlays set
their own.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from rudder_cp.runtime.backup_identity import (
    GoogleIamPolicyApi,
    MetadataGoogleIamPolicyApi,
    check_binding_request,
)
from rudder_cp.runtime.providers import broker_for_target

if TYPE_CHECKING:
    from rudder_cp.runtime.providers.base import BackupIdentityBinder


class CloudNativePgBindingRequest(BaseModel):
    namespace: str
    service_account_name: str


def create_backup_identity_broker_app(
    *,
    project_id: str | None = None,
    backup_service_account: str | None = None,
    iam_factory: Callable[[], GoogleIamPolicyApi] = MetadataGoogleIamPolicyApi,
) -> FastAPI:
    """Build the minimal internal-only broker application.

    Configuration is supplied separately from the control-plane runtime secret;
    the broker does not receive user sessions, GitHub credentials, database
    credentials, or bucket keys.
    """

    configured_project_id = project_id or os.environ.get("RUDDER_GCP_PROJECT_ID", "")
    configured_backup_gsa = backup_service_account or os.environ.get(
        "RUDDER_KUBERNETES_BACKUP_GCP_SERVICE_ACCOUNT", ""
    )
    target = os.environ.get("RUDDER_KUBERNETES_TARGET", "gke")
    app = FastAPI(title="Rudder backup identity broker", docs_url=None, redoc_url=None)

    @app.get("/healthz", tags=["meta"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    def configured_broker() -> BackupIdentityBinder:
        try:
            broker = broker_for_target(
                target,
                project_id=configured_project_id,
                backup_service_account=configured_backup_gsa,
                iam_factory=iam_factory,
            )
        except ValueError as exc:
            # A target whose broker cannot run here fails closed.
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if broker is None:
            raise HTTPException(status_code=503, detail="backup identity broker is not configured")
        return broker

    def guard(namespace: str, service_account_name: str | None) -> None:
        try:
            check_binding_request(namespace, service_account_name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/internal/backup-identities/cloudnativepg", tags=["internal"])
    async def bind_cloudnativepg(request: CloudNativePgBindingRequest) -> dict[str, str]:
        guard(request.namespace, request.service_account_name)
        broker = configured_broker()
        try:
            await broker.ensure_cnpg_binding(
                namespace=request.namespace,
                service_account_name=request.service_account_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"status": "bound"}

    @app.delete("/internal/backup-identities/cloudnativepg/{namespace}", tags=["internal"])
    async def unbind_cloudnativepg(
        namespace: str, service_account_name: str | None = None
    ) -> dict[str, str | int]:
        """Remove a deleted environment's bindings (one ServiceAccount's, if
        given). Idempotent: nothing left to remove still answers 200."""

        guard(namespace, service_account_name)
        broker = configured_broker()
        try:
            removed = await broker.remove_cnpg_bindings(
                namespace=namespace, service_account_name=service_account_name
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"status": "unbound", "removed": removed}

    return app


app = create_backup_identity_broker_app()

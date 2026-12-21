"""Local-only drill of the GKE (GCS) PostgreSQL backup path on Kind.

``make verify-kind-gcs`` runs this against fsouza/fake-gcs-server. It renders
the managed PostgreSQL cluster through the runtime's real GCS branch
(``gs://`` destination, ``googleCredentials.gkeEnvironment``, the Workload
Identity ServiceAccount annotation, and the GCS backup-egress NetworkPolicy)
inside a namespace carrying Rudder's default-deny guardrails. It then takes a
base backup, archives WAL, and recovers a scratch cluster to a point in time,
exactly like the S3/MinIO drill in ``verify_kind.py``.

What is local-only and therefore NOT proven here:

* ``STORAGE_EMULATOR_HOST`` is added to the CNPG Cluster ``env`` by this
  script, never by product code. google-cloud-storage then uses anonymous
  credentials, so Workload Identity, IAM, and the backup identity broker are
  bypassed entirely (they cannot be emulated).
* The emulator listens on plain HTTP on port 443 so the product's GCS egress
  rule (TCP 443) is what admits it; real GCS is HTTPS.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import uuid
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import verify_kind
from kubernetes_asyncio import client
from kubernetes_asyncio.client import ApiException

from rudder_cp.config import Settings
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, CloudNativePostgresSpec
from rudder_cp.runtime.targets import runtime_settings_from

GCS_BUCKET = "rudder-gcs-backups"
GCP_PROJECT = "rudder-local"
# Never bound to anything: the emulator ignores identity. It only has to make
# the runtime render its real GKE annotation and ServiceAccount.
GCP_SERVICE_ACCOUNT = "rudder-backup@rudder-local.iam.gserviceaccount.com"


def emulator_runtime_settings(settings: Settings):
    """The control plane's Kind settings with only the GCS target switched on.

    S3 fields are cleared because the runtime prefers S3 when both are set.
    """
    return dataclasses.replace(
        runtime_settings_from(settings),
        backup_s3_endpoint="",
        backup_s3_bucket="",
        backup_s3_access_key="",
        backup_s3_secret_key="",
        backup_gcs_bucket=GCS_BUCKET,
        backup_gcp_service_account=GCP_SERVICE_ACCOUNT,
        backup_gcp_project_id=GCP_PROJECT,
    )


def with_cluster_env(body: dict[str, object], env: dict[str, str]) -> dict[str, object]:
    """Append ``env`` to a CNPG Cluster body without dropping runtime env."""
    spec = body.get("spec")
    if body.get("kind") != "Cluster" or not isinstance(spec, dict):
        return body
    existing = [item for item in spec.get("env", []) if item.get("name") != env["name"]]
    spec["env"] = [*existing, dict(env)]
    return body


def _ensure_bucket(emulator_url: str) -> None:
    request = Request(
        f"{emulator_url}/storage/v1/b?project={GCP_PROJECT}",
        data=json.dumps({"name": GCS_BUCKET}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=10):
            return
    except HTTPError as exc:
        if exc.code != 409:  # already exists
            raise


def _list_objects(emulator_url: str, prefix: str) -> list[tuple[str, int]]:
    url = (
        f"{emulator_url}/storage/v1/b/{GCS_BUCKET}/o?prefix={quote(prefix, safe='')}"
    )
    with urlopen(url, timeout=10) as response:
        payload = json.load(response)
    return [(item["name"], int(item.get("size", 0))) for item in payload.get("items", [])]


async def main() -> None:
    seconds = verify_kind.timeout_seconds()
    try:
        await _verify_gcs_drill(seconds)
    except Exception as exc:
        hint = verify_kind.timeout_hint(exc, seconds, command="make verify-kind-gcs")
        if hint is None:
            raise
        raise RuntimeError(f"{exc}\n{hint}") from exc


async def _verify_gcs_drill(wait_seconds: int) -> None:
    emulator_host = os.environ["RUDDER_KIND_GCS_EMULATOR_HOST"]
    emulator_url = os.environ["RUDDER_KIND_GCS_EMULATOR_URL"].rstrip("/")
    suffix = uuid.uuid4().hex[:8]
    settings = Settings(
        runtime="kubernetes",
        kubernetes_kubeconfig=os.environ.get("RUDDER_KUBERNETES_KUBECONFIG", ""),
        secret_keys="",
    )
    runtime_settings = emulator_runtime_settings(settings)
    if not runtime_settings.gcs_backup_configured or runtime_settings.s3_backup_configured:
        raise RuntimeError("GCS emulator drill must render only the GCS backup branch")
    await asyncio.to_thread(_ensure_bucket, emulator_url)
    verify_kind._step(f"fake-gcs-server bucket gs://{GCS_BUCKET} ready at {emulator_host}")

    api = await AsyncKubernetesApi.from_kubeconfig(
        runtime_settings, kubeconfig_path=settings.kubernetes_kubeconfig
    )
    namespace = f"rudder-gcs-{suffix}"
    labels = {
        "app.kubernetes.io/managed-by": "rudder",
        "rudder.project": "kind-gcs-emulator",
        "rudder.environment": f"gcs-{suffix}",
        "rudder.release": "stateful",
    }
    emulator_env = {"name": "STORAGE_EMULATOR_HOST", "value": emulator_host}
    create_custom = api.custom.create_namespaced_custom_object

    async def create_with_emulator(**kwargs):
        if kwargs.get("plural") == "clusters":
            kwargs["body"] = with_cluster_env(kwargs["body"], emulator_env)
        return await create_custom(**kwargs)

    # Test-only seam: product code never learns about the emulator.
    api.custom.create_namespaced_custom_object = create_with_emulator
    try:
        await verify_kind._assert_network_policy_enforcer(api)
        verify_kind._step("Calico calico-node is ready (NetworkPolicy is enforced)")
        await api.ensure_namespace(namespace, labels)
        await api.ensure_guardrails(namespace, labels)
        await api.ensure_cnpg_backup_service_account(namespace, name="postgres", labels=labels)
        spec = CloudNativePostgresSpec(
            name="postgres",
            service_name="postgres",
            app_database="app",
            app_user="rudder",
            app_password=uuid.uuid4().hex,
            storage_size_mb=1024,
            instances=1,
            labels=labels,
            backup_retention_days=7,
        )
        await api.apply_cloudnative_postgres(namespace, spec)
        await api.wait_cloudnative_postgres_ready(
            namespace, spec, timeout_seconds=wait_seconds, poll_seconds=3
        )
        cluster = await api.custom.get_namespaced_custom_object(
            group="postgresql.cnpg.io",
            version="v1",
            namespace=namespace,
            plural="clusters",
            name="postgres",
        )
        store = cluster["spec"]["backup"]["barmanObjectStore"]
        if store != api.cloudnative_postgres_object_store(namespace, "postgres") or store.get(
            "googleCredentials"
        ) != {"gkeEnvironment": True}:
            raise RuntimeError(f"cluster was not rendered through the GCS branch: {store}")
        annotations = cluster["spec"]["serviceAccountTemplate"]["metadata"]["annotations"]
        if annotations.get("iam.gke.io/gcp-service-account") != GCP_SERVICE_ACCOUNT:
            raise RuntimeError("cluster lacks the Workload Identity ServiceAccount annotation")
        policy = await api.networking.read_namespaced_network_policy(
            "postgres-backup-egress", namespace
        )
        ports = sorted(
            (port.protocol, port.port) for rule in policy.spec.egress for port in rule.ports
        )
        verify_kind._step(
            f"CNPG cluster LIVE in {namespace} via the GCS branch: "
            f"{store['destinationPath']}, gkeEnvironment=true, WI annotation, "
            f"backup-egress ports {ports}"
        )
        summary = await verify_kind._assert_database_restore_from_backup(
            api,
            namespace,
            suffix,
            kubeconfig=settings.kubernetes_kubeconfig,
            recovery_env=(emulator_env,),
            wait_seconds=wait_seconds,
        )
        prefix = f"rudder/{namespace}/postgres/postgres/"
        objects = await asyncio.to_thread(_list_objects, emulator_url, prefix)
        base = [name for name, _ in objects if "/base/" in name]
        wals = [name for name, _ in objects if "/wals/" in name]
        if not any(name.endswith("backup.info") for name in base) or not wals:
            raise RuntimeError(f"emulator bucket lacks base backup or WAL objects: {objects}")
        for name, size in objects[:6]:
            print(f"[verify-kind-gcs] object gs://{GCS_BUCKET}/{name} {size}B", flush=True)
        verify_kind._step(
            f"GCS-emulator backup + point-in-time recovery passed ({summary}); "
            f"{len(base)} base and {len(wals)} WAL objects in gs://{GCS_BUCKET}/{prefix}"
        )
        print("kind GCS-emulator backup/restore verification passed", flush=True)
    finally:
        try:
            await verify_kind._drain_namespace_workloads(api, namespace)
            await api.core.delete_namespace(
                namespace, body=client.V1DeleteOptions(propagation_policy="Background")
            )
            await verify_kind._wait_for_namespace_deletion(api, namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
        finally:
            await api.close()


if __name__ == "__main__":
    asyncio.run(main())

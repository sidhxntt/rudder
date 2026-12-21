"""End-to-end check that directly created services run on the Kind runtime.

No GitHub import is involved. The verifier creates a project and environment,
then, through the same service-layer calls the API uses, a Docker-image
service (``traefik/whoami``, ``build_config.managed_image``) and a Postgres
database template. It deploys both with ``run_deployment`` against the real
Kubernetes adapter and proves:

* the template becomes a private CloudNativePG cluster reachable as ``postgres``;
* the image service goes live behind a public Ingress at its system domain;
* the environment namespace has its ResourceQuota, LimitRange and default-deny
  NetworkPolicy, and only the public service is routed;
* a Pod in the namespace reaches both services by service name;
* a scale operation reconciles through the service's own release, without a
  build;
* with the local MinIO target configured, a backup of the template completes
  in place on its CloudNativePG cluster, without any new release;
* deleting the image service removes its Kubernetes objects.

The Docker node agent is passed as ``object()``: any use of it fails the run.
Every object lives in a fresh namespace named after a new environment ID, and
only that namespace is deleted at the end; other workloads on the cluster are
only read.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
import uuid
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from cryptography.fernet import Fernet
from kubernetes_asyncio import client
from kubernetes_asyncio.client import ApiException
from sqlmodel import Session, SQLModel, create_engine, select
from verify_kind import (
    DEFAULT_TIMEOUT_SECONDS,
    _assert_namespace_guardrails,
    _assert_network_policy_enforcer,
    _drain_namespace_workloads,
    _wait_for_namespace_deletion,
    timeout_hint,
    timeout_seconds,
)

from rudder_cp.config import Settings, get_settings
from rudder_cp.logs.store import BuildLogStore
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Environment,
    Instance,
    Node,
    NodeStatus,
    OperationKind,
    OperationStatus,
    Project,
    Service,
    ServiceOperation,
    User,
)
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi
from rudder_cp.runtime.models import dns_label
from rudder_cp.runtime.targets import runtime_settings_from
from rudder_cp.schemas.service import ServiceCreate
from rudder_cp.services import data_operations, operation_dispatch, variables
from rudder_cp.services import operations as operation_ops
from rudder_cp.services import services as service_ops
from rudder_cp.services.deploy import run_deployment
from rudder_cp.services.imports import provision_database_template
from rudder_cp.services.kubernetes_namespace import environment_namespace
from rudder_cp.services.kubernetes_releases import kubernetes_release_refusal

COMMAND = "make verify-kind-standalone"
WHOAMI_IMAGE = "traefik/whoami:v1.10.1"
# Alpine Postgres ships both pg_isready and a BusyBox wget, so one probe Pod
# can check the database and the HTTP service by their plain names.
PROBE_IMAGE = "postgres:16-alpine"


async def main() -> None:
    seconds = timeout_seconds()
    # Template credentials are encrypted at rest. This run uses a throwaway
    # SQLite catalogue, so a throwaway key is all it needs.
    os.environ["RUDDER_SECRET_KEYS"] = Fernet.generate_key().decode()
    get_settings.cache_clear()
    with tempfile.TemporaryDirectory(prefix="rudder-kind-standalone-") as temporary_directory:
        try:
            await _verify(Path(temporary_directory), seconds)
        except Exception as exc:
            hint = timeout_hint(exc, seconds, command=COMMAND)
            if hint is None:
                raise
            raise RuntimeError(f"{exc}\n{hint}") from exc


class Standalone:
    def __init__(
        self,
        *,
        environment_id: uuid.UUID,
        environment_name: str,
        owner_id: uuid.UUID,
        whoami_id: uuid.UUID,
        postgres_id: uuid.UUID,
        namespace: str,
        host: str,
    ) -> None:
        self.environment_id = environment_id
        self.environment_name = environment_name
        self.owner_id = owner_id
        self.whoami_id = whoami_id
        self.postgres_id = postgres_id
        self.namespace = namespace
        self.host = host


async def create_standalone_services(engine, settings: Settings, suffix: str) -> Standalone:
    """Persist a project with a Docker-image service and a Postgres template.

    Uses the service-layer functions behind ``POST /projects``-created rows,
    ``POST /environments/{id}/services`` and
    ``POST /environments/{id}/database-templates/postgres``. No GitHub import
    row exists anywhere in this catalogue.
    """
    environment_name = f"standalone-{suffix}"
    with Session(engine) as session:
        user = User(email=f"kind-standalone-{suffix}@example.test", password_hash="not-used")
        session.add(user)
        session.commit()
        project = Project(name=f"kind-standalone-{suffix}", owner_id=user.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name=environment_name)
        anchor = Node(
            hostname=f"kind-standalone-anchor-{suffix}",
            ip_address="127.0.0.1",
            status=NodeStatus.HEALTHY,
            cpu_total=4,
            memory_total_mb=8192,
        )
        session.add_all([environment, anchor])
        session.commit()
        environment_id = environment.id
        owner_id = user.id
        whoami = await service_ops.create_service(
            session,
            environment_id,
            ServiceCreate(
                name="whoami",
                container_port=80,
                build_config={"managed_image": WHOAMI_IMAGE},
            ),
            owner_id=owner_id,
        )
        postgres = provision_database_template(session, environment_id, "postgres")
        # The app consumes the template the way a user would wire it.
        await variables.set_variable(
            session, whoami.id, "DATABASE_URL", "${{postgres.DATABASE_URL}}"
        )
        return Standalone(
            environment_id=environment_id,
            environment_name=environment_name,
            owner_id=owner_id,
            whoami_id=whoami.id,
            postgres_id=postgres.id,
            namespace=dns_label(environment_namespace(settings, environment_id)),
            host=f"whoami.{environment_name}.{get_settings().base_domain}",
        )


def queue_deploy(engine, settings: Settings, service_id: uuid.UUID) -> uuid.UUID:
    """What ``POST /services/{id}/deploy`` does on the Kubernetes runtime."""
    with Session(engine) as session:
        service = session.get(Service, service_id)
        if service is None:
            raise RuntimeError(f"service {service_id} disappeared")
        refusal = kubernetes_release_refusal(session, service, settings)
        if refusal is not None:
            raise RuntimeError(f"deploy refused ({refusal.code}): {refusal.message}")
        deployment = Deployment(service_id=service_id, status=DeploymentStatus.QUEUED)
        session.add(deployment)
        session.commit()
        return deployment.id


async def run(engine, settings: Settings, store: BuildLogStore, deployment_id: uuid.UUID):
    with Session(engine) as session:
        outcome = await run_deployment(
            deployment_id,
            session=session,
            engine=engine,
            agent=object(),  # The Kubernetes path never contacts a Docker agent.
            store=store,
            settings=settings,
            builder=_builder_must_not_run,
        )
    if outcome.status is not DeploymentStatus.LIVE:
        log = store.path_for(deployment_id)
        tail = log.read_text()[-2000:] if log.exists() else ""
        raise RuntimeError(f"{outcome.detail or 'deployment did not go live'}\n{tail}")
    return outcome


async def _builder_must_not_run(*_args, **_kwargs):
    raise AssertionError("a managed image or a recorded release must never be rebuilt")


def _step(message: str) -> None:
    print(f"[verify-kind-standalone] ok: {message}", flush=True)


def verifier_settings(temp_dir: Path, readiness_timeout_seconds: int) -> Settings:
    """Settings for a host-side run; every file the run writes stays in temp_dir."""
    return Settings(
        runtime="kubernetes",
        kubernetes_kubeconfig=os.environ.get("RUDDER_KUBERNETES_KUBECONFIG", ""),
        kubernetes_local_domain="localhost",
        kubernetes_postgres_operator="cloudnativepg",
        kubernetes_readiness_timeout_seconds=readiness_timeout_seconds,
        build_log_dir=str(temp_dir / "logs"),
        # Service deletion re-renders the (unused here) Traefik file provider;
        # keep it in the run's scratch directory, not the container path.
        traefik_dynamic_dir=str(temp_dir / "traefik"),
        secret_keys="",
    )


async def _verify(temp_dir: Path, readiness_timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS):
    suffix = uuid.uuid4().hex[:8]
    settings = verifier_settings(temp_dir, readiness_timeout_seconds)
    engine = create_engine(f"sqlite:///{temp_dir / 'metadata.db'}")
    SQLModel.metadata.create_all(engine)
    created = await create_standalone_services(engine, settings, suffix)
    namespace = created.namespace
    api = await AsyncKubernetesApi.from_kubeconfig(
        runtime_settings_from(settings), kubeconfig_path=settings.kubernetes_kubeconfig
    )
    store = BuildLogStore(settings.build_log_dir)
    try:
        await _assert_network_policy_enforcer(api)
        _step("Calico calico-node is ready (NetworkPolicy is enforced)")
        _step(
            f"created project kind-standalone-{suffix}: whoami ({WHOAMI_IMAGE}) and a "
            "postgres template, no GitHub import"
        )

        postgres_deploy = queue_deploy(engine, settings, created.postgres_id)
        postgres = await run(engine, settings, store, postgres_deploy)
        await _assert_postgres_is_private_cnpg(api, namespace)
        _step(
            f"postgres template LIVE ({postgres.deployment_id}) as CloudNativePG "
            f"cluster 'postgres' in {namespace}"
        )

        whoami_deploy = queue_deploy(engine, settings, created.whoami_id)
        whoami = await run(engine, settings, store, whoami_deploy)
        _assert_instances(engine, whoami.deployment_id, {"whoami"})
        _step(f"whoami LIVE ({whoami.deployment_id}) in {namespace}")

        body = await _wait_for_ingress(created.host)
        _step(f"public ingress http://{created.host} returned 200 via 127.0.0.1:80 ({body})")

        await _assert_only_whoami_is_routed(api, namespace, created.host)
        _step("only whoami has Ingress routes; postgres has none")
        await _assert_namespace_guardrails(
            api,
            namespace,
            api_server_cidr=settings.kubernetes_api_server_endpoint_cidr,
            api_server_port=settings.kubernetes_api_server_endpoint_port,
        )
        _step("ResourceQuota, LimitRange, default-deny NetworkPolicy, workload SA present")

        await _assert_service_name_dns(api, namespace, suffix)
        _step("a Pod in the namespace reached postgres:5432 and http://whoami/ by service name")

        scaled = await _scale_whoami(engine, settings, store, api, created)
        _step(f"scale operation reconciled through whoami's own release {scaled}: 2 ready")

        if settings.kubernetes_backup_configured:
            await _backup_postgres(engine, settings, store, created)
            _step("backup operation on the postgres template completed (CNPG Backup to MinIO)")
        else:
            _step("backup SKIPPED (no backup target configured)")

        await _delete_whoami(engine, settings, api, created)
        _step("deleting whoami removed its Deployments, Services and Ingresses; postgres kept")
        print(f"kind standalone verification passed: {namespace}", flush=True)
    finally:
        try:
            await _drain_namespace_workloads(api, namespace)
            await api.core.delete_namespace(
                namespace, body=client.V1DeleteOptions(propagation_policy="Background")
            )
            await _wait_for_namespace_deletion(api, namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
        finally:
            await api.close()
        SQLModel.metadata.drop_all(engine)
        engine.dispose()


def _assert_instances(engine, deployment_id: uuid.UUID, expected: set[str]) -> None:
    with Session(engine) as session:
        rows = session.exec(select(Instance).where(Instance.deployment_id == deployment_id)).all()
        observed = {row.compose_service for row in rows}
    if observed != expected:
        raise RuntimeError(f"release recorded {sorted(observed)}, expected {sorted(expected)}")


async def _assert_postgres_is_private_cnpg(api: AsyncKubernetesApi, namespace: str) -> None:
    cluster = await api.custom.get_namespaced_custom_object(
        group="postgresql.cnpg.io",
        version="v1",
        namespace=namespace,
        plural="clusters",
        name="postgres",
    )
    if (cluster.get("metadata", {}).get("labels") or {}).get("rudder.service") != "postgres":
        raise RuntimeError("CloudNativePG cluster is not labelled as the postgres member")
    service = await api.core.read_namespaced_service("postgres", namespace)
    if service.spec.selector != {"cnpg.io/cluster": "postgres", "cnpg.io/instanceRole": "primary"}:
        raise RuntimeError("the postgres Service does not select the CloudNativePG primary")


async def _wait_for_ingress(host: str) -> str:
    deadline = time.monotonic() + 120
    last = ""
    while time.monotonic() < deadline:
        try:
            status, body = await asyncio.to_thread(_request, host)
            if status == 200 and "Hostname:" in body:
                return body.splitlines()[0]
            last = f"status {status}"
        except (URLError, TimeoutError, OSError) as exc:
            last = str(exc)
        await asyncio.sleep(2)
    raise RuntimeError(f"public ingress did not route {host} through 127.0.0.1:80 ({last})")


def _request(host: str) -> tuple[int, str]:
    request = Request("http://127.0.0.1/", headers={"Host": host})
    with urlopen(request, timeout=3) as response:
        return response.status, response.read(4096).decode("utf-8", "replace")


async def _assert_only_whoami_is_routed(api: AsyncKubernetesApi, namespace: str, host: str):
    ingresses = await api.networking.list_namespaced_ingress(namespace)
    hosts: set[str] = set()
    for ingress in ingresses.items or []:
        for rule in ingress.spec.rules or []:
            hosts.add(rule.host or "")
            for path in getattr(rule.http, "paths", None) or []:
                backend = getattr(path.backend.service, "name", "") or ""
                if not backend.startswith("whoami-"):
                    raise RuntimeError(f"unexpected ingress backend {rule.host} -> {backend}")
    if host not in hosts:
        raise RuntimeError(f"whoami route is missing; observed hosts {sorted(hosts)}")


async def _assert_service_name_dns(api: AsyncKubernetesApi, namespace: str, suffix: str):
    """Run one bounded, token-less Pod that uses the plain service names."""
    name = dns_label(f"rudder-name-probe-{suffix}")
    command = (
        "nslookup postgres; pg_isready -h postgres -p 5432 -t 10 || exit 2; "
        "wget -q -T 10 -O - http://whoami/ | grep Hostname || exit 3"
    )
    probe = client.V1Pod(
        metadata=client.V1ObjectMeta(name=name, labels={"rudder.verifier": "service-names"}),
        spec=client.V1PodSpec(
            restart_policy="Never",
            active_deadline_seconds=240,
            automount_service_account_token=False,
            containers=[
                client.V1Container(
                    name="probe",
                    image=PROBE_IMAGE,
                    image_pull_policy="IfNotPresent",
                    command=["sh", "-c", command],
                    resources=client.V1ResourceRequirements(
                        requests={"cpu": "10m", "memory": "16Mi"},
                        limits={"cpu": "100m", "memory": "64Mi"},
                    ),
                )
            ],
        ),
    )
    await api.core.create_namespaced_pod(namespace, probe)
    try:
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            pod = await api.core.read_namespaced_pod_status(name, namespace)
            phase = pod.status.phase or ""
            if phase == "Succeeded":
                print(
                    f"[verify-kind-standalone] dns: {namespace}/{name}: "
                    "pg_isready -h postgres -> accepting; wget http://whoami/ -> 200",
                    flush=True,
                )
                return
            if phase == "Failed":
                try:
                    output = await api.core.read_namespaced_pod_log(name, namespace)
                except ApiException:
                    output = "(no log)"
                raise RuntimeError(f"service-name probe failed in {namespace}:\n{output}")
            await asyncio.sleep(2)
        raise RuntimeError("service-name probe did not complete")
    finally:
        try:
            await api.core.delete_namespaced_pod(
                name, namespace, body=client.V1DeleteOptions(propagation_policy="Background")
            )
        except ApiException as exc:
            if exc.status != 404:
                raise


async def _scale_whoami(engine, settings, store, api: AsyncKubernetesApi, created: Standalone):
    from rudder_cp.schemas.operations import ScaleOperationRequest

    with Session(engine) as session:
        service = session.get(Service, created.whoami_id)
        requested = operation_ops.normalize_scale_request(
            session, service, ScaleOperationRequest(replicas=2)
        )
        operation = operation_ops.create_operation(
            session,
            service_id=created.whoami_id,
            kind=OperationKind.SCALE,
            requested=requested,
            idempotency_key=f"verify-scale-{created.whoami_id}",
            owner_id=created.owner_id,
        )
        operation_id = operation.id
        if operation_dispatch.fail_unreconcilable_operations(session, settings=settings):
            raise RuntimeError("the scale operation was judged unreconcilable")
        queued = operation_dispatch.queue_pending_operation_reconciliations(
            session, settings=settings
        )
    if len(queued) != 1:
        raise RuntimeError(f"expected one reconciliation release, got {queued}")
    outcome = await run(engine, settings, store, queued[0])
    workload = f"whoami-{str(outcome.deployment_id)[:8]}"
    deployment = await api.apps.read_namespaced_deployment_status(workload, created.namespace)
    if (deployment.status.ready_replicas or 0) < 2:
        raise RuntimeError(f"{workload} has {deployment.status.ready_replicas} ready replicas")
    with Session(engine) as session:
        operation = session.get(ServiceOperation, operation_id)
        if operation is None or operation.status is not OperationStatus.HEALTHY:
            raise RuntimeError(f"scale operation ended {getattr(operation, 'status', None)}")
    if await asyncio.to_thread(lambda: _request(created.host)[0]) != 200:
        raise RuntimeError("the public route stopped answering after the scale release")
    return workload


async def _backup_postgres(engine, settings, store, created: Standalone) -> None:
    from rudder_cp.schemas.operations import BackupRequest

    with Session(engine) as session:
        operation = operation_ops.create_operation(
            session,
            service_id=created.postgres_id,
            kind=OperationKind.BACKUP,
            requested=BackupRequest(retention_days=7).model_dump(mode="json"),
            idempotency_key=f"verify-backup-{created.postgres_id}",
            database_only=True,
            owner_id=created.owner_id,
        )
        operation_id = operation.id
        deployments_before = len(session.exec(select(Deployment)).all())
        reconciled = await data_operations.reconcile_pending_data_operations(
            session, engine=engine, settings=settings
        )
        queued = operation_dispatch.queue_pending_operation_reconciliations(
            session, settings=settings
        )
        deployments_after = len(session.exec(select(Deployment)).all())
    if reconciled != 1 or queued or deployments_after != deployments_before:
        raise RuntimeError(
            "a backup must be reconciled in place without a release: "
            f"reconciled={reconciled}, queued={queued}, "
            f"deployments {deployments_before} -> {deployments_after}"
        )
    with Session(engine) as session:
        operation = session.get(ServiceOperation, operation_id)
        if operation is None or operation.status is not OperationStatus.HEALTHY:
            raise RuntimeError(
                f"backup operation ended {getattr(operation, 'status', None)}: "
                f"{getattr(operation, 'error_message', None)}"
            )


async def _delete_whoami(engine, settings, api: AsyncKubernetesApi, created: Standalone):
    with Session(engine) as session:
        await service_ops.delete_service(
            session,
            created.whoami_id,
            agent=object(),  # type: ignore[arg-type]
            settings=settings,
            owner_id=created.owner_id,
        )
    selector = "rudder.service=whoami"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        deployments = await api.apps.list_namespaced_deployment(
            created.namespace, label_selector=selector
        )
        services = await api.core.list_namespaced_service(
            created.namespace, label_selector=selector
        )
        ingresses = await api.networking.list_namespaced_ingress(
            created.namespace, label_selector=selector
        )
        if not (deployments.items or services.items or ingresses.items):
            break
        await asyncio.sleep(2)
    else:
        raise RuntimeError("whoami objects were still present after deleting the service")
    await api.custom.get_namespaced_custom_object(
        group="postgresql.cnpg.io",
        version="v1",
        namespace=created.namespace,
        plural="clusters",
        name="postgres",
    )


if __name__ == "__main__":
    asyncio.run(main())

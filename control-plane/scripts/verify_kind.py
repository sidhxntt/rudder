"""End-to-end check for the Phase 3 local Kubernetes runtime.

This deliberately enters through ``run_deployment`` with the same persisted
project/environment/GitHub-import graph used by the product.  The good release
uses a recorded immutable nginx image so the acceptance check never needs a
GitHub checkout or a network build; unit tests cover the BuildKit call itself.
The broken candidate proves readiness-gated promotion preserves the old route.
With the local MinIO target configured, a restore drill also recovers a scratch
CloudNativePG cluster from that backup to a point in time; Rudder itself has no
restore API yet, so the drill drives CNPG directly.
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

from kubernetes_asyncio import client
from kubernetes_asyncio.client import ApiException
from sqlmodel import Session, SQLModel, create_engine, select

from rudder_cp.config import Settings
from rudder_cp.logs.store import BuildLogStore
from rudder_cp.models import (
    Deployment,
    DeploymentStatus,
    Domain,
    Environment,
    GitHubImport,
    GitHubImportService,
    Instance,
    Node,
    NodeStatus,
    OperationKind,
    OperationStatus,
    Project,
    Service,
    ServiceManagedCapabilities,
    ServiceOperation,
    ServiceOperationsState,
    User,
    Volume,
)
from rudder_cp.runtime.kubernetes import AsyncKubernetesApi, CloudNativePostgresBackupSpec
from rudder_cp.runtime.models import dns_label
from rudder_cp.runtime.targets import runtime_settings_from
from rudder_cp.services.deploy import run_deployment
from rudder_cp.services.operation_dispatch import reconcile_pending_rollbacks

# How long a Kubernetes workload, the CloudNativePG cluster, or a CNPG backup
# may take to become ready. On a loaded laptop the CNPG operator can lose its
# leader lease and stall for minutes before the cluster turns healthy, so the
# default is generous and the value can be raised without editing this file.
TIMEOUT_ENV = "RUDDER_VERIFY_KIND_TIMEOUT_SECONDS"
DEFAULT_TIMEOUT_SECONDS = 300

# Failure messages that mean "a readiness wait ran out", as opposed to a
# wrong rendered object or a denied request.
_TIMEOUT_MARKERS = (
    "did not become ready",
    "did not complete",
    "did not reach",
    "timed out",
)


def timeout_seconds(environ: dict[str, str] | None = None) -> int:
    """The readiness timeout, from ``RUDDER_VERIFY_KIND_TIMEOUT_SECONDS``."""
    raw = (os.environ if environ is None else environ).get(TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(
            f"{TIMEOUT_ENV} must be a whole number of seconds, got {raw!r}."
        ) from None
    if value < 30:
        raise SystemExit(f"{TIMEOUT_ENV} must be at least 30 seconds, got {value}.")
    return value


def timeout_hint(
    exc: BaseException, seconds: int, *, command: str = "make verify-kind"
) -> str | None:
    """Explain a readiness timeout, or None when ``exc`` is some other failure."""
    message = str(exc).lower()
    if not isinstance(exc, TimeoutError) and not any(
        marker in message for marker in _TIMEOUT_MARKERS
    ):
        return None
    return (
        f"A readiness wait gave up after {seconds} s. This can be host load rather "
        "than a Rudder bug: on a busy laptop the CloudNativePG operator can lose its "
        "leader lease and the cluster becomes healthy minutes later (check with "
        "`kubectl get clusters.postgresql.cnpg.io -A`). Free up CPU and memory, or "
        f"raise the limit and rerun, for example: {TIMEOUT_ENV}=600 {command}"
    )


async def main() -> None:
    suffix = uuid.uuid4().hex[:8]
    seconds = timeout_seconds()
    with tempfile.TemporaryDirectory(prefix="rudder-kind-e2e-") as temporary_directory:
        try:
            await _verify_imported_release(Path(temporary_directory), suffix, seconds)
        except Exception as exc:
            hint = timeout_hint(exc, seconds)
            if hint is None:
                raise
            raise RuntimeError(f"{exc}\n{hint}") from exc


async def _verify_imported_release(
    temp_dir: Path, suffix: str, readiness_timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
) -> None:
    settings = Settings(
        runtime="kubernetes",
        kubernetes_kubeconfig=os.environ.get("RUDDER_KUBERNETES_KUBECONFIG", ""),
        kubernetes_local_domain="localhost",
        kubernetes_readiness_timeout_seconds=readiness_timeout_seconds,
        build_log_dir=str(temp_dir / "logs"),
        secret_keys="",
    )
    engine = create_engine(f"sqlite:///{temp_dir / 'metadata.db'}")
    SQLModel.metadata.create_all(engine)
    release = _create_imported_release(engine, suffix)
    namespace = release.namespace
    deployment_id = release.deployment_id
    host = release.host
    # The same translation the control plane uses, so the restore drill sees
    # exactly the object store and backup-egress rules Rudder rendered.
    api_settings = runtime_settings_from(settings)
    api = await AsyncKubernetesApi.from_kubeconfig(
        api_settings,
        kubeconfig_path=settings.kubernetes_kubeconfig,
    )
    try:
        await _assert_network_policy_enforcer(api)
        _step("Calico calico-node is ready (NetworkPolicy is enforced)")
        store = BuildLogStore(settings.build_log_dir)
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
            raise RuntimeError(outcome.detail or "imported Kubernetes release did not go live")
        with Session(engine) as session:
            instances = list(
                session.exec(
                    select(Instance).where(Instance.deployment_id == deployment_id)
                ).all()
            )
            if {instance.compose_service for instance in instances} != {
                "web",
                "worker",
                "postgres",
                "redis",
            }:
                raise RuntimeError("imported Kubernetes release did not record every workload")
        _step(f"release LIVE in {namespace}: web, worker, postgres, redis ready")
        await _wait_for_ingress(host)
        _step(f"public ingress http://{host} returned 200 via 127.0.0.1:80")
        await _assert_private_services_have_no_ingress(api, namespace)
        _step("only the web workload has Ingress routes")
        await _assert_namespace_guardrails(
            api,
            namespace,
            api_server_cidr=settings.kubernetes_api_server_endpoint_cidr,
            api_server_port=settings.kubernetes_api_server_endpoint_port,
        )
        _step("ResourceQuota, LimitRange, default-deny NetworkPolicy, workload SA present")
        await _assert_workload_identity_has_no_rbac_grants(api, namespace)
        _step("workload ServiceAccount has no RBAC grants")
        await _assert_quota_rejects_excess_workload(api, namespace, suffix)
        _step("ResourceQuota rejected an over-limit Pod")
        await _assert_cross_namespace_traffic_is_denied(api, namespace, suffix)
        _step("cross-namespace request to the web Service was denied")
        app_controls_deployment_id = await _assert_app_workload_controls(
            engine, settings, store, api, release
        )
        _step("app replica/resource/placement/observability controls applied")
        await _assert_autoscaling_and_jobs(engine, settings, store, api, release)
        _step("HPA, CronJob and one-off Job controls applied")
        await _assert_managed_postgres_controls(engine, settings, store, api, release)
        _step(
            "CNPG read replica and storage expansion applied"
            + (
                "; physical backup completed"
                if settings.kubernetes_backup_configured
                else "; backup SKIPPED (no backup target configured)"
            )
        )
        if settings.kubernetes_s3_backup_configured:
            summary = await _assert_database_restore_from_backup(
                api,
                namespace,
                suffix,
                kubeconfig=settings.kubernetes_kubeconfig,
                wait_seconds=readiness_timeout_seconds,
            )
            _step(
                "CNPG point-in-time recovery from the MinIO backup restored the marker "
                f"rows into a scratch cluster ({summary}); scratch cluster cleaned up"
            )
        else:
            _step("database restore drill SKIPPED (no S3-compatible backup target configured)")
        await _assert_immutable_kubernetes_restore(
            engine,
            settings,
            api,
            release,
            target_deployment_id=app_controls_deployment_id,
        )
        _step("immutable rollback re-pointed the stable Ingress without a rebuild")
        await _assert_failed_candidate_preserves_live_route(
            engine, settings, store, api, namespace, host, release.service_id
        )
        _step("broken candidate FAILED, live URL still 200, candidate cleaned up")
        print(f"kind end-to-end verification passed: http://{host}")
    finally:
        try:
            await _drain_namespace_workloads(api, namespace)
            await api.core.delete_namespace(
                namespace,
                body=client.V1DeleteOptions(propagation_policy="Background"),
            )
            await _wait_for_namespace_deletion(api, namespace)
        except ApiException as exc:
            # A failure before the first apply leaves no namespace; do not
            # replace the real verification error with a cleanup 404.
            if exc.status != 404:
                raise
        finally:
            await api.close()
        SQLModel.metadata.drop_all(engine)
        engine.dispose()


class ImportedRelease:
    def __init__(
        self,
        namespace: str,
        host: str,
        deployment_id: uuid.UUID,
        service_id: uuid.UUID,
        postgres_service_id: uuid.UUID,
    ):
        self.namespace = namespace
        self.host = host
        self.deployment_id = deployment_id
        self.service_id = service_id
        self.postgres_service_id = postgres_service_id


def _create_imported_release(engine, suffix: str) -> ImportedRelease:
    """Persist a real GitHub import topology without external GitHub state."""
    with Session(engine) as session:
        user = User(email=f"kind-{suffix}@example.test", password_hash="not-used")
        session.add(user)
        session.commit()
        project = Project(name=f"kind-e2e-{suffix}", owner_id=user.id)
        session.add(project)
        session.commit()
        environment = Environment(project_id=project.id, name="production", is_production=True)
        anchor = Node(
            hostname=f"kind-anchor-{suffix}",
            ip_address="127.0.0.1",
            status=NodeStatus.HEALTHY,
            cpu_total=4,
            memory_total_mb=8192,
        )
        session.add_all([environment, anchor])
        session.commit()
        web = Service(
            environment_id=environment.id,
            name="web",
            source_repo="local/kind-e2e",
            container_port=80,
            build_config={"compose_service": "web"},
        )
        worker = Service(
            environment_id=environment.id,
            name="worker",
            container_port=0,
            build_config={"compose_service": "worker"},
        )
        postgres = Service(
            environment_id=environment.id,
            name="postgres",
            container_port=5432,
            build_config={"compose_service": "postgres"},
        )
        redis = Service(
            environment_id=environment.id,
            name="redis",
            container_port=6379,
            build_config={"compose_service": "redis"},
        )
        session.add_all([web, worker, postgres, redis])
        session.commit()
        session.add(
            Domain(
                hostname="web.production.localhost",
                environment_id=environment.id,
                service_id=web.id,
                is_system=True,
            )
        )
        session.commit()
        session.add_all(
            [
                Volume(service_id=postgres.id, mount_path="/var/lib/postgresql/data"),
                Volume(service_id=redis.id, mount_path="/data"),
            ]
        )
        imported = GitHubImport(
            installation_id=0,
            repository="local/kind-e2e",
            branch="main",
            compose_source="generated",
            compose_project_name=f"rudder-kind-e2e-{suffix}",
            compose_manifest=(
                "services:\n"
                "  web:\n    image: nginx:1.27-alpine\n    expose: ['80']\n"
                "  worker:\n    image: busybox:1.36\n"
                "    command: ['/bin/sh', '-c', 'while true; do sleep 3600; done']\n"
                "  postgres:\n    image: postgres:16-alpine\n    expose: ['5432']\n"
                "    environment:\n      POSTGRES_PASSWORD: rudder\n"
                "  redis:\n    image: redis:7-alpine\n    expose: ['6379']\n"
            ),
            project_id=project.id,
            app_service_id=web.id,
            postgres_service_id=postgres.id,
            redis_service_id=redis.id,
        )
        session.add(imported)
        session.commit()
        session.add_all(
            [
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=web.id,
                    compose_service="web",
                    role="web",
                    is_public=True,
                ),
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=worker.id,
                    compose_service="worker",
                    role="worker",
                ),
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=postgres.id,
                    compose_service="postgres",
                    role="database",
                ),
                GitHubImportService(
                    github_import_id=imported.id,
                    service_id=redis.id,
                    compose_service="redis",
                    role="cache",
                ),
            ]
        )
        session.add(
            ServiceManagedCapabilities(
                service_id=postgres.id,
                database_engine="postgres",
                data_role="primary",
                source="catalog",
            )
        )
        deployment = Deployment(
            service_id=web.id,
            image_tag="nginx:1.27-alpine",
            commit_sha="kind-e2e",
            status=DeploymentStatus.QUEUED,
        )
        session.add(deployment)
        session.commit()
        namespace = dns_label(f"rudder-{environment.id.hex[:12]}")
        return ImportedRelease(
            namespace,
            "web.production.localhost",
            deployment.id,
            web.id,
            postgres.id,
        )


def _step(message: str) -> None:
    print(f"[verify-kind] ok: {message}", flush=True)


async def _builder_must_not_run(*_args, **_kwargs):
    raise AssertionError("the recorded immutable image must bypass the builder")


async def _wait_for_ingress(host: str) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            if await asyncio.to_thread(_request_status, host) == 200:
                return
        except (URLError, TimeoutError):
            pass
        await asyncio.sleep(2)
    raise RuntimeError(f"public ingress did not route {host} through 127.0.0.1:80")


async def _assert_private_services_have_no_ingress(api: AsyncKubernetesApi, namespace: str) -> None:
    """Only the public web workload may be routed.

    Besides the stable environment host, each web release also receives a
    release-qualified permanent deployment host (``d-<release>.<domain>``).
    Both must target a ``web`` backend; no private service may be exposed.
    """
    ingresses = await api.networking.list_namespaced_ingress(namespace)
    hosts: set[str] = set()
    private_routes: list[str] = []
    for ingress in ingresses.items or []:
        for rule in ingress.spec.rules or []:
            if rule.host:
                hosts.add(rule.host)
            for path in getattr(rule.http, "paths", None) or []:
                backend = getattr(path.backend.service, "name", "") or ""
                if backend != "web" and not backend.startswith("web-"):
                    private_routes.append(f"{rule.host} -> {backend}")
    if private_routes:
        raise RuntimeError(
            f"private services unexpectedly received ingress routes: {sorted(private_routes)}"
        )
    if "web.production.localhost" not in hosts:
        raise RuntimeError(f"public web route is missing; observed hosts: {sorted(hosts)}")


async def _assert_network_policy_enforcer(api: AsyncKubernetesApi) -> None:
    """Refuse a Kind cluster that can only store, not enforce, policies.

    ``infra/kind/bootstrap.sh`` applies the upstream ``calico.yaml`` manifest,
    which runs ``calico-node`` in ``kube-system``. A Tigera-operator install
    uses ``calico-system`` instead; accept either layout.
    """

    daemonset = None
    for calico_namespace in ("kube-system", "calico-system"):
        try:
            daemonset = await api.apps.read_namespaced_daemon_set("calico-node", calico_namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise
            continue
        break
    if daemonset is None:
        raise RuntimeError(
            "Kind NetworkPolicy enforcement is unavailable: Calico calico-node is not installed"
        )
    status = daemonset.status
    desired = status.desired_number_scheduled or 0
    ready = status.number_ready or 0
    if not desired or ready != desired:
        raise RuntimeError(
            "Kind NetworkPolicy enforcement is unavailable: Calico calico-node is not ready"
        )


async def _assert_namespace_guardrails(
    api: AsyncKubernetesApi,
    namespace: str,
    *,
    api_server_cidr: str = "",
    api_server_port: int = 443,
) -> None:
    """Prove the deployed environment has the intended resource and network boundary."""
    namespace_object = await api.core.read_namespace(namespace)
    labels = namespace_object.metadata.labels or {}
    environment_label = labels.get("rudder.environment")
    if not environment_label:
        raise RuntimeError("Rudder environment namespace is missing its isolation label")

    quota = await api.core.read_namespaced_resource_quota("rudder-quota", namespace)
    if quota.spec.hard != {"requests.cpu": "4", "requests.memory": "8Gi", "pods": "30"}:
        raise RuntimeError("Rudder environment ResourceQuota does not enforce the expected limits")

    limit_range = await api.core.read_namespaced_limit_range("rudder-default-limits", namespace)
    limits = limit_range.spec.limits or []
    if len(limits) != 1 or limits[0].type != "Container":
        raise RuntimeError("Rudder environment LimitRange is missing the container default")
    if limits[0].default != {"cpu": "500m", "memory": "512Mi"} or (
        limits[0].default_request != {"cpu": "250m", "memory": "256Mi"}
    ):
        raise RuntimeError("Rudder environment LimitRange defaults are incorrect")

    policy = await api.networking.read_namespaced_network_policy(
        "rudder-private-network", namespace
    )
    spec = policy.spec
    if set(spec.policy_types or []) != {"Ingress", "Egress"}:
        raise RuntimeError("Rudder environment NetworkPolicy does not guard ingress and egress")
    if (spec.pod_selector.match_labels or {}) != {}:
        raise RuntimeError("Rudder environment NetworkPolicy does not select every workload")

    def namespace_labels(peers) -> set[tuple[tuple[str, str], ...]]:
        observed: set[tuple[tuple[str, str], ...]] = set()
        for peer in peers:
            if peer.ip_block is not None:
                raise RuntimeError(
                    "Rudder environment NetworkPolicy permits unrestricted IP traffic"
                )
            selector = peer.namespace_selector
            if selector is not None:
                observed.add(tuple(sorted((selector.match_labels or {}).items())))
        return observed

    ingress_peers = [peer for rule in spec.ingress or [] for peer in rule._from or []]
    egress_peers: list[object] = []
    for rule in spec.egress or []:
        peers = rule.to or []
        # The only permitted IP peer is the single private API-server endpoint
        # CloudNativePG needs (RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR): one
        # host, no exceptions, on exactly one TCP port.
        if (
            api_server_cidr
            and api_server_cidr.endswith("/32")
            and len(peers) == 1
            and getattr(peers[0], "ip_block", None) is not None
            and peers[0].ip_block.cidr == api_server_cidr
            and not peers[0].ip_block._except
            and [(port.protocol, port.port) for port in rule.ports or []]
            == [("TCP", api_server_port)]
        ):
            continue
        egress_peers.extend(peers)
    own_namespace = (("rudder.environment", environment_label),)
    ingress_controller = (("kubernetes.io/metadata.name", "ingress-nginx"),)
    kube_system = (("kubernetes.io/metadata.name", "kube-system"),)
    if not {own_namespace, ingress_controller} <= namespace_labels(ingress_peers):
        raise RuntimeError("Rudder environment NetworkPolicy lacks required private ingress peers")
    if not {own_namespace, kube_system} <= namespace_labels(egress_peers):
        raise RuntimeError("Rudder environment NetworkPolicy lacks required private egress peers")

    workload_identity = await api.core.read_namespaced_service_account(
        "rudder-workload", namespace
    )
    if workload_identity.automount_service_account_token is not False:
        raise RuntimeError(
            "Rudder environment workload ServiceAccount must disable token automount"
        )
    pods = await api.core.list_namespaced_pod(namespace)
    for pod in pods.items or []:
        labels = pod.metadata.labels or {}
        if "rudder.workload" not in labels:
            continue
        if pod.spec.service_account_name != "rudder-workload":
            raise RuntimeError(
                "Rudder workload Pod is not assigned the environment ServiceAccount"
            )
        if pod.spec.automount_service_account_token is not False:
            raise RuntimeError("Rudder workload Pod permits ServiceAccount token automount")


async def _assert_workload_identity_has_no_rbac_grants(
    api: AsyncKubernetesApi, namespace: str
) -> None:
    """Ensure the customer identity cannot use the Kubernetes API.

    ``automountServiceAccountToken: false`` is defense in depth, not an RBAC
    boundary on its own. Check both namespace and cluster bindings so a future
    platform manifest cannot accidentally grant ``rudder-workload`` access.
    """

    def has_workload_subject(binding: object) -> bool:
        for subject in getattr(binding, "subjects", None) or []:
            if (
                getattr(subject, "kind", None) == "ServiceAccount"
                and getattr(subject, "name", None) == "rudder-workload"
                and getattr(subject, "namespace", None) in {None, "", namespace}
            ):
                return True
        return False

    role_bindings = await api.rbac.list_namespaced_role_binding(namespace)
    if any(has_workload_subject(binding) for binding in role_bindings.items or []):
        raise RuntimeError("Rudder workload ServiceAccount has an unexpected RoleBinding")
    cluster_bindings = await api.rbac.list_cluster_role_binding()
    if any(has_workload_subject(binding) for binding in cluster_bindings.items or []):
        raise RuntimeError("Rudder workload ServiceAccount has an unexpected ClusterRoleBinding")


async def _assert_quota_rejects_excess_workload(
    api: AsyncKubernetesApi, namespace: str, suffix: str
) -> None:
    """Exercise ResourceQuota admission rather than merely reading its spec.

    The API server must reject this Pod before it can schedule: its explicit
    five-core request is above the environment's four-core hard quota.  The
    probe is deleted if a misconfigured admission stack ever accepts it.
    """

    name = dns_label(f"rudder-quota-probe-{suffix}")
    probe = client.V1Pod(
        metadata=client.V1ObjectMeta(name=name, labels={"rudder.verifier": "quota"}),
        spec=client.V1PodSpec(
            restart_policy="Never",
            containers=[
                client.V1Container(
                    name="quota-probe",
                    image="registry.k8s.io/pause:3.10",
                    resources=client.V1ResourceRequirements(
                        requests={"cpu": "5", "memory": "256Mi"},
                        limits={"cpu": "5", "memory": "256Mi"},
                    ),
                )
            ],
        ),
    )
    try:
        await api.core.create_namespaced_pod(namespace, probe)
    except ApiException as exc:
        if exc.status != 403 or "exceeded quota" not in (exc.body or "").lower():
            raise RuntimeError(f"ResourceQuota rejected probe unexpectedly: {exc}") from exc
        return
    try:
        raise RuntimeError("Rudder environment ResourceQuota accepted an over-limit Pod")
    finally:
        await api.core.delete_namespaced_pod(
            name, namespace, body=client.V1DeleteOptions(propagation_policy="Background")
        )


async def _assert_cross_namespace_traffic_is_denied(
    api: AsyncKubernetesApi, namespace: str, suffix: str
) -> None:
    """Prove a foreign namespace cannot reach the private web Service.

    The target is the live web release's Service ClusterIP, not a DNS name, so
    a resolution failure cannot masquerade as a policy denial. A positive
    control from inside the environment must reach the same URL first; only
    then does a failed request from a foreign namespace prove the policy.
    The source namespace and probe Pods are verifier-owned and always removed.
    """

    probe_namespace = dns_label(f"rudder-isolation-probe-{suffix}")
    probe_name = "cross-namespace-probe"
    control_name = dns_label(f"rudder-network-control-{suffix}")
    try:
        await api.core.create_namespace(
            client.V1Namespace(
                metadata=client.V1ObjectMeta(
                    name=probe_namespace,
                    labels={"rudder.verifier": "network-isolation"},
                )
            )
        )
        # Workload names (and their Services) are release-qualified, e.g.
        # ``web-1a2b3c4d``; ``rudder.service`` is the stable member label.
        web_pods = await api.core.list_namespaced_pod(
            namespace, label_selector="rudder.service=web"
        )
        web_pod = next(
            (
                pod
                for pod in web_pods.items or []
                if (pod.status.phase or "") == "Running"
                and (pod.spec.containers or [])
                and (pod.metadata.labels or {}).get("rudder.workload")
            ),
            None,
        )
        if web_pod is None:
            raise RuntimeError("could not find a Running web Pod for network isolation probe")
        image = web_pod.spec.containers[0].image
        service = await api.core.read_namespaced_service(
            web_pod.metadata.labels["rudder.workload"], namespace
        )
        cluster_ip = service.spec.cluster_ip
        port = (service.spec.ports or [None])[0]
        if not cluster_ip or cluster_ip == "None" or port is None:
            raise RuntimeError("web Service has no ClusterIP for network isolation probe")
        target = f"http://{cluster_ip}:{port.port}/"

        # Exit codes: 0 = request succeeded, 1 = request failed.
        command = f"wget -q -T 5 -O /dev/null {target} && exit 0 || exit 1"
        control = await _run_probe_pod(api, namespace, control_name, image, command)
        if control != ("Succeeded", 0):
            raise RuntimeError(
                "same-namespace control probe could not reach the web Service "
                f"{target} (phase={control[0]}, exit_code={control[1]})"
            )
        denied = await _run_probe_pod(api, probe_namespace, probe_name, image, command)
        if denied != ("Failed", 1):
            raise RuntimeError(
                "cross-namespace NetworkPolicy probe did not prove denial of "
                f"{target} (phase={denied[0]}, exit_code={denied[1]})"
            )
        print(
            f"[verify-kind] isolation: {namespace} -> {target} exit=0 (allowed); "
            f"{probe_namespace} -> {target} exit=1 (denied)",
            flush=True,
        )
    finally:
        try:
            await api.core.delete_namespaced_pod(
                control_name,
                namespace,
                body=client.V1DeleteOptions(propagation_policy="Background"),
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
        try:
            await api.core.delete_namespace(
                probe_namespace,
                body=client.V1DeleteOptions(propagation_policy="Background"),
            )
            await _wait_for_namespace_deletion(api, probe_namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise


async def _run_probe_pod(
    api: AsyncKubernetesApi, namespace: str, name: str, image: str, command: str
) -> tuple[str, int | None]:
    """Run one bounded, token-less probe Pod and return (phase, exit code)."""
    probe = client.V1Pod(
        metadata=client.V1ObjectMeta(name=name, labels={"rudder.verifier": "network"}),
        spec=client.V1PodSpec(
            restart_policy="Never",
            active_deadline_seconds=20,
            automount_service_account_token=False,
            containers=[
                client.V1Container(
                    name="probe",
                    image=image,
                    image_pull_policy="IfNotPresent",
                    command=["sh", "-c", command],
                    resources=client.V1ResourceRequirements(
                        requests={"cpu": "10m", "memory": "16Mi"},
                        limits={"cpu": "50m", "memory": "64Mi"},
                    ),
                )
            ],
        ),
    )
    await api.core.create_namespaced_pod(namespace, probe)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        pod = await api.core.read_namespaced_pod_status(name, namespace)
        phase = pod.status.phase or ""
        if phase in {"Succeeded", "Failed"}:
            statuses = pod.status.container_statuses or []
            status = statuses[0] if statuses else None
            termination = getattr(getattr(status, "state", None), "terminated", None)
            return phase, termination.exit_code if termination is not None else None
        await asyncio.sleep(1)
    raise RuntimeError(f"network probe {namespace}/{name} did not finish")


async def _assert_app_workload_controls(
    engine,
    settings: Settings,
    store: BuildLogStore,
    api: AsyncKubernetesApi,
    release: ImportedRelease,
) -> uuid.UUID:
    """Exercise the manual application controls exposed by the dashboard.

    This is an immutable-image deployment: changing the app's size/resources
    must render a new Kubernetes candidate, retain the public URL, and never
    invoke a source build.
    """
    desired = {
        "replicas": 2,
        "resources": {
            "cpu_request": "200m",
            "cpu_limit": "500m",
            "memory_request_mb": 128,
            "memory_limit_mb": 256,
        },
        "placement": {
            "anti_affinity": True,
            "topology_spread": True,
            "max_unavailable": 1,
        },
        "rollout": {"strategy": "rolling"},
        "observability": {"prometheus": True, "grafana": True},
    }
    with Session(engine) as session:
        session.add(
            ServiceOperationsState(
                service_id=release.service_id,
                desired=desired,
                pending_reconciliation=True,
                version=1,
            )
        )
        session.add_all(
            [
                ServiceOperation(
                    service_id=release.service_id,
                    kind=OperationKind.SCALE,
                    requested={"replicas": 2},
                ),
                ServiceOperation(
                    service_id=release.service_id,
                    kind=OperationKind.RESOURCES,
                    requested=desired["resources"],
                ),
                ServiceOperation(
                    service_id=release.service_id,
                    kind=OperationKind.PLACEMENT,
                    requested=desired["placement"],
                ),
                ServiceOperation(
                    service_id=release.service_id,
                    kind=OperationKind.ROLLOUT,
                    requested=desired["rollout"],
                ),
                ServiceOperation(
                    service_id=release.service_id,
                    kind=OperationKind.OBSERVABILITY,
                    requested=desired["observability"],
                ),
            ]
        )
        candidate = Deployment(
            service_id=release.service_id,
            image_tag="nginx:1.27-alpine",
            commit_sha="kind-e2e-workload-controls",
            status=DeploymentStatus.QUEUED,
        )
        session.add(candidate)
        session.commit()
        candidate_id = candidate.id

    with Session(engine) as session:
        outcome = await run_deployment(
            candidate_id,
            session=session,
            engine=engine,
            agent=object(),
            store=store,
            settings=settings,
            builder=_builder_must_not_run,
        )
        if outcome.status is not DeploymentStatus.LIVE:
            raise RuntimeError(outcome.detail or "application controls did not go live")
        operations = list(
            session.exec(
                select(ServiceOperation).where(ServiceOperation.service_id == release.service_id)
            ).all()
        )
        if {operation.status for operation in operations} != {OperationStatus.HEALTHY}:
            raise RuntimeError("application controls did not become healthy")

    workload_name = dns_label(f"web-{str(candidate_id)[:8]}")
    workload = await api.apps.read_namespaced_deployment(workload_name, release.namespace)
    container = workload.spec.template.spec.containers[0]
    if workload.spec.replicas != 2:
        raise RuntimeError("manual app replica count was not applied")
    if container.resources.requests != {"cpu": "200m", "memory": "128Mi"}:
        raise RuntimeError("manual app resource requests were not applied")
    if container.resources.limits != {"cpu": "500m", "memory": "256Mi"}:
        raise RuntimeError("manual app resource limits were not applied")
    annotations = workload.spec.template.metadata.annotations or {}
    if annotations.get("prometheus.io/scrape") != "true":
        raise RuntimeError("Prometheus scrape annotation was not applied")
    if workload.spec.template.spec.affinity is None:
        raise RuntimeError("manual app anti-affinity was not applied")
    if not workload.spec.template.spec.topology_spread_constraints:
        raise RuntimeError("manual app topology spreading was not applied")
    disruption_budget = await api.policy.read_namespaced_pod_disruption_budget(
        dns_label(f"{workload_name}-pdb"), release.namespace
    )
    if disruption_budget.spec.max_unavailable != 1:
        raise RuntimeError("manual high-availability disruption budget was not applied")
    await _wait_for_ingress(release.host)
    return candidate_id


async def _assert_managed_postgres_controls(
    engine,
    settings: Settings,
    store: BuildLogStore,
    api: AsyncKubernetesApi,
    release: ImportedRelease,
) -> None:
    """Exercise the same immutable-image reconciliation used by the UI.

    A catalog-managed PostgreSQL service is rendered as a CNPG Cluster.  This
    deliberately verifies private read replicas, only-upward storage
    expansion, and (when the caller configured a private object store) a real
    CloudNativePG physical backup.
    """
    with Session(engine) as session:
        state = ServiceOperationsState(
            service_id=release.postgres_service_id,
            desired={
                "read_replicas": {"replicas": 1, "public": False},
                "storage": {"current_size_mb": 1024, "requested_size_mb": 2048},
            },
            pending_reconciliation=True,
            version=1,
        )
        operations = [
            ServiceOperation(
                service_id=release.postgres_service_id,
                kind=OperationKind.READ_REPLICA,
                requested={"replicas": 1, "public": False},
            ),
            ServiceOperation(
                service_id=release.postgres_service_id,
                kind=OperationKind.STORAGE,
                requested={"current_size_mb": 1024, "requested_size_mb": 2048},
            ),
        ]
        if settings.kubernetes_backup_configured:
            backup = ServiceOperation(
                service_id=release.postgres_service_id,
                kind=OperationKind.BACKUP,
                requested={"retention_days": 7},
            )
            session.add(backup)
            session.flush()
            state.desired = {
                **state.desired,
                "backups": {"operation_id": str(backup.id), "retention_days": 7},
            }
        session.add(state)
        session.add_all(operations)
        candidate = Deployment(
            service_id=release.service_id,
            image_tag="nginx:1.27-alpine",
            commit_sha="kind-e2e-managed-postgres",
            status=DeploymentStatus.QUEUED,
        )
        session.add(candidate)
        session.commit()
        candidate_id = candidate.id

    with Session(engine) as session:
        outcome = await run_deployment(
            candidate_id,
            session=session,
            engine=engine,
            agent=object(),
            store=store,
            settings=settings,
            builder=_builder_must_not_run,
        )
        if outcome.status is not DeploymentStatus.LIVE:
            raise RuntimeError(
                outcome.detail or "managed PostgreSQL reconciliation did not go live"
            )
        operations = list(
            session.exec(
                select(ServiceOperation).where(
                    ServiceOperation.service_id == release.postgres_service_id
                )
            ).all()
        )
        if {operation.status for operation in operations} != {OperationStatus.HEALTHY}:
            raise RuntimeError("managed PostgreSQL operations did not become healthy")

    cluster = await api.custom.get_namespaced_custom_object(
        group="postgresql.cnpg.io",
        version="v1",
        namespace=release.namespace,
        plural="clusters",
        name="postgres",
    )
    if not isinstance(cluster, dict) or cluster.get("spec", {}).get("instances") != 2:
        raise RuntimeError("managed PostgreSQL read-replica count was not applied")
    if cluster.get("spec", {}).get("storage", {}).get("size") != "2048Mi":
        raise RuntimeError("managed PostgreSQL storage expansion was not applied")
    if settings.kubernetes_backup_configured:
        backups = await api.custom.list_namespaced_custom_object(
            group="postgresql.cnpg.io",
            version="v1",
            namespace=release.namespace,
            plural="backups",
        )
        backup_items = backups.get("items", []) if isinstance(backups, dict) else []
        if not any(
            isinstance(item, dict)
            and item.get("spec", {}).get("cluster", {}).get("name") == "postgres"
            and item.get("status", {}).get("phase") == "completed"
            for item in backup_items
        ):
            raise RuntimeError("managed PostgreSQL physical backup did not complete")


# Rudder has no product restore API yet (``restore_available`` is false and the
# restore endpoint refuses every request), so this drill drives CloudNativePG
# directly. It reuses the runtime's own object-store block and backup-egress
# NetworkPolicy, so it proves the backups Rudder configures can be recovered
# from inside the same default-deny environment namespace.
_RESTORE_MARKER_TABLE = "rudder_restore_marker"
_RESTORE_DATABASE = "app"
_RESTORE_SOURCE_CLUSTER = "postgres"


def _recovery_cluster_manifest(
    *,
    name: str,
    source_cluster: str,
    object_store: dict[str, object],
    storage_size: str,
    target_time: str,
    labels: dict[str, str],
    env: tuple[dict[str, str], ...] = (),
) -> dict[str, object]:
    """A scratch CNPG Cluster bootstrapped from ``source_cluster``'s backups.

    It has no ``backup`` section, so it never archives into the source's path.
    ``serverName`` must name the source cluster: barman-cloud stores objects
    under ``<destinationPath>/<serverName>/`` and the external cluster's own
    name would otherwise be used.
    """
    manifest: dict[str, object] = {
        "apiVersion": "postgresql.cnpg.io/v1",
        "kind": "Cluster",
        "metadata": {"name": name, "labels": dict(labels)},
        "spec": {
            "instances": 1,
            "storage": {"size": storage_size},
            "bootstrap": {
                "recovery": {
                    "source": source_cluster,
                    "recoveryTarget": {"targetTime": target_time},
                }
            },
            "externalClusters": [
                {
                    "name": source_cluster,
                    "barmanObjectStore": {**object_store, "serverName": source_cluster},
                }
            ],
        },
    }
    if env:
        # Optional recovery-Pod env, e.g. a local storage emulator endpoint.
        spec = manifest["spec"]
        assert isinstance(spec, dict)
        spec["env"] = [dict(item) for item in env]
    return manifest


def _wal_segment_archived(last_archived_wal: str, target_segment: str) -> bool:
    """True once ``pg_stat_archiver`` reports ``target_segment`` or a later one.

    WAL segment names are fixed-width hex (timeline, log, segment), so a plain
    string comparison orders them within one timeline. ``last_archived_wal``
    may also be a ``.backup``/``.history`` file; only its segment prefix counts.
    """
    last = last_archived_wal.strip()[:24]
    target = target_segment.strip()[:24]
    if len(last) != 24 or len(target) != 24:
        return False
    return last[:8] == target[:8] and last >= target


def _psql_exec_command(
    *, kubeconfig: str, namespace: str, pod: str, database: str, sql: str
) -> list[str]:
    """``kubectl exec`` psql over the instance's local socket (peer auth).

    No database credential is read or printed; the CNPG ``postgres`` container
    already runs as the ``postgres`` OS user.
    """
    command = ["kubectl"]
    if kubeconfig:
        command += ["--kubeconfig", kubeconfig]
    return command + [
        "-n",
        namespace,
        "exec",
        pod,
        "-c",
        "postgres",
        "--",
        "psql",
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-X",
        "-q",
        "-t",
        "-A",
        "-c",
        sql,
    ]


async def _psql(kubeconfig: str, namespace: str, pod: str, sql: str) -> str:
    process = await asyncio.create_subprocess_exec(
        *_psql_exec_command(
            kubeconfig=kubeconfig,
            namespace=namespace,
            pod=pod,
            database=_RESTORE_DATABASE,
            sql=sql,
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    if process.returncode != 0:
        raise RuntimeError(
            f"psql in {namespace}/{pod} failed ({process.returncode}): "
            f"{stderr.decode(errors='replace').strip()}"
        )
    return stdout.decode().strip()


async def _assert_database_restore_from_backup(
    api: AsyncKubernetesApi,
    namespace: str,
    suffix: str,
    *,
    kubeconfig: str,
    recovery_env: tuple[dict[str, str], ...] = (),
    wait_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """Recover a scratch CNPG cluster from MinIO to a point in time.

    Three marker rows are written to the live primary: one before a fresh base
    backup, one after it (only reachable by WAL replay), and one after the
    recovery target time. The recovered cluster must contain the first two and
    not the third, which proves base-backup restore, WAL replay from the
    archive, and point-in-time targeting together. Returns a short summary.
    """
    object_store = api.cloudnative_postgres_object_store(namespace, _RESTORE_SOURCE_CLUSTER)
    if object_store is None:
        raise RuntimeError("restore drill requires the runtime's configured object store")
    source = await api.custom.get_namespaced_custom_object(
        group="postgresql.cnpg.io",
        version="v1",
        namespace=namespace,
        plural="clusters",
        name=_RESTORE_SOURCE_CLUSTER,
    )
    primary = source.get("status", {}).get("currentPrimary")
    storage_size = source.get("spec", {}).get("storage", {}).get("size")
    if not primary or not storage_size:
        raise RuntimeError("source CNPG cluster has no current primary or storage size")

    markers = {
        "base": f"before-backup-{suffix}",
        "wal": f"after-backup-{suffix}",
        "excluded": f"after-target-{suffix}",
    }
    await _psql(
        kubeconfig,
        namespace,
        primary,
        f"CREATE TABLE IF NOT EXISTS {_RESTORE_MARKER_TABLE} ("
        "id text PRIMARY KEY, written_at timestamptz NOT NULL DEFAULT clock_timestamp())",
    )
    await _psql(
        kubeconfig,
        namespace,
        primary,
        f"INSERT INTO {_RESTORE_MARKER_TABLE} (id) VALUES ('{markers['base']}')",
    )
    backup = CloudNativePostgresBackupSpec(
        name=dns_label(f"postgres-restore-drill-{suffix}"),
        cluster_name=_RESTORE_SOURCE_CLUSTER,
        retention_days=7,
        labels={"rudder.verifier": "restore"},
    )
    await api.apply_cloudnative_postgres_backup(namespace, backup)
    if not await api.wait_cloudnative_postgres_backup(
        namespace, backup, timeout_seconds=wait_seconds, poll_seconds=2
    ):
        raise RuntimeError("restore drill base backup did not complete")
    await _psql(
        kubeconfig,
        namespace,
        primary,
        f"INSERT INTO {_RESTORE_MARKER_TABLE} (id) VALUES ('{markers['wal']}')",
    )
    # Second-granularity target strictly between the second and third rows.
    # PostgreSQL format with a numeric offset, not RFC 3339: CNPG 1.26.3
    # rewrites an RFC 3339 UTC time as "... 18:57:17.000000Z", which
    # PostgreSQL 18 rejects as recovery_target_time ("invalid value"), so the
    # recovery Job never starts the server. A "+00" offset passes through.
    await asyncio.sleep(1.5)
    target_time = await _psql(
        kubeconfig,
        namespace,
        primary,
        "SELECT to_char(date_trunc('second', clock_timestamp()) AT TIME ZONE 'UTC', "
        "'YYYY-MM-DD HH24:MI:SS\"+00\"')",
    )
    await asyncio.sleep(1.5)
    await _psql(
        kubeconfig,
        namespace,
        primary,
        f"INSERT INTO {_RESTORE_MARKER_TABLE} (id) VALUES ('{markers['excluded']}')",
    )
    # Close the current segment so every marker reaches the archive.
    segment = await _psql(kubeconfig, namespace, primary, "SELECT pg_walfile_name(pg_switch_wal())")
    deadline = time.monotonic() + 120
    last_archived = ""
    while time.monotonic() < deadline:
        last_archived = await _psql(
            kubeconfig,
            namespace,
            primary,
            "SELECT coalesce(last_archived_wal, '') FROM pg_stat_archiver",
        )
        if _wal_segment_archived(last_archived, segment):
            break
        await asyncio.sleep(2)
    else:
        raise RuntimeError(
            f"WAL segment {segment} was not archived (last archived: {last_archived!r})"
        )
    print(
        f"[verify-kind] restore: backup {backup.name} completed; WAL {segment} archived "
        f"(last_archived_wal={last_archived}); recovery targetTime={target_time}",
        flush=True,
    )

    restore_name = dns_label(f"postgres-restore-{suffix}")
    labels = {"rudder.verifier": "restore"}
    try:
        await api.apply_cloudnative_postgres_backup_egress(namespace, restore_name, labels)
        await api.custom.create_namespaced_custom_object(
            group="postgresql.cnpg.io",
            version="v1",
            namespace=namespace,
            plural="clusters",
            body=_recovery_cluster_manifest(
                name=restore_name,
                source_cluster=_RESTORE_SOURCE_CLUSTER,
                object_store=object_store,
                storage_size=storage_size,
                target_time=target_time,
                labels=labels,
                env=recovery_env,
            ),
        )
        started = time.monotonic()
        deadline = started + max(300, wait_seconds)
        phase = ""
        while time.monotonic() < deadline:
            restored = await api.custom.get_namespaced_custom_object(
                group="postgresql.cnpg.io",
                version="v1",
                namespace=namespace,
                plural="clusters",
                name=restore_name,
            )
            status = restored.get("status", {}) if isinstance(restored, dict) else {}
            phase = str(status.get("phase", ""))
            if status.get("readyInstances") == 1 and phase == "Cluster in healthy state":
                break
            # A failed recovery Job Pod is deterministic (bad target, no
            # store access); report it instead of waiting out the deadline.
            pods = await api.core.list_namespaced_pod(
                namespace, label_selector=f"cnpg.io/cluster={restore_name}"
            )
            failed = [pod.metadata.name for pod in pods.items if pod.status.phase == "Failed"]
            if failed:
                raise RuntimeError(
                    f"recovery Pod(s) {failed} failed in {namespace}; "
                    f"see `kubectl -n {namespace} logs {failed[0]}` (phase: {phase!r})"
                )
            await asyncio.sleep(3)
        else:
            raise RuntimeError(f"recovery cluster {restore_name} not ready (phase: {phase!r})")
        recovered_seconds = time.monotonic() - started
        rows = await _psql(
            kubeconfig,
            namespace,
            f"{restore_name}-1",
            f"SELECT id FROM {_RESTORE_MARKER_TABLE} ORDER BY written_at",
        )
        recovered = [row for row in rows.splitlines() if row]
        if recovered != [markers["base"], markers["wal"]]:
            raise RuntimeError(
                f"recovered markers {recovered} != expected "
                f"{[markers['base'], markers['wal']]} (excluded {markers['excluded']})"
            )
        print(
            f"[verify-kind] restore: {namespace}/{restore_name} ready in "
            f"{recovered_seconds:.0f}s; rows={recovered}; excluded={markers['excluded']}",
            flush=True,
        )
    finally:
        await _delete_recovery_cluster(api, namespace, restore_name)
    return f"{restore_name} recovered to {target_time}"


async def _delete_recovery_cluster(api: AsyncKubernetesApi, namespace: str, name: str) -> None:
    """Remove the scratch cluster, its egress policy, and wait for its Pods."""
    for delete in (
        lambda: api.custom.delete_namespaced_custom_object(
            group="postgresql.cnpg.io",
            version="v1",
            namespace=namespace,
            plural="clusters",
            name=name,
        ),
        lambda: api.networking.delete_namespaced_network_policy(
            dns_label(f"{name}-backup-egress"), namespace
        ),
    ):
        try:
            await delete()
        except ApiException as exc:
            if exc.status != 404:
                raise
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        pods = await api.core.list_namespaced_pod(
            namespace, label_selector=f"cnpg.io/cluster={name}"
        )
        pvcs = await api.core.list_namespaced_persistent_volume_claim(
            namespace, label_selector=f"cnpg.io/cluster={name}"
        )
        if not pods.items and not pvcs.items:
            return
        await asyncio.sleep(2)
    raise RuntimeError(f"recovery cluster {namespace}/{name} was not cleaned up")


async def _assert_autoscaling_and_jobs(
    engine,
    settings: Settings,
    store: BuildLogStore,
    api: AsyncKubernetesApi,
    release: ImportedRelease,
) -> None:
    """Exercise HPA, scheduled work, and a bounded one-off Job on Kind.

    The HPA becomes the only replica authority (the manual replica setting is
    cleared), while the application image remains immutable.  The one-off Job
    must complete before the candidate can be promoted; the CronJob merely
    renders its recurring schedule and never waits for clock time in CI.
    """
    with Session(engine) as session:
        state = session.exec(
            select(ServiceOperationsState).where(
                ServiceOperationsState.service_id == release.service_id
            )
        ).one()
        schedule = ServiceOperation(
            service_id=release.service_id,
            kind=OperationKind.SCHEDULE,
            requested={
                "cron": "*/5 * * * *",
                "command": ["/bin/sh", "-c", "echo scheduled"],
                "timeout_seconds": 60,
                "retries": 0,
                "concurrency_policy": "forbid",
            },
        )
        session.add(schedule)
        session.flush()
        # Keep the primitive identifier after this session closes.  The
        # verifier must not later dereference an expired SQLModel instance.
        schedule_id = schedule.id
        autoscaling = {
            "min_replicas": 2,
            "max_replicas": 3,
            "target_cpu_percent": 75,
        }
        job = {
            "command": ["/bin/sh", "-c", "echo one-off"],
            "timeout_seconds": 60,
            "retries": 0,
        }
        state.desired = {
            "autoscaling": autoscaling,
            "schedules": [{"operation_id": str(schedule_id), "spec": schedule.requested}],
            "last_job": job,
        }
        state.pending_reconciliation = True
        state.version += 1
        session.add_all(
            [
                state,
                ServiceOperation(
                    service_id=release.service_id,
                    kind=OperationKind.AUTOSCALING,
                    requested=autoscaling,
                ),
                ServiceOperation(
                    service_id=release.service_id,
                    kind=OperationKind.JOB,
                    requested=job,
                ),
            ]
        )
        candidate = Deployment(
            service_id=release.service_id,
            image_tag="nginx:1.27-alpine",
            commit_sha="kind-e2e-autoscaling-and-jobs",
            status=DeploymentStatus.QUEUED,
        )
        session.add(candidate)
        session.commit()
        candidate_id = candidate.id

    with Session(engine) as session:
        outcome = await run_deployment(
            candidate_id,
            session=session,
            engine=engine,
            agent=object(),
            store=store,
            settings=settings,
            builder=_builder_must_not_run,
        )
        if outcome.status is not DeploymentStatus.LIVE:
            raise RuntimeError(outcome.detail or "HPA and Job controls did not go live")
        operations = list(
            session.exec(
                select(ServiceOperation).where(
                    ServiceOperation.service_id == release.service_id,
                    ServiceOperation.kind.in_(  # type: ignore[attr-defined]
                        [OperationKind.AUTOSCALING, OperationKind.SCHEDULE, OperationKind.JOB]
                    ),
                )
            ).all()
        )
        if len(operations) != 3 or {operation.status for operation in operations} != {
            OperationStatus.HEALTHY
        }:
            raise RuntimeError("HPA and Job controls did not become healthy")

    workload_name = dns_label(f"web-{str(candidate_id)[:8]}")
    hpa = await api.autoscaling.read_namespaced_horizontal_pod_autoscaler(
        dns_label(f"{workload_name}-hpa"), release.namespace
    )
    if hpa.spec.min_replicas != 2 or hpa.spec.max_replicas != 3:
        raise RuntimeError("HorizontalPodAutoscaler limits were not applied")
    cron_name = dns_label(f"{workload_name}-schedule-{schedule_id}", max_length=52)
    cron = await api.batch.read_namespaced_cron_job(cron_name, release.namespace)
    if cron.spec.schedule != "*/5 * * * *":
        raise RuntimeError("scheduled Job was not applied")
    job_status = await api.batch.read_namespaced_job_status(
        dns_label(f"{workload_name}-job"), release.namespace
    )
    if (job_status.status.succeeded or 0) < 1:
        raise RuntimeError("one-off Job did not complete")
    await _wait_for_ingress(release.host)


async def _assert_immutable_kubernetes_restore(
    engine,
    settings: Settings,
    api: AsyncKubernetesApi,
    release: ImportedRelease,
    *,
    target_deployment_id: uuid.UUID,
) -> None:
    """Restore a superseded release by changing only the stable Ingress target."""
    with Session(engine) as session:
        target = session.get(Deployment, target_deployment_id)
        if target is None or target.status is not DeploymentStatus.SUPERSEDED:
            raise RuntimeError("Kubernetes rollback target was not retained as immutable history")
        session.add(
            ServiceOperation(
                service_id=release.service_id,
                kind=OperationKind.ROLLBACK,
                requested={"deployment_id": str(target_deployment_id)},
            )
        )
        session.commit()
        restored = await reconcile_pending_rollbacks(session, settings=settings)
        if restored != 1:
            raise RuntimeError("immutable Kubernetes rollback was not reconciled")
        session.refresh(target)
        if target.status is not DeploymentStatus.LIVE:
            raise RuntimeError("immutable Kubernetes rollback did not restore the target")

    ingress = await api.networking.read_namespaced_ingress("route-web", release.namespace)
    backend = ingress.spec.rules[0].http.paths[0].backend.service
    expected_backend = dns_label(f"web-{str(target_deployment_id)[:8]}")
    if backend.name != expected_backend:
        raise RuntimeError("immutable Kubernetes rollback rebuilt instead of repointing ingress")
    if await asyncio.to_thread(_request_status, release.host) != 200:
        raise RuntimeError("immutable Kubernetes rollback did not preserve the public route")


async def _assert_failed_candidate_preserves_live_route(
    engine, settings: Settings, store: BuildLogStore, api: AsyncKubernetesApi, namespace: str,
    host: str, service_id: uuid.UUID,
) -> None:
    """A broken candidate must not replace the prior ready ingress backend."""
    candidate_id: uuid.UUID
    with Session(engine) as session:
        candidate = Deployment(
            service_id=service_id,
            image_tag="localhost:5000/rudder-does-not-exist:never",
            commit_sha="broken",
            status=DeploymentStatus.QUEUED,
        )
        session.add(candidate)
        session.commit()
        candidate_id = candidate.id
    short_settings = settings.model_copy(update={"kubernetes_readiness_timeout_seconds": 12})
    with Session(engine) as session:
        outcome = await run_deployment(
            candidate_id,
            session=session,
            engine=engine,
            agent=object(),
            store=store,
            settings=short_settings,
            builder=_builder_must_not_run,
        )
    if outcome.status is not DeploymentStatus.FAILED:
        raise RuntimeError("known-broken Kubernetes candidate unexpectedly became ready")

    if await asyncio.to_thread(_request_status, host) != 200:
        raise RuntimeError("broken candidate disrupted the prior public route")
    try:
        await api.apps.read_namespaced_deployment_status(f"web-{str(candidate_id)[:8]}", namespace)
    except ApiException as exc:
        if exc.status == 404:
            return
        raise
    raise RuntimeError("failed candidate workload was not cleaned up")


async def _drain_namespace_workloads(api: AsyncKubernetesApi, namespace: str) -> None:
    """Remove workload controllers and wait for their Pods before namespace deletion.

    Kubernetes (v1.34+) deletes a namespace's Pods before its other content
    and retries with exponential backoff while Pods terminate. With a full
    release (CNPG smart shutdown plus many app Pods) a fresh Kind v1.37 run
    left the namespace idle for ~3.5 minutes after its last Pod had gone.
    Draining first keeps teardown deterministic.
    """
    background = client.V1DeleteOptions(propagation_policy="Background")
    deletions = (
        lambda: api.custom.delete_collection_namespaced_custom_object(
            group="postgresql.cnpg.io",
            version="v1",
            namespace=namespace,
            plural="clusters",
        ),
        lambda: api.batch.delete_collection_namespaced_cron_job(namespace, body=background),
        lambda: api.batch.delete_collection_namespaced_job(namespace, body=background),
        lambda: api.apps.delete_collection_namespaced_deployment(namespace, body=background),
        lambda: api.apps.delete_collection_namespaced_stateful_set(namespace, body=background),
    )
    for delete in deletions:
        try:
            await delete()
        except ApiException as exc:
            if exc.status != 404:
                raise
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            pods = await api.core.list_namespaced_pod(namespace)
        except ApiException as exc:
            if exc.status == 404:
                return
            raise
        if not pods.items:
            return
        await asyncio.sleep(2)
    # Fall through: namespace deletion still removes any straggler.


async def _wait_for_namespace_deletion(api: AsyncKubernetesApi, namespace: str) -> None:
    # Pods are drained first (see _drain_namespace_workloads); this bound only
    # covers the namespace controller's remaining content and finalizers.
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            await api.core.read_namespace(namespace)
        except ApiException as exc:
            if exc.status == 404:
                return
            raise
        await asyncio.sleep(1)
    raise RuntimeError(f"temporary Kind namespace {namespace} was not deleted")


def _request_status(host: str) -> int:
    request = Request("http://127.0.0.1/", headers={"Host": host})
    with urlopen(request, timeout=2) as response:
        return response.status


if __name__ == "__main__":
    asyncio.run(main())

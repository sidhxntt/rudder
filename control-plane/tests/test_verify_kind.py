"""Unit coverage for the local Kind acceptance verifier's isolation proof."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from kubernetes_asyncio.client import ApiException


def _verifier_module():
    path = Path(__file__).parents[1] / "scripts" / "verify_kind.py"
    spec = importlib.util.spec_from_file_location("verify_kind", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_kind_verifier_proves_namespace_guardrails_and_private_network_policy() -> None:
    verifier = _verifier_module()
    namespace = "rudder-environment"
    environment_label = "environment-123"
    quota = SimpleNamespace(
        spec=SimpleNamespace(
            hard={"requests.cpu": "4", "requests.memory": "8Gi", "pods": "30"}
        )
    )
    limit = SimpleNamespace(
        spec=SimpleNamespace(
            limits=[
                SimpleNamespace(
                    type="Container",
                    default={"cpu": "500m", "memory": "512Mi"},
                    default_request={"cpu": "250m", "memory": "256Mi"},
                )
            ]
        )
    )
    own_namespace = SimpleNamespace(match_labels={"rudder.environment": environment_label})
    ingress_namespace = SimpleNamespace(
        match_labels={"kubernetes.io/metadata.name": "ingress-nginx"}
    )
    kube_system_namespace = SimpleNamespace(
        match_labels={"kubernetes.io/metadata.name": "kube-system"}
    )
    policy = SimpleNamespace(
        spec=SimpleNamespace(
            pod_selector=SimpleNamespace(match_labels={}),
            policy_types=["Ingress", "Egress"],
            ingress=[
                SimpleNamespace(
                    _from=[
                        SimpleNamespace(namespace_selector=own_namespace, ip_block=None),
                        SimpleNamespace(namespace_selector=ingress_namespace, ip_block=None),
                    ]
                )
            ],
            egress=[
                SimpleNamespace(
                    to=[
                        SimpleNamespace(namespace_selector=own_namespace, ip_block=None),
                        SimpleNamespace(namespace_selector=kube_system_namespace, ip_block=None),
                    ]
                )
            ],
        )
    )
    api = SimpleNamespace(
        core=SimpleNamespace(
            read_namespace=lambda _namespace: _async(
                SimpleNamespace(
                    metadata=SimpleNamespace(
                        labels={"rudder.environment": environment_label}
                    )
                )
            ),
            read_namespaced_resource_quota=lambda _name, _namespace: _async(quota),
            read_namespaced_limit_range=lambda _name, _namespace: _async(limit),
            read_namespaced_service_account=lambda _name, _namespace: _async(
                SimpleNamespace(automount_service_account_token=False)
            ),
            list_namespaced_pod=lambda _namespace: _async(SimpleNamespace(items=[])),
        ),
        networking=SimpleNamespace(
            read_namespaced_network_policy=lambda _name, _namespace: _async(policy)
        ),
    )

    await verifier._assert_namespace_guardrails(api, namespace)


@pytest.mark.asyncio
async def test_kind_verifier_rejects_a_workload_identity_that_mounts_a_token() -> None:
    """The acceptance check must catch accidental default-token exposure."""

    verifier = _verifier_module()
    namespace = "rudder-environment"
    environment_label = "environment-123"
    quota = SimpleNamespace(
        spec=SimpleNamespace(
            hard={"requests.cpu": "4", "requests.memory": "8Gi", "pods": "30"}
        )
    )
    limit = SimpleNamespace(
        spec=SimpleNamespace(
            limits=[
                SimpleNamespace(
                    type="Container",
                    default={"cpu": "500m", "memory": "512Mi"},
                    default_request={"cpu": "250m", "memory": "256Mi"},
                )
            ]
        )
    )
    own = SimpleNamespace(match_labels={"rudder.environment": environment_label})
    ingress = SimpleNamespace(
        match_labels={"kubernetes.io/metadata.name": "ingress-nginx"}
    )
    system = SimpleNamespace(match_labels={"kubernetes.io/metadata.name": "kube-system"})
    policy = SimpleNamespace(
        spec=SimpleNamespace(
            pod_selector=SimpleNamespace(match_labels={}),
            policy_types=["Ingress", "Egress"],
            ingress=[SimpleNamespace(_from=[
                SimpleNamespace(namespace_selector=own, ip_block=None),
                SimpleNamespace(namespace_selector=ingress, ip_block=None),
            ])],
            egress=[SimpleNamespace(to=[
                SimpleNamespace(namespace_selector=own, ip_block=None),
                SimpleNamespace(namespace_selector=system, ip_block=None),
            ])],
        )
    )
    api = SimpleNamespace(
        core=SimpleNamespace(
            read_namespace=lambda _namespace: _async(
                SimpleNamespace(
                    metadata=SimpleNamespace(
                        labels={"rudder.environment": environment_label}
                    )
                )
            ),
            read_namespaced_resource_quota=lambda _name, _namespace: _async(quota),
            read_namespaced_limit_range=lambda _name, _namespace: _async(limit),
            read_namespaced_service_account=lambda _name, _namespace: _async(
                SimpleNamespace(automount_service_account_token=True)
            ),
        ),
        networking=SimpleNamespace(
            read_namespaced_network_policy=lambda _name, _namespace: _async(policy)
        ),
    )

    with pytest.raises(RuntimeError, match="workload ServiceAccount"):
        await verifier._assert_namespace_guardrails(api, namespace)


@pytest.mark.asyncio
async def test_kind_verifier_rejects_a_role_binding_for_the_workload_identity() -> None:
    """A tokenless ServiceAccount must also have no direct RBAC grant."""

    verifier = _verifier_module()
    bound_subject = SimpleNamespace(
        kind="ServiceAccount", name="rudder-workload", namespace="rudder-environment"
    )
    api = SimpleNamespace(
        rbac=SimpleNamespace(
            list_namespaced_role_binding=lambda _namespace: _async(
                SimpleNamespace(items=[SimpleNamespace(subjects=[bound_subject])])
            ),
            list_cluster_role_binding=lambda: _async(SimpleNamespace(items=[])),
        )
    )

    with pytest.raises(RuntimeError, match="RoleBinding"):
        await verifier._assert_workload_identity_has_no_rbac_grants(
            api, "rudder-environment"
        )


@pytest.mark.asyncio
async def test_kind_verifier_allows_unbound_workload_identity() -> None:
    verifier = _verifier_module()
    api = SimpleNamespace(
        rbac=SimpleNamespace(
            list_namespaced_role_binding=lambda _namespace: _async(SimpleNamespace(items=[])),
            list_cluster_role_binding=lambda: _async(SimpleNamespace(items=[])),
        )
    )

    await verifier._assert_workload_identity_has_no_rbac_grants(api, "rudder-environment")


@pytest.mark.asyncio
async def test_kind_verifier_requires_a_ready_network_policy_enforcer() -> None:
    verifier = _verifier_module()
    api = SimpleNamespace(
        apps=SimpleNamespace(
            read_namespaced_daemon_set=lambda _name, _namespace: _async(
                SimpleNamespace(status=SimpleNamespace(desired_number_scheduled=1, number_ready=0))
            )
        )
    )

    with pytest.raises(RuntimeError, match="NetworkPolicy enforcement"):
        await verifier._assert_network_policy_enforcer(api)


@pytest.mark.asyncio
async def test_kind_verifier_finds_manifest_installed_calico_in_kube_system() -> None:
    """bootstrap.sh applies calico.yaml, which runs calico-node in kube-system."""
    verifier = _verifier_module()

    async def read_daemon_set(name, namespace):
        assert name == "calico-node"
        if namespace != "kube-system":
            raise ApiException(status=404)
        return SimpleNamespace(
            status=SimpleNamespace(desired_number_scheduled=1, number_ready=1)
        )

    api = SimpleNamespace(apps=SimpleNamespace(read_namespaced_daemon_set=read_daemon_set))

    await verifier._assert_network_policy_enforcer(api)


def _guardrail_api(extra_egress: list[object]):
    environment_label = "environment-123"
    own = SimpleNamespace(match_labels={"rudder.environment": environment_label})
    ingress = SimpleNamespace(match_labels={"kubernetes.io/metadata.name": "ingress-nginx"})
    system = SimpleNamespace(match_labels={"kubernetes.io/metadata.name": "kube-system"})
    policy = SimpleNamespace(
        spec=SimpleNamespace(
            pod_selector=SimpleNamespace(match_labels={}),
            policy_types=["Ingress", "Egress"],
            ingress=[SimpleNamespace(_from=[
                SimpleNamespace(namespace_selector=own, ip_block=None),
                SimpleNamespace(namespace_selector=ingress, ip_block=None),
            ])],
            egress=[
                SimpleNamespace(to=[SimpleNamespace(namespace_selector=own, ip_block=None)]),
                SimpleNamespace(to=[SimpleNamespace(namespace_selector=system, ip_block=None)]),
                *extra_egress,
            ],
        )
    )
    quota = SimpleNamespace(
        spec=SimpleNamespace(hard={"requests.cpu": "4", "requests.memory": "8Gi", "pods": "30"})
    )
    limit = SimpleNamespace(
        spec=SimpleNamespace(
            limits=[
                SimpleNamespace(
                    type="Container",
                    default={"cpu": "500m", "memory": "512Mi"},
                    default_request={"cpu": "250m", "memory": "256Mi"},
                )
            ]
        )
    )
    return SimpleNamespace(
        core=SimpleNamespace(
            read_namespace=lambda _namespace: _async(
                SimpleNamespace(
                    metadata=SimpleNamespace(labels={"rudder.environment": environment_label})
                )
            ),
            read_namespaced_resource_quota=lambda _name, _namespace: _async(quota),
            read_namespaced_limit_range=lambda _name, _namespace: _async(limit),
            read_namespaced_service_account=lambda _name, _namespace: _async(
                SimpleNamespace(automount_service_account_token=False)
            ),
            list_namespaced_pod=lambda _namespace: _async(SimpleNamespace(items=[])),
        ),
        networking=SimpleNamespace(
            read_namespaced_network_policy=lambda _name, _namespace: _async(policy)
        ),
    )


def _api_server_rule(cidr: str, port: int = 6443) -> object:
    return SimpleNamespace(
        to=[
            SimpleNamespace(
                namespace_selector=None,
                ip_block=SimpleNamespace(cidr=cidr, _except=None),
            )
        ],
        ports=[SimpleNamespace(protocol="TCP", port=port)],
    )


@pytest.mark.asyncio
async def test_kind_verifier_allows_only_the_configured_api_server_endpoint() -> None:
    """CNPG needs one private API-server /32; nothing broader may pass."""
    verifier = _verifier_module()

    await verifier._assert_namespace_guardrails(
        _guardrail_api([_api_server_rule("172.20.0.6/32")]),
        "rudder-environment",
        api_server_cidr="172.20.0.6/32",
        api_server_port=6443,
    )
    with pytest.raises(RuntimeError, match="unrestricted IP traffic"):
        await verifier._assert_namespace_guardrails(
            _guardrail_api([_api_server_rule("0.0.0.0/0")]),
            "rudder-environment",
            api_server_cidr="172.20.0.6/32",
            api_server_port=6443,
        )
    with pytest.raises(RuntimeError, match="unrestricted IP traffic"):
        await verifier._assert_namespace_guardrails(
            _guardrail_api([_api_server_rule("172.20.0.6/32", port=443)]),
            "rudder-environment",
            api_server_cidr="172.20.0.6/32",
            api_server_port=6443,
        )
    with pytest.raises(RuntimeError, match="unrestricted IP traffic"):
        await verifier._assert_namespace_guardrails(
            _guardrail_api([_api_server_rule("172.20.0.6/32")]),
            "rudder-environment",
        )


def test_recovery_cluster_bootstraps_from_the_source_object_store_only() -> None:
    verifier = _verifier_module()
    object_store = {
        "destinationPath": "s3://rudder-backups/rudder/rudder-env/postgres",
        "endpointURL": "http://minio:9000",
        "s3Credentials": {"accessKeyId": {"name": "postgres-backup-s3", "key": "ACCESS_KEY_ID"}},
        "wal": {"compression": "gzip"},
    }

    manifest = verifier._recovery_cluster_manifest(
        name="postgres-restore-abc",
        source_cluster="postgres",
        object_store=object_store,
        storage_size="2048Mi",
        target_time="2026-12-21T10:00:02Z",
        labels={"rudder.verifier": "restore"},
    )

    spec = manifest["spec"]
    assert manifest["metadata"]["name"] == "postgres-restore-abc"
    assert spec["instances"] == 1
    assert spec["storage"] == {"size": "2048Mi"}
    assert spec["bootstrap"] == {
        "recovery": {
            "source": "postgres",
            "recoveryTarget": {"targetTime": "2026-12-21T10:00:02Z"},
        }
    }
    # barman-cloud keys objects by serverName; it must be the source cluster.
    assert spec["externalClusters"] == [
        {"name": "postgres", "barmanObjectStore": {**object_store, "serverName": "postgres"}}
    ]
    # A scratch cluster must never archive into the source's backup path.
    assert "backup" not in spec
    assert "serverName" not in object_store


def test_wal_segment_archive_check_orders_segments_within_a_timeline() -> None:
    verifier = _verifier_module()
    target = "000000010000000000000005"

    assert verifier._wal_segment_archived("000000010000000000000005", target)
    assert verifier._wal_segment_archived("000000010000000000000006\n", target)
    assert verifier._wal_segment_archived("000000010000000000000005.00000028.backup", target)
    assert not verifier._wal_segment_archived("000000010000000000000004", target)
    assert not verifier._wal_segment_archived("", target)
    # A different timeline is not comparable segment-by-segment.
    assert not verifier._wal_segment_archived("000000020000000000000009", target)


def test_restore_psql_uses_local_socket_and_optional_kubeconfig() -> None:
    verifier = _verifier_module()

    command = verifier._psql_exec_command(
        kubeconfig="",
        namespace="rudder-env",
        pod="postgres-1",
        database="app",
        sql="SELECT 1",
    )
    assert command[:7] == ["kubectl", "-n", "rudder-env", "exec", "postgres-1", "-c", "postgres"]
    assert command[-2:] == ["-c", "SELECT 1"]
    assert "ON_ERROR_STOP=1" in command
    # No host, user, or password: peer auth over the instance's local socket.
    assert not {"-h", "-U", "-W", "--password"} & set(command)

    with_config = verifier._psql_exec_command(
        kubeconfig="/tmp/kubeconfig",
        namespace="rudder-env",
        pod="postgres-1",
        database="app",
        sql="SELECT 1",
    )
    assert with_config[:3] == ["kubectl", "--kubeconfig", "/tmp/kubeconfig"]


async def _async(value):
    return value


def test_readiness_timeout_defaults_and_is_overridable_by_env() -> None:
    verifier = _verifier_module()
    assert verifier.timeout_seconds({}) == verifier.DEFAULT_TIMEOUT_SECONDS == 300
    assert verifier.timeout_seconds({verifier.TIMEOUT_ENV: " 900 "}) == 900
    with pytest.raises(SystemExit, match="whole number"):
        verifier.timeout_seconds({verifier.TIMEOUT_ENV: "ten minutes"})
    with pytest.raises(SystemExit, match="at least 30"):
        verifier.timeout_seconds({verifier.TIMEOUT_ENV: "5"})


def test_readiness_timeout_failure_names_host_load_and_the_override() -> None:
    verifier = _verifier_module()
    cnpg = RuntimeError(
        "Managed PostgreSQL cluster postgres did not become ready. "
        "Verify that the CloudNativePG operator is installed and healthy."
    )
    hint = verifier.timeout_hint(cnpg, 300)
    assert hint is not None
    assert "host load" in hint
    assert "300 s" in hint
    assert f"{verifier.TIMEOUT_ENV}=600 make verify-kind" in hint
    assert verifier.timeout_hint(TimeoutError(), 300) is not None
    assert "make verify-kind-gcs" in verifier.timeout_hint(
        cnpg, 300, command="make verify-kind-gcs"
    )
    # A wrong object or a denied request is not explained away as load.
    assert verifier.timeout_hint(RuntimeError("cross-namespace request was allowed"), 300) is None

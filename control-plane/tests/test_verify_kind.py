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


async def _async(value):
    return value

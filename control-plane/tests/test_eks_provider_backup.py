"""EKS backups rendered through KubernetesRuntime from the provider's settings.

The fakes are the ones the descriptor-renderer tests use; here the
``RuntimeSettings`` come from ``EksProvider``, not a hand-made descriptor.
"""

from __future__ import annotations

from typing import Any

import pytest

from rudder_cp.config import Settings
from rudder_cp.runtime.kubernetes import KubernetesRuntime
from rudder_cp.runtime.providers.eks import EksProvider
from tests.test_backup_object_store_rendering import _Api, _Broker, _release

REGISTRY = "123456789012.dkr.ecr.ap-south-1.amazonaws.com/rudder"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "runtime": "kubernetes",
        "kubernetes_target": "eks",
        "base_domain": "rudder.example.com",
        "kubernetes_public_domain": "rudder.example.com",
        "kubernetes_certificate_issuer": "rudder-acme",
        "registry": REGISTRY,
        "kubernetes_workload_pool": "workloads",
        "aws_region": "ap-south-1",
        "buildkit_addr": "tcp://buildkitd.rudder-build.svc.cluster.local:1234",
        "buildkit_tls_ca_file": "/tls/ca.crt",
        "buildkit_tls_cert_file": "/tls/tls.crt",
        "buildkit_tls_key_file": "/tls/tls.key",
        "kubernetes_postgres_operator": "cloudnativepg",
    }
    values.update(overrides)
    return Settings(_env_file=None, secret_keys="", **values)  # type: ignore[call-arg]


READY = {
    "kubernetes_backup_aws_s3_bucket": "rudder-eks-backups",
    "kubernetes_backup_aws_identity_ready": True,
    "kubernetes_backup_identity_broker_url": "http://broker.rudder-system",
}


async def _render(settings: Settings, *, broker: bool = True) -> list[tuple[str, Any]]:
    runtime_settings = EksProvider(settings).runtime_settings()
    api = _Api(runtime_settings)
    runtime = KubernetesRuntime(
        api,
        runtime_settings,
        backup_identity_broker=_Broker(api.calls) if broker else None,
    )
    await runtime.apply(_release(), project_id="project", environment_id="environment")
    return api.calls


@pytest.mark.asyncio
async def test_ready_eks_backups_render_s3_with_pod_identity() -> None:
    calls = await _render(_settings(**READY))
    names = [name for name, _value in calls]
    rendered = dict(calls)

    # The association must exist before CNPG creates any Pod: the EKS Pod
    # Identity webhook injects credentials only at Pod admission.
    assert names.index("apply ServiceAccount/postgres") < names.index("broker-binding")
    assert names.index("broker-binding") < names.index("create Cluster")
    assert rendered["broker-binding"] == ("rudder-shop-production", "postgres")
    assert "scheduled-backup" in names
    # No static key Secret, ever.
    assert not [name for name in names if name.startswith("apply Secret/postgres-backup")]

    # Pod Identity needs no ServiceAccount annotation (that would be IRSA).
    assert "annotations" not in rendered["apply ServiceAccount/postgres"]["metadata"]

    cluster = rendered["create Cluster"]["spec"]
    assert cluster["backup"]["barmanObjectStore"] == {
        "destinationPath": "s3://rudder-eks-backups/rudder/rudder-shop-production/postgres",
        "s3Credentials": {"inheritFromIAMRole": True},
        "wal": {"compression": "gzip"},
    }
    assert cluster["env"] == [
        {"name": "AWS_REGION", "value": "ap-south-1"},
        {"name": "AWS_DEFAULT_REGION", "value": "ap-south-1"},
    ]
    assert "serviceAccountTemplate" not in cluster
    assert "inheritedMetadata" not in cluster
    assert cluster["affinity"] == {"nodeSelector": {"rudder.pool": "workloads"}}

    policy = rendered["apply NetworkPolicy/postgres-backup-egress"]["spec"]
    assert policy["podSelector"] == {"matchLabels": {"cnpg.io/cluster": "postgres"}}
    assert policy["policyTypes"] == ["Egress"]
    assert policy["egress"] == [
        {"ports": [{"port": 53, "protocol": "TCP"}, {"port": 53, "protocol": "UDP"}]},
        {
            "ports": [{"port": 80, "protocol": "TCP"}],
            "to": [{"ipBlock": {"cidr": "169.254.170.23/32"}}],
        },
        {"ports": [{"port": 443, "protocol": "TCP"}]},
    ]


@pytest.mark.asyncio
async def test_the_platform_pool_renders_its_toleration_on_the_cluster() -> None:
    calls = await _render(_settings(kubernetes_workload_pool="platform", **READY))
    cluster = dict(calls)["create Cluster"]["spec"]

    assert cluster["affinity"] == {
        "nodeSelector": {"rudder.pool": "platform"},
        "tolerations": [
            {"key": "rudder.pool", "operator": "Equal", "value": "platform", "effect": "NoSchedule"}
        ],
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"kubernetes_backup_aws_s3_bucket": "rudder-eks-backups"},
        {
            "kubernetes_backup_aws_s3_bucket": "rudder-eks-backups",
            "kubernetes_backup_identity_broker_url": "http://broker.rudder-system",
        },
    ],
)
@pytest.mark.asyncio
async def test_nothing_backup_related_renders_until_ready(overrides: dict[str, Any]) -> None:
    calls = await _render(_settings(**overrides))
    names = [name for name, _value in calls]

    assert "broker-binding" not in names
    assert "scheduled-backup" not in names
    assert "apply ServiceAccount/postgres" not in names
    assert "apply NetworkPolicy/postgres-backup-egress" not in names
    cluster = dict(calls)["create Cluster"]["spec"]
    assert "backup" not in cluster
    assert "env" not in cluster


@pytest.mark.asyncio
async def test_ready_backups_without_a_broker_fail_before_any_cluster() -> None:
    with pytest.raises(RuntimeError, match="S3 PostgreSQL backups require the environment"):
        await _render(_settings(**READY), broker=False)

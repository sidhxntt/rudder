"""Contract tests for the portable in-cluster BuildKit component.

EKS and AKS build images with rootless BuildKit inside the cluster
(``infra/kubernetes/buildkit``). These tests pin the properties that keep that
component safe and portable: a digest-pinned rootless image, an mTLS-only
listener, placement on the workloads pool, no cloud workload identity, a
narrow NetworkPolicy and a server certificate that matches the address the
control plane dials.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BUILDKIT_DIR = REPOSITORY_ROOT / "infra/kubernetes/buildkit"
MANIFESTS = (
    "namespace.yaml",
    "buildkitd.yaml",
    "service.yaml",
    "networkpolicy.yaml",
    "certificates.yaml",
)

NAMESPACE = "rudder-build"
SERVICE_NAME = "buildkitd"
BUILDKIT_PORT = 1234
DEFAULT_POOL = "workloads"
POOL_PLACEHOLDER = "${RUDDER_BUILDKIT_POOL}"
SERVER_DNS_NAME = f"{SERVICE_NAME}.{NAMESPACE}.svc.cluster.local"
DEFAULT_BUILDKIT_ADDR = f"tcp://{SERVER_DNS_NAME}:{BUILDKIT_PORT}"
SERVER_TLS_SECRET = "buildkitd-tls"
CLIENT_TLS_SECRET = "rudder-buildkit-client-tls"
CA_ISSUER = "rudder-buildkit-ca"

PINNED_IMAGE = (
    "docker.io/moby/buildkit:v0.35.2-rootless"
    "@sha256:0d706fe3ed5604c894881c3c2b15a15f786f90520c3e40d3954b93c03db52585"
)
IMAGE_PATTERN = re.compile(
    r"^docker\.io/moby/buildkit:v\d+\.\d+\.\d+-rootless@sha256:[0-9a-f]{64}$"
)
CLOUD_IDENTITY_MARKERS = (
    "iam.gke.io",
    "eks.amazonaws.com",
    "azure.workload.identity",
)
CONTROL_PLANE_OVERLAYS = (
    "infra/aws/kubernetes/control-plane.yaml",
    "infra/azure/kubernetes/control-plane.yaml",
)


def _text(name: str) -> str:
    return (BUILDKIT_DIR / name).read_text(encoding="utf-8")


def _render(text: str, pool: str = DEFAULT_POOL) -> str:
    """Mirror the documented ``envsubst '${RUDDER_BUILDKIT_POOL}'`` step."""

    return text.replace(POOL_PLACEHOLDER, pool)


def _documents(name: str) -> list[dict[str, Any]]:
    return [
        document
        for document in yaml.safe_load_all(_render(_text(name)))
        if document is not None
    ]


def _one(name: str, kind: str, object_name: str | None = None) -> dict[str, Any]:
    matches = [
        document
        for document in _documents(name)
        if document["kind"] == kind
        and (object_name is None or document["metadata"]["name"] == object_name)
    ]
    assert len(matches) == 1, f"expected one {kind} {object_name or ''} in {name}"
    return matches[0]


def _deployment() -> dict[str, Any]:
    return _one("buildkitd.yaml", "Deployment", "buildkitd")


def _pod_spec() -> dict[str, Any]:
    return _deployment()["spec"]["template"]["spec"]


def _container() -> dict[str, Any]:
    containers = _pod_spec()["containers"]
    assert [container["name"] for container in containers] == ["buildkitd"]
    return containers[0]


def _flag_value(args: list[str], flag: str) -> list[str]:
    values: list[str] = []
    for index, arg in enumerate(args):
        if arg == flag:
            values.append(args[index + 1])
        elif arg.startswith(f"{flag}="):
            values.append(arg.split("=", 1)[1])
    return values


def _quantity_gib(quantity: str) -> float:
    units = {"Ki": 1 / 1024**2, "Mi": 1 / 1024, "Gi": 1.0, "Ti": 1024.0}
    for suffix, factor in units.items():
        if quantity.endswith(suffix):
            return float(quantity[: -len(suffix)]) * factor
    raise AssertionError(f"unexpected quantity format {quantity!r}")


def test_component_has_exactly_the_planned_manifests() -> None:
    present = sorted(path.name for path in BUILDKIT_DIR.iterdir())
    assert present == sorted(MANIFESTS)


def test_every_namespaced_object_lives_where_the_contract_expects() -> None:
    expected = {
        ("Namespace", "rudder-build"): None,
        ("ServiceAccount", "buildkitd"): NAMESPACE,
        ("Deployment", "buildkitd"): NAMESPACE,
        ("Service", "buildkitd"): NAMESPACE,
        ("NetworkPolicy", "buildkitd"): NAMESPACE,
        ("Issuer", "rudder-buildkit-selfsigned"): "cert-manager",
        ("Certificate", "rudder-buildkit-ca"): "cert-manager",
        ("ClusterIssuer", CA_ISSUER): None,
        ("Certificate", "buildkitd-server"): NAMESPACE,
        ("Certificate", "rudder-buildkit-client"): "rudder-system",
    }
    found = {
        (document["kind"], document["metadata"]["name"]): document["metadata"].get(
            "namespace"
        )
        for name in MANIFESTS
        for document in _documents(name)
    }
    assert found == expected


def test_namespace_is_privileged_for_rootless_buildkit_and_says_why() -> None:
    namespace = _one("namespace.yaml", "Namespace")
    labels = namespace["metadata"]["labels"]

    assert namespace["metadata"]["name"] == NAMESPACE
    assert labels["pod-security.kubernetes.io/enforce"] == "privileged"
    assert labels["app.kubernetes.io/managed-by"] == "rudder"
    comment = _text("namespace.yaml")
    assert "seccomp" in comment
    assert "AppArmor" in comment
    assert "--oci-worker-no-process-sandbox" in comment


def test_image_is_rootless_and_pinned_by_multi_arch_index_digest() -> None:
    container = _container()

    assert container["image"] == PINNED_IMAGE
    assert IMAGE_PATTERN.match(container["image"])
    assert container["imagePullPolicy"] == "IfNotPresent"
    source = _text("buildkitd.yaml")
    assert "https://github.com/moby/buildkit/releases/tag/v0.35.2" in source
    assert "linux/amd64" in source
    assert "linux/arm64" in source


def test_listener_requires_mutual_tls_with_cert_manager_material() -> None:
    container = _container()
    args = container["args"]

    assert _flag_value(args, "--addr") == [
        "unix:///run/user/1000/buildkit/buildkitd.sock",
        f"tcp://0.0.0.0:{BUILDKIT_PORT}",
    ]
    assert _flag_value(args, "--tlscacert") == ["/certs/ca.crt"]
    assert _flag_value(args, "--tlscert") == ["/certs/tls.crt"]
    assert _flag_value(args, "--tlskey") == ["/certs/tls.key"]
    assert "--oci-worker-no-process-sandbox" in args

    mounts = {mount["name"]: mount for mount in container["volumeMounts"]}
    assert mounts["certs"]["mountPath"] == "/certs"
    assert mounts["certs"]["readOnly"] is True
    volumes = {volume["name"]: volume for volume in _pod_spec()["volumes"]}
    assert volumes["certs"]["secret"]["secretName"] == SERVER_TLS_SECRET

    server = _one("certificates.yaml", "Certificate", "buildkitd-server")
    assert server["spec"]["secretName"] == SERVER_TLS_SECRET


def test_probes_use_the_pod_local_socket_not_the_network_listener() -> None:
    container = _container()

    for probe in ("readinessProbe", "livenessProbe"):
        command = container[probe]["exec"]["command"]
        assert command[:3] == [
            "buildctl",
            "--addr",
            "unix:///run/user/1000/buildkit/buildkitd.sock",
        ]
    ports = container["ports"]
    assert ports == [{"name": "buildkit", "containerPort": BUILDKIT_PORT, "protocol": "TCP"}]


def test_container_runs_as_uid_1000_with_unconfined_profiles() -> None:
    security = _container()["securityContext"]

    assert security["runAsUser"] == 1000
    assert security["runAsGroup"] == 1000
    assert security["runAsNonRoot"] is True
    assert security["seccompProfile"] == {"type": "Unconfined"}
    assert security["appArmorProfile"] == {"type": "Unconfined"}
    assert security.get("privileged") is not True


def test_scheduling_targets_the_workloads_pool_without_tolerations() -> None:
    raw = _text("buildkitd.yaml")
    placeholders = set(re.findall(r"\$\{([A-Za-z0-9_]+)\}", raw))
    assert placeholders == {"RUDDER_BUILDKIT_POOL"}
    assert f"rudder.pool: {POOL_PLACEHOLDER}" in raw

    pod = _pod_spec()
    assert pod["nodeSelector"] == {"rudder.pool": DEFAULT_POOL}
    assert "tolerations" not in pod
    assert "affinity" not in pod
    assert "export RUDDER_BUILDKIT_POOL=\"${RUDDER_BUILDKIT_POOL:-workloads}\"" in raw

    for name in MANIFESTS:
        if name != "buildkitd.yaml":
            assert "${" not in _text(name), f"{name} must apply without rendering"


def test_pod_has_no_api_token_and_no_cloud_identity() -> None:
    service_account = _one("buildkitd.yaml", "ServiceAccount", "buildkitd")
    assert service_account["automountServiceAccountToken"] is False
    assert "annotations" not in service_account["metadata"]

    pod = _pod_spec()
    assert pod["serviceAccountName"] == "buildkitd"
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert "annotations" not in _deployment()["spec"]["template"]["metadata"]
    assert "env" not in _container()
    assert "envFrom" not in _container()

    for name in MANIFESTS:
        text = _text(name)
        for marker in CLOUD_IDENTITY_MARKERS:
            assert marker not in text, f"{name} mentions {marker}"


def test_resources_are_bounded_and_cache_fits_the_storage_limit() -> None:
    resources = _container()["resources"]
    for section in ("requests", "limits"):
        assert {"cpu", "memory", "ephemeral-storage"} <= set(resources[section])

    volumes = {volume["name"]: volume for volume in _pod_spec()["volumes"]}
    cache_limit = _quantity_gib(volumes["cache"]["emptyDir"]["sizeLimit"])
    storage_limit = _quantity_gib(resources["limits"]["ephemeral-storage"])
    assert cache_limit > 0
    assert storage_limit > cache_limit

    mounts = {mount["name"]: mount for mount in _container()["volumeMounts"]}
    assert mounts["cache"]["mountPath"] == "/home/user/.local/share/buildkit"

    args = _container()["args"]
    assert "--oci-worker-gc" in args
    (keep,) = _flag_value(args, "--oci-worker-gc-keepstorage")
    max_used_mb = int(keep.split(",")[2])
    assert max_used_mb / 1024 < cache_limit


def test_service_exposes_only_the_mtls_port() -> None:
    service = _one("service.yaml", "Service", SERVICE_NAME)

    assert service["metadata"]["namespace"] == NAMESPACE
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["selector"] == {"app.kubernetes.io/name": "buildkitd"}
    assert service["spec"]["ports"] == [
        {
            "name": "buildkit",
            "port": BUILDKIT_PORT,
            "targetPort": "buildkit",
            "protocol": "TCP",
        }
    ]
    pod_labels = _deployment()["spec"]["template"]["metadata"]["labels"]
    assert service["spec"]["selector"].items() <= pod_labels.items()


def test_network_policy_admits_only_the_control_plane() -> None:
    policy = _one("networkpolicy.yaml", "NetworkPolicy", "buildkitd")
    spec = policy["spec"]

    pod_labels = _deployment()["spec"]["template"]["metadata"]["labels"]
    assert spec["podSelector"]["matchLabels"].items() <= pod_labels.items()
    assert sorted(spec["policyTypes"]) == ["Egress", "Ingress"]

    (ingress,) = spec["ingress"]
    (peer,) = ingress["from"]
    assert peer == {
        "namespaceSelector": {
            "matchLabels": {"kubernetes.io/metadata.name": "rudder-system"}
        },
        "podSelector": {
            "matchLabels": {"app.kubernetes.io/name": "rudder-control-plane"}
        },
    }
    assert ingress["ports"] == [{"protocol": "TCP", "port": BUILDKIT_PORT}]

    control_plane = (
        REPOSITORY_ROOT / "infra/kubernetes/platform/control-plane.yaml"
    ).read_text(encoding="utf-8")
    assert "app.kubernetes.io/name: rudder-control-plane" in control_plane


def test_network_policy_egress_is_dns_and_web_without_link_local() -> None:
    egress = _one("networkpolicy.yaml", "NetworkPolicy", "buildkitd")["spec"]["egress"]
    assert len(egress) == 2
    dns, web = egress

    assert "to" not in dns
    assert sorted((port["protocol"], port["port"]) for port in dns["ports"]) == [
        ("TCP", 53),
        ("UDP", 53),
    ]
    assert web["to"] == [
        {"ipBlock": {"cidr": "0.0.0.0/0", "except": ["169.254.0.0/16"]}}
    ]
    assert sorted((port["protocol"], port["port"]) for port in web["ports"]) == [
        ("TCP", 80),
        ("TCP", 443),
    ]
    for rule in egress:
        assert rule.get("ports"), "an egress rule without ports allows every port"


def test_certificate_chain_is_a_cert_manager_ca_with_no_committed_keys() -> None:
    selfsigned = _one("certificates.yaml", "Issuer", "rudder-buildkit-selfsigned")
    assert selfsigned["spec"] == {"selfSigned": {}}

    ca = _one("certificates.yaml", "Certificate", "rudder-buildkit-ca")
    assert ca["spec"]["isCA"] is True
    assert ca["spec"]["issuerRef"] == {
        "group": "cert-manager.io",
        "kind": "Issuer",
        "name": "rudder-buildkit-selfsigned",
    }
    assert ca["spec"]["privateKey"]["rotationPolicy"] == "Never"

    issuer = _one("certificates.yaml", "ClusterIssuer", CA_ISSUER)
    assert issuer["spec"] == {"ca": {"secretName": ca["spec"]["secretName"]}}

    for leaf in ("buildkitd-server", "rudder-buildkit-client"):
        spec = _one("certificates.yaml", "Certificate", leaf)["spec"]
        assert spec["issuerRef"] == {
            "group": "cert-manager.io",
            "kind": "ClusterIssuer",
            "name": CA_ISSUER,
        }
        assert spec["privateKey"]["algorithm"] == "ECDSA"
        assert "isCA" not in spec

    for name in MANIFESTS:
        text = _text(name)
        assert "PRIVATE KEY" not in text
        assert "BEGIN CERTIFICATE" not in text
        for document in _documents(name):
            assert document["kind"] != "Secret"


def test_server_and_client_certificates_have_separate_usages() -> None:
    server = _one("certificates.yaml", "Certificate", "buildkitd-server")
    client = _one("certificates.yaml", "Certificate", "rudder-buildkit-client")

    assert server["metadata"]["namespace"] == NAMESPACE
    assert "server auth" in server["spec"]["usages"]
    assert "client auth" not in server["spec"]["usages"]

    assert client["metadata"]["namespace"] == "rudder-system"
    assert client["spec"]["secretName"] == CLIENT_TLS_SECRET
    assert "client auth" in client["spec"]["usages"]
    assert "server auth" not in client["spec"]["usages"]
    assert "dnsNames" not in client["spec"]


def test_server_certificate_names_the_default_buildkit_address_host() -> None:
    service = _one("service.yaml", "Service", SERVICE_NAME)
    service_host = (
        f"{service['metadata']['name']}.{service['metadata']['namespace']}"
        ".svc.cluster.local"
    )
    assert service_host == SERVER_DNS_NAME

    server = _one("certificates.yaml", "Certificate", "buildkitd-server")
    assert server["spec"]["dnsNames"] == [SERVER_DNS_NAME]
    assert server["spec"]["commonName"] == SERVER_DNS_NAME

    address_host = DEFAULT_BUILDKIT_ADDR.removeprefix("tcp://").rsplit(":", 1)[0]
    assert address_host in server["spec"]["dnsNames"]
    assert DEFAULT_BUILDKIT_ADDR in _text("certificates.yaml")
    assert DEFAULT_BUILDKIT_ADDR in _text("service.yaml")


@pytest.mark.parametrize("overlay", CONTROL_PLANE_OVERLAYS)
def test_cloud_overlays_dial_the_certified_address_with_the_client_secret(
    overlay: str,
) -> None:
    """The EKS and AKS control-plane overlays (WP4a, WP4b) must use this
    component's address, server name and client Secret."""

    path = REPOSITORY_ROOT / overlay
    if not path.exists():
        pytest.skip(f"{overlay} has not landed yet")
    text = path.read_text(encoding="utf-8")

    assert DEFAULT_BUILDKIT_ADDR in text
    assert CLIENT_TLS_SECRET in text
    if "RUDDER_BUILDKIT_TLS_SERVER_NAME" in text:
        assert SERVER_DNS_NAME in text

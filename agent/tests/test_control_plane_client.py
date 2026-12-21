"""The agent -> control plane contract: registration, heartbeat, and failures.

A small aiohttp app stands in for the control plane's ``/nodes`` router
(``control-plane/rudder_cp/routers/nodes.py``). It answers with whatever
statuses a test queues and records every request it receives.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from rudder_agent import main as agent_main
from rudder_agent.config import AgentSettings
from rudder_agent.control_plane_client import (
    ControlPlaneClient,
    ControlPlaneNodeUnknown,
    ControlPlaneRejected,
    ControlPlaneUnavailable,
)
from rudder_agent.docker_ops import DockerOps

SECRET = "a-long-unique-agent-secret"


@dataclass
class FakeControlPlane:
    """Records requests; answers each path from a queue, then 204."""

    statuses: dict[str, list[int]] = field(default_factory=dict)
    requests: list[tuple[str, str | None, dict[str, Any]]] = field(default_factory=list)
    heartbeat_seen: asyncio.Event = field(default_factory=asyncio.Event)

    async def handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.requests.append(
            (request.path, request.headers.get("X-Rudder-Agent-Secret"), body)
        )
        queued = self.statuses.get(request.path) or []
        status = queued.pop(0) if queued else 204
        if request.path == "/nodes/heartbeat" and status == 204:
            self.heartbeat_seen.set()
        if status == 204:
            return web.Response(status=204)
        return web.json_response({"detail": "Invalid agent secret"}, status=status)


@pytest.fixture
async def control_plane() -> AsyncIterator[tuple[FakeControlPlane, str]]:
    fake = FakeControlPlane()
    app = web.Application()
    app.router.add_post("/nodes/register", fake.handle)
    app.router.add_post("/nodes/heartbeat", fake.handle)
    server = TestServer(app)
    await server.start_server()
    try:
        yield fake, str(server.make_url("")).rstrip("/")
    finally:
        await server.close()


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_main, "REGISTER_RETRY_INITIAL_SECONDS", 0.0)
    monkeypatch.setattr(agent_main, "HEARTBEAT_INTERVAL_SECONDS", 0.01)


def _settings(url: str, secret: str = SECRET) -> AgentSettings:
    return AgentSettings(
        control_plane_url=url,
        shared_secret=secret,
        node_hostname="node-a",
        advertise_address="10.0.0.5",
        drain_seconds=0.0,
    )


async def _run_agent(
    ops: DockerOps, settings: AgentSettings, fatal: list[str]
) -> TestClient:
    client = TestClient(
        TestServer(agent_main.create_app(ops, settings, on_fatal=fatal.append))
    )
    await client.start_server()
    return client


async def test_registers_then_heartbeats_with_the_shared_secret(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    fake, url = control_plane
    fatal: list[str] = []
    agent = await _run_agent(ops, _settings(url), fatal)
    try:
        await asyncio.wait_for(fake.heartbeat_seen.wait(), timeout=5)
    finally:
        await agent.close()

    path, secret, register = fake.requests[0]
    assert path == "/nodes/register"
    assert secret == SECRET
    # Matches NodeRegistrationRequest in rudder_cp/schemas/nodes.py.
    assert set(register) == {"hostname", "ip_address", "cpu_total", "memory_total_mb"}
    assert register["hostname"] == "node-a"
    assert register["ip_address"] == "10.0.0.5"
    assert register["cpu_total"] > 0 and register["memory_total_mb"] > 0

    heartbeat = next(body for p, _, body in fake.requests if p == "/nodes/heartbeat")
    # Matches HeartbeatRequest in rudder_cp/schemas/nodes.py.
    assert set(heartbeat) == {"hostname", "containers"}
    assert heartbeat["hostname"] == "node-a"
    assert fatal == []


async def test_a_rejected_secret_stops_the_agent_with_an_actionable_message(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    fake, url = control_plane
    fake.statuses["/nodes/register"] = [401]
    fatal: list[str] = []
    agent = await _run_agent(ops, _settings(url), fatal)
    try:
        for _ in range(200):
            if fatal:
                break
            await asyncio.sleep(0.01)
    finally:
        await agent.close()

    assert len(fatal) == 1
    assert "RUDDER_AGENT_SHARED_SECRET" in fatal[0]
    assert "HTTP 401" in fatal[0]
    assert SECRET not in fatal[0]
    # No retry and no heartbeat after a rejection.
    assert [p for p, _, _ in fake.requests] == ["/nodes/register"]


async def test_registration_retries_while_the_control_plane_is_failing(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    fake, url = control_plane
    fake.statuses["/nodes/register"] = [503, 503]
    fatal: list[str] = []
    agent = await _run_agent(ops, _settings(url), fatal)
    try:
        await asyncio.wait_for(fake.heartbeat_seen.wait(), timeout=5)
    finally:
        await agent.close()

    paths = [p for p, _, _ in fake.requests]
    assert paths[:3] == ["/nodes/register"] * 3
    assert fatal == []


async def test_a_rejected_heartbeat_is_logged_and_does_not_stop_the_loop(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    fake, url = control_plane
    fake.statuses["/nodes/heartbeat"] = [401]
    fatal: list[str] = []
    agent = await _run_agent(ops, _settings(url), fatal)
    try:
        await asyncio.wait_for(fake.heartbeat_seen.wait(), timeout=5)
    finally:
        await agent.close()
    heartbeats = [p for p, _, _ in fake.requests if p == "/nodes/heartbeat"]
    assert len(heartbeats) >= 2
    assert fatal == []


async def test_unreachable_control_plane_names_the_url_setting(ops: DockerOps) -> None:
    client = ControlPlaneClient(_settings("http://127.0.0.1:9"), ops)
    try:
        with pytest.raises(ControlPlaneUnavailable) as raised:
            await client.register()
    finally:
        await client.close()
    assert "RUDDER_AGENT_CONTROL_PLANE_URL" in str(raised.value)


async def test_a_wrong_url_is_a_configuration_error(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    _, url = control_plane
    client = ControlPlaneClient(_settings(f"{url}/api"), ops)
    try:
        with pytest.raises(ControlPlaneRejected) as raised:
            await client.register()
    finally:
        await client.close()
    assert raised.value.status == 404
    assert "RUDDER_AGENT_CONTROL_PLANE_URL" in str(raised.value)


async def test_the_agent_tells_the_control_plane_which_setting_to_fix(
    ops: DockerOps,
) -> None:
    settings = _settings("http://127.0.0.1:9")
    client = TestClient(
        TestServer(agent_main.create_app(ops, settings)),
        headers={"X-Rudder-Agent-Secret": "wrong"},
    )
    await client.start_server()
    try:
        response = await client.get("/containers/anything")
        body = await response.json()
    finally:
        await client.close()
    assert response.status == 401
    assert body["code"] == "unauthorized"
    assert "RUDDER_AGENT_SHARED_SECRET" in body["message"]
    assert SECRET not in body["message"]


async def test_an_unknown_node_heartbeat_re_registers_and_keeps_heartbeating(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    """After a control-plane database reset the node must reappear."""
    fake, url = control_plane
    fake.statuses["/nodes/heartbeat"] = [404]
    fatal: list[str] = []
    agent = await _run_agent(ops, _settings(url), fatal)
    try:
        await asyncio.wait_for(fake.heartbeat_seen.wait(), timeout=5)
    finally:
        await agent.close()

    paths = [p for p, _, _ in fake.requests]
    assert paths[:4] == [
        "/nodes/register",
        "/nodes/heartbeat",  # 404: the control plane forgot this node
        "/nodes/register",
        "/nodes/heartbeat",
    ]
    reregister = fake.requests[2]
    assert reregister[1] == SECRET
    assert reregister[2]["hostname"] == "node-a"
    assert reregister[2]["cpu_total"] > 0
    assert fatal == []


async def test_re_registration_after_an_unknown_node_heartbeat_retries_with_backoff(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    fake, url = control_plane
    fake.statuses["/nodes/heartbeat"] = [404]
    fake.statuses["/nodes/register"] = [204, 503, 503]
    fatal: list[str] = []
    agent = await _run_agent(ops, _settings(url), fatal)
    try:
        await asyncio.wait_for(fake.heartbeat_seen.wait(), timeout=5)
    finally:
        await agent.close()

    paths = [p for p, _, _ in fake.requests]
    assert paths[:6] == [
        "/nodes/register",
        "/nodes/heartbeat",
        "/nodes/register",
        "/nodes/register",
        "/nodes/register",
        "/nodes/heartbeat",
    ]
    assert fatal == []


async def test_re_registration_rejected_secret_still_stops_the_agent(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    """A reset control plane with a different secret is a configuration error."""
    fake, url = control_plane
    fake.statuses["/nodes/heartbeat"] = [404]
    fake.statuses["/nodes/register"] = [204, 401]
    fatal: list[str] = []
    agent = await _run_agent(ops, _settings(url), fatal)
    try:
        for _ in range(200):
            if fatal:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
    finally:
        await agent.close()

    assert len(fatal) == 1
    assert "RUDDER_AGENT_SHARED_SECRET" in fatal[0]
    assert [p for p, _, _ in fake.requests] == [
        "/nodes/register",
        "/nodes/heartbeat",
        "/nodes/register",
    ]


async def test_heartbeat_404_is_reported_as_an_unknown_node(
    ops: DockerOps, control_plane: tuple[FakeControlPlane, str]
) -> None:
    fake, url = control_plane
    fake.statuses["/nodes/heartbeat"] = [404]
    client = ControlPlaneClient(_settings(url), ops)
    try:
        with pytest.raises(ControlPlaneNodeUnknown) as raised:
            await client.heartbeat()
    finally:
        await client.close()
    assert "node-a" in str(raised.value)
    assert SECRET not in str(raised.value)
    # Not a configuration error: the agent recovers by registering again.
    assert not isinstance(raised.value, ControlPlaneRejected)

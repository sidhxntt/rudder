"""Client for the agent to communicate with the control plane.

The agent calls exactly two control-plane endpoints, both authenticated with
the ``X-Rudder-Agent-Secret`` header (``RUDDER_AGENT_SHARED_SECRET``):

* ``POST /nodes/register``  ``{hostname, ip_address, cpu_total, memory_total_mb}``
* ``POST /nodes/heartbeat`` ``{hostname, containers: [ContainerState, ...]}``

Both answer ``204`` on success. Failures are raised as
:class:`ControlPlaneUnavailable` (worth retrying) or
:class:`ControlPlaneRejected` (a configuration problem that a retry cannot
fix), each with a message that names the setting to check. A heartbeat that
answers ``404`` raises :class:`ControlPlaneNodeUnknown`: the control plane has
no record of this node (for example after its database was reset), and the
agent fixes that by registering again.
"""

from __future__ import annotations

import logging
import os

import aiohttp

from .config import AgentSettings
from .docker_ops import DockerOps

log = logging.getLogger(__name__)

# A bounded per-request timeout so a hung control plane surfaces as a retryable
# failure instead of stalling registration or the heartbeat loop forever.
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)


class ControlPlaneError(Exception):
    """A control-plane call failed. ``str(exc)`` is safe to log: it never
    contains the shared secret."""


class ControlPlaneUnavailable(ControlPlaneError):
    """The control plane could not be reached or failed on its side (5xx)."""


class ControlPlaneRejected(ControlPlaneError):
    """The control plane refused the request. Retrying will not help until the
    agent's configuration changes."""

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class ControlPlaneNodeUnknown(ControlPlaneError):
    """A heartbeat was refused because the control plane has no record of this
    node. Registering again fixes it; no configuration change is needed."""


class ControlPlaneClient:
    def __init__(self, settings: AgentSettings, ops: DockerOps):
        self._settings = settings
        self._ops = ops
        self._session: aiohttp.ClientSession | None = None

    def _client(self) -> aiohttp.ClientSession:
        """Create the client inside an active aiohttp event loop."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"X-Rudder-Agent-Secret": self._settings.shared_secret},
                timeout=_REQUEST_TIMEOUT,
            )
        return self._session

    async def register(self) -> None:
        """Register the node with the control plane."""
        log.info("Registering with control plane at %s", self._settings.control_plane_url)
        await self._post(
            "/nodes/register",
            {
                "hostname": self._settings.node_hostname,
                "ip_address": self._settings.advertise_address,
                **_capacity(),
            },
        )
        log.info(
            "Registered node %r (advertised address %s)",
            self._settings.node_hostname,
            self._settings.advertise_address,
        )

    async def heartbeat(self) -> None:
        """Send a heartbeat to the control plane with the current node state."""
        containers = await self._ops.list_containers()
        try:
            await self._post(
                "/nodes/heartbeat",
                {
                    "hostname": self._settings.node_hostname,
                    "containers": [c.model_dump(mode="json") for c in containers],
                },
            )
        except ControlPlaneRejected as exc:
            if exc.status != 404:
                raise
            # Registration already proved the URL right, so a 404 here means
            # the control plane lost this node (for example its database was
            # reset). A wrong URL still fails at the next registration.
            raise ControlPlaneNodeUnknown(
                f"The control plane does not know node {self._settings.node_hostname!r} "
                "(HTTP 404 on heartbeat), for example because its database was reset. "
                "Registering again."
            ) from exc

    async def _post(self, path: str, payload: dict[str, object]) -> None:
        base = self._settings.control_plane_url.rstrip("/")
        url = f"{base}{path}"
        try:
            async with self._client().post(url, json=payload) as response:
                if response.status < 400:
                    return
                body = (await response.text())[:200]
                raise _classify(url, response.status, body)
        except aiohttp.ClientError as exc:
            raise ControlPlaneUnavailable(
                f"Could not reach the control plane at {url}: {exc or type(exc).__name__}. "
                "Check RUDDER_AGENT_CONTROL_PLANE_URL and that the control plane is running."
            ) from exc
        except TimeoutError as exc:
            raise ControlPlaneUnavailable(
                f"The control plane at {url} did not answer within "
                f"{_REQUEST_TIMEOUT.total:g}s. Check RUDDER_AGENT_CONTROL_PLANE_URL and that "
                "the control plane is running."
            ) from exc

    async def close(self) -> None:
        """Close the client session."""
        if self._session is not None:
            await self._session.close()


def _classify(url: str, status: int, body: str) -> ControlPlaneError:
    """Turn a non-2xx answer into an actionable error. Never includes the secret."""
    if status in (401, 403):
        return ControlPlaneRejected(
            f"The control plane at {url} rejected this agent's shared secret "
            f"(HTTP {status}). Set RUDDER_AGENT_SHARED_SECRET on this agent to exactly "
            "the value the control plane uses, then restart the agent.",
            status=status,
        )
    if status == 404:
        return ControlPlaneRejected(
            f"The control plane at {url} returned 404. Check that "
            "RUDDER_AGENT_CONTROL_PLANE_URL points at the Rudder API (for example "
            "http://control-plane:8000), not the web UI or a path below it.",
            status=status,
        )
    if status >= 500:
        return ControlPlaneUnavailable(
            f"The control plane at {url} failed with HTTP {status}: {body}"
        )
    return ControlPlaneRejected(
        f"The control plane at {url} rejected the request with HTTP {status}: {body}. "
        "Check RUDDER_AGENT_NODE_HOSTNAME and RUDDER_AGENT_ADVERTISE_ADDRESS.",
        status=status,
    )


def _capacity() -> dict[str, float | int]:
    """Return the agent host's schedulable CPU and memory without extra deps."""
    cpu_total = float(os.cpu_count() or 1)
    try:
        memory_total_mb = int(
            os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / (1024 * 1024)
        )
    except (AttributeError, OSError, ValueError):
        memory_total_mb = 1024
    return {"cpu_total": cpu_total, "memory_total_mb": max(memory_total_mb, 1)}

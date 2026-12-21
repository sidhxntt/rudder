"""Node agent.

D3(b): this is the real component, built in Phase 1 and running on localhost.
Phase 2 changes where it runs, not what it is. The control plane owns desired
state; this process owns actual state on one host and never makes placement
decisions, never reads the control plane database, and does no variable
resolution.

HTTP surface:
    GET    /healthz                      liveness
    POST   /containers                   create + start from a ContainerSpec
    GET    /containers/{id}              inspect actual state
    DELETE /containers/{id}              drain (D10) then stop + remove
    POST   /containers/{id}/health       run exactly ONE health probe

Errors are uniform `{code, message, details}` per the PRD API design rules.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import signal
from collections.abc import Callable
from typing import Any

import docker
import docker.errors
from aiohttp import web
from pydantic import ValidationError

from . import errors
from .config import AgentSettings
from .control_plane_client import (
    ControlPlaneClient,
    ControlPlaneError,
    ControlPlaneNodeUnknown,
    ControlPlaneRejected,
)
from .docker_ops import DockerOps
from .schemas import ComposeProjectRequest, ComposeUpRequest, ContainerSpec, HealthProbeRequest

log = logging.getLogger("rudder_agent")

OPS_KEY = web.AppKey("ops", DockerOps)
SETTINGS_KEY = web.AppKey("settings", AgentSettings)
CLIENT_KEY = web.AppKey("client", ControlPlaneClient)


def _error_response(err: errors.AgentError) -> web.Response:
    return web.json_response(err.body().model_dump(), status=err.status)


@web.middleware
async def error_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    """Every failure leaves this process in the uniform error shape. A container
    that does not exist is a 404, never a traceback."""
    try:
        return await handler(request)
    except errors.AgentError as exc:
        return _error_response(exc)
    except web.HTTPException as exc:
        if exc.status < 400:
            raise
        return _error_response(
            errors.AgentError(exc.status, _http_code(exc.status), exc.reason or "HTTP error")
        )
    except docker.errors.DockerException as exc:
        # Backstop: anything the ops layer failed to classify.
        log.exception("unclassified docker failure")
        return _error_response(errors.docker_error(str(exc)))
    except Exception as exc:
        log.exception("unhandled agent failure")
        return _error_response(
            errors.AgentError(500, "internal_error", f"{type(exc).__name__}: {exc}")
        )


@web.middleware
async def control_plane_auth_middleware(
    request: web.Request, handler: Any
) -> web.StreamResponse:
    """Require the shared secret for control-plane commands, not liveness."""
    if request.path != "/healthz":
        settings = request.app[SETTINGS_KEY]
        if not _secret_matches(request.headers.get("X-Rudder-Agent-Secret"), settings.shared_secret):
            return _error_response(
                errors.AgentError(
                    401,
                    "unauthorized",
                    "Invalid agent secret: X-Rudder-Agent-Secret does not match this node "
                    "agent's RUDDER_AGENT_SHARED_SECRET. Set the same value on the control "
                    "plane and every node agent.",
                )
            )
    return await handler(request)


def _secret_matches(sent: str | None, configured: str) -> bool:
    """Compare the shared secret in constant time.

    Timing must not reveal how much of a guessed secret was right. The values
    are compared as UTF-8 bytes because ``compare_digest`` raises on non-ASCII
    ``str``, and a request header is attacker input.

    A missing header never matches. An empty header still matches an empty
    configured secret: local Compose ships ``RUDDER_AGENT_SHARED_SECRET`` blank
    in ``.env.example`` for both the control plane and this agent, and that
    zero-config flow must keep working. Public installs cannot reach this case,
    because the control plane refuses to boot with an empty secret there.
    """
    if sent is None:
        return False
    return hmac.compare_digest(sent.encode("utf-8"), configured.encode("utf-8"))


def _http_code(status: int) -> str:
    return {404: "not_found", 405: "method_not_allowed", 400: "invalid_request"}.get(
        status, "http_error"
    )


async def _read_model(request: web.Request, model: type[Any]) -> Any:
    try:
        raw = await request.json()
    except ValueError as exc:
        raise errors.invalid_request(
            "Request body is not valid JSON", {"reason": str(exc)}
        ) from exc
    if not isinstance(raw, dict):
        raise errors.invalid_request("Request body must be a JSON object")
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise errors.invalid_request(
            f"Request body does not match {model.__name__}",
            {"errors": exc.errors(include_url=False, include_context=False)},
        ) from exc


# --------------------------------------------------------------------- handlers


async def healthz(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


async def create_container(request: web.Request) -> web.Response:
    spec: ContainerSpec = await _read_model(request, ContainerSpec)
    state = await request.app[OPS_KEY].create_and_start(spec)
    return web.json_response(state.model_dump(mode="json"), status=201)


async def get_container(request: web.Request) -> web.Response:
    container_id = request.match_info["container_id"]
    state = await request.app[OPS_KEY].inspect(container_id)
    return web.json_response(state.model_dump(mode="json"))


async def delete_container(request: web.Request) -> web.Response:
    container_id = request.match_info["container_id"]
    settings = request.app[SETTINGS_KEY]
    raw = request.query.get("drain_seconds")
    if raw is None:
        drain_seconds = settings.drain_seconds
    else:
        try:
            drain_seconds = float(raw)
        except ValueError as exc:
            raise errors.invalid_request(
                "drain_seconds must be a number", {"drain_seconds": raw}
            ) from exc
        if drain_seconds < 0:
            raise errors.invalid_request(
                "drain_seconds must not be negative", {"drain_seconds": raw}
            )
    result = await request.app[OPS_KEY].drain_and_remove(container_id, drain_seconds)
    return web.json_response(result.model_dump(mode="json"))


async def probe_container(request: web.Request) -> web.Response:
    container_id = request.match_info["container_id"]
    req: HealthProbeRequest = await _read_model(request, HealthProbeRequest)
    if "timeout_seconds" not in req.model_fields_set:
        # The control plane sends its own timeout; this host-local setting
        # covers a request that leaves it out.
        req = req.model_copy(
            update={"timeout_seconds": request.app[SETTINGS_KEY].probe_timeout_seconds}
        )
    result = await request.app[OPS_KEY].probe(container_id, req)
    return web.json_response(result.model_dump(mode="json"))


async def runtime_logs(request: web.Request) -> web.Response:
    container_id = request.match_info["container_id"]
    raw_limit = request.query.get("max_bytes", "65536")
    try:
        max_bytes = int(raw_limit)
    except ValueError as exc:
        raise errors.invalid_request("max_bytes must be an integer", {"max_bytes": raw_limit}) from exc
    if not 1 <= max_bytes <= 1_048_576:
        raise errors.invalid_request("max_bytes must be between 1 and 1048576", {"max_bytes": raw_limit})
    snapshot = await request.app[OPS_KEY].runtime_logs(container_id, max_bytes=max_bytes)
    return web.json_response(snapshot.model_dump())


async def runtime_metrics(request: web.Request) -> web.Response:
    metrics = await request.app[OPS_KEY].runtime_metrics(request.match_info["container_id"])
    return web.json_response(metrics.model_dump())


async def compose_up(request: web.Request) -> web.Response:
    payload: ComposeUpRequest = await _read_model(request, ComposeUpRequest)
    result = await request.app[OPS_KEY].compose_up(payload.project_name, payload.manifest)
    return web.json_response(result.model_dump(mode="json"))


async def compose_down(request: web.Request) -> web.Response:
    payload: ComposeProjectRequest = await _read_model(request, ComposeProjectRequest)
    result = await request.app[OPS_KEY].compose_down(payload.project_name)
    return web.json_response(result.model_dump(mode="json"))


async def compose_ps(request: web.Request) -> web.Response:
    project_name = request.match_info["project_name"]
    payload = ComposeProjectRequest(project_name=project_name)
    states = await request.app[OPS_KEY].compose_ps(payload.project_name)
    return web.json_response([state.model_dump(mode="json") for state in states])


# ------------------------------------------------------------------ app factory

# Registration retries a control plane that is still starting, then backs off
# to this ceiling. Heartbeats run on a fixed cadence once registered.
REGISTER_RETRY_INITIAL_SECONDS = 1.0
REGISTER_RETRY_MAX_SECONDS = 30.0
HEARTBEAT_INTERVAL_SECONDS = 5.0

# Called when the agent cannot work without a configuration change (the
# control plane rejected its secret). ``main()`` installs one that stops the
# process with a non-zero exit; ``create_app`` defaults to logging only, so a
# test server is never torn down from under the test.
FatalHandler = Callable[[str], None]
FATAL_KEY = web.AppKey("fatal", FatalHandler)  # type: ignore[arg-type]
REGISTER_TASK_KEY = web.AppKey("register_task", "Task[None]")

# Shipped placeholder values the agent accepts but warns about. Mirrors the
# control plane's UNSAFE_SECRET_VALUES entry for RUDDER_AGENT_SHARED_SECRET.
_PLACEHOLDER_SECRETS = frozenset({"", "secret"})


def _log_fatal_only(message: str) -> None:
    log.error("%s", message)


async def register_with_backoff(app: web.Application) -> bool:
    """Register, retrying while the control plane is unreachable or failing.

    Returns ``True`` once registered. A rejected secret or a wrong URL is a
    configuration error that no retry can fix, so it ends the agent through the
    fatal handler with a message that names the setting to change, and this
    returns ``False``. An unreachable or failing control plane is retried with
    capped exponential backoff, because in a fresh stack the agent can start
    before the API is ready.
    """
    client = app[CLIENT_KEY]
    delay = REGISTER_RETRY_INITIAL_SECONDS
    while True:
        try:
            await client.register()
            return True
        except ControlPlaneRejected as exc:
            app[FATAL_KEY](f"Node agent cannot register, stopping: {exc}")
            return False
        except ControlPlaneError as exc:
            log.warning("registration failed, retrying in %.0fs: %s", delay, exc)
        except Exception:
            log.exception("unexpected registration failure, retrying in %.0fs", delay)
        await asyncio.sleep(delay)
        delay = min(delay * 2, REGISTER_RETRY_MAX_SECONDS)


async def heartbeat_background_task(app: web.Application) -> None:
    """Send heartbeats to the control plane on a fixed cadence.

    A heartbeat the control plane answers with 404 names a node it has no
    record of (for example after its database was reset). The agent registers
    again through the same backoff path, then keeps heartbeating. Any other
    failure is logged and the loop continues.
    """
    client = app[CLIENT_KEY]
    while True:
        try:
            await client.heartbeat()
        except ControlPlaneNodeUnknown as exc:
            log.warning("%s", exc)
            if not await register_with_backoff(app):
                return
            # Fall through to the normal interval, so a control plane that
            # keeps forgetting the node cannot turn this into a tight loop.
        except ControlPlaneError as exc:
            log.warning("heartbeat failed: %s", exc)
        except Exception:
            log.exception("unhandled exception in heartbeat")
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)


async def register_then_heartbeat(app: web.Application) -> None:
    """Register (retrying while the control plane is unreachable), then heartbeat."""
    if await register_with_backoff(app):
        await heartbeat_background_task(app)


async def on_startup(app: web.Application) -> None:
    """Start registration and the heartbeat loop without blocking the server.

    The HTTP surface comes up first so the control plane can reach the agent as
    soon as registration succeeds.
    """
    settings = app[SETTINGS_KEY]
    if settings.shared_secret.strip() in _PLACEHOLDER_SECRETS:
        log.warning(
            "RUDDER_AGENT_SHARED_SECRET is empty or the shipped placeholder. That is "
            "only acceptable for local development: anyone who can reach port %s can "
            "run containers on this host. Set a unique value (openssl rand -hex 32) "
            "on the control plane and every node agent.",
            settings.port,
        )
    app[REGISTER_TASK_KEY] = asyncio.create_task(register_then_heartbeat(app))


async def on_cleanup(app: web.Application) -> None:
    """Cancel registration/heartbeat and close the client session."""
    if REGISTER_TASK_KEY in app:
        app[REGISTER_TASK_KEY].cancel()
        try:
            await app[REGISTER_TASK_KEY]
        except asyncio.CancelledError:
            pass
    await app[CLIENT_KEY].close()


def create_app(
    ops: DockerOps,
    settings: AgentSettings | None = None,
    *,
    on_fatal: FatalHandler | None = None,
) -> web.Application:
    """Build the agent app around an injected DockerOps. Tests pass a fake
    Docker client through the constructor; nothing is monkeypatched."""
    app = web.Application(middlewares=[error_middleware, control_plane_auth_middleware])
    app[OPS_KEY] = ops
    app[SETTINGS_KEY] = settings or AgentSettings()
    app[CLIENT_KEY] = ControlPlaneClient(app[SETTINGS_KEY], app[OPS_KEY])
    app[FATAL_KEY] = on_fatal or _log_fatal_only

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    app.add_routes(
        [
            web.get("/healthz", healthz),
            web.post("/containers", create_container),
            web.get("/containers/{container_id}", get_container),
            web.delete("/containers/{container_id}", delete_container),
            web.post("/containers/{container_id}/health", probe_container),
            web.get("/containers/{container_id}/runtime-logs", runtime_logs),
            web.get("/containers/{container_id}/metrics", runtime_metrics),
            web.post("/compose/up", compose_up),
            web.post("/compose/down", compose_down),
            web.get("/compose/{project_name}/ps", compose_ps),
        ]
    )
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = AgentSettings()
    client = docker.from_env()
    ops = DockerOps(
        client,
        stop_timeout_seconds=settings.stop_timeout_seconds,
        compose_state_dir=settings.compose_state_dir,
    )
    failure: list[str] = []

    def stop_with_error(message: str) -> None:
        # run_app turns SIGTERM into a graceful shutdown; the exit status is
        # set after it returns so a supervisor sees the failure.
        log.error("%s", message)
        failure.append(message)
        os.kill(os.getpid(), signal.SIGTERM)

    web.run_app(
        create_app(ops, settings, on_fatal=stop_with_error),
        host=settings.bind,
        port=settings.port,
    )
    if failure:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

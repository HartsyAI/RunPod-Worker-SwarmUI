"""RunPod Serverless handler for the Hartsy SwarmUI worker.

One job holds one worker. The `lease` action streams the worker's address and a fresh access token as
its first output, then keeps running while SwarmUI is in use. It returns on its own once the worker has
been idle for the lease's idle window, and RunPod then scales the worker down. Because a running lease
occupies its worker, a second lease queued while every worker is busy is real queue pressure, and
RunPod's autoscaler adds a worker for it, up to the endpoint's Max Workers.

Generations never pass through RunPod's queue. The client talks to SwarmUI directly at the worker's
proxy URL, through the base image's authenticated gateway, using the lease token.

Follows RunPod's worker template: heavy startup runs once at import, outside the handler, and the
handler is an async generator so its first output reaches the client through /stream while the job
keeps running (https://docs.runpod.io/serverless/workers/handler-functions).
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from typing import Any, AsyncGenerator, Optional

import runpod

from swarmui_worker import logs
from swarmui_worker.config import ConfigError, WorkerConfig
from swarmui_worker.supervisor import BACKENDS_ERRORED, BACKENDS_NONE, BackgroundSupervisor

WORKER_VERSION = os.environ.get("WORKER_VERSION", "dev")
PROTOCOL_VERSION = 2
"""Bumped whenever the lease output changes shape, so the client can refuse an incompatible worker."""

BACKEND_RECHECK_SECONDS = 2.0
"""How long a lease waits before believing a backend that just read as errored."""

log = logging.getLogger("runpod_worker")

SUPERVISOR: Optional[BackgroundSupervisor] = None
LEASE_OPEN = False
"""True from the moment a lease is opened until its token is revoked. While it is, nobody else is told what the lease's backend printed."""
POD_ID = os.environ.get("RUNPOD_POD_ID", "")


def public_url(pod_id: str, port: int) -> str:
    """The worker's address through RunPod's HTTP proxy."""
    return f"https://{pod_id}-{port}.proxy.runpod.net"


def _number(value: Any) -> Optional[float]:
    """A numeric job input, or None if absent or not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _error(message: str, error_id: str) -> dict[str, Any]:
    return {"success": False, "error": message, "error_id": error_id}


async def handler(job: dict[str, Any]) -> AsyncGenerator[dict[str, Any], None]:
    """Routes a job by its `action` (default `lease`)."""
    job_input = job.get("input") or {}
    action = job_input.get("action", "lease")
    if SUPERVISOR is None:
        yield _error("The worker is not initialized.", "worker_not_ready")
        return
    if action == "lease":
        async for output in _lease(job):
            yield output
    elif action == "health":
        await SUPERVISOR.check_backends()
        report = SUPERVISOR.state_report()
        if LEASE_OPEN:
            # The error text is what SwarmUI printed during the lease, which only the lease's holder may see.
            report["backends"] = {**report["backends"], "error": ""}
        yield {"success": True, "worker_id": POD_ID, "version": WORKER_VERSION, "protocol": PROTOCOL_VERSION, **report}
    else:
        yield _error(f"Unknown action '{action}'. This worker supports 'lease' and 'health'.", "unknown_action")


async def _lease(job: dict[str, Any]) -> AsyncGenerator[dict[str, Any], None]:
    global LEASE_OPEN
    requested_at = time.monotonic()
    assert SUPERVISOR is not None
    config = SUPERVISOR.config
    job_input = job.get("input") or {}
    # The client's own idle and lease settings, clamped by the supervisor to safe bounds.
    requested = (_number(job_input.get("idle_seconds")), _number(job_input.get("startup_grace_seconds")),
                 _number(job_input.get("max_lease_seconds")))
    idle, grace, cap = SUPERVISOR.lease_limits(*requested)
    if LEASE_OPEN:
        # Checked first: a busy worker's backend error text belongs to the lease that is using it.
        yield _error("A lease is already active on this worker", "lease_busy")
        return
    # SwarmUI answering says nothing about its backends. A worker whose backend failed to start (a GPU
    # driver it cannot use, say) would take the lease and then fail every generation, so it refuses the
    # lease with the reason. A backend that is still loading is fine: the client waits for it.
    backends = await SUPERVISOR.check_backends()
    if backends.status == BACKENDS_ERRORED:
        # One errored reading can be a backend restarting; the worker's own start-up wants two in a row too.
        await asyncio.sleep(BACKEND_RECHECK_SECONDS)
        backends = await SUPERVISOR.check_backends()
    if backends.status == BACKENDS_ERRORED:
        yield _error("This worker's SwarmUI backend failed to start"
                     + (f": {backends.error}" if backends.error else ". The worker's log has the reason."), "backend_failed")
        return
    if backends.status == BACKENDS_NONE:
        yield _error("This worker's SwarmUI has no backend, so it cannot generate.", "backend_failed")
        return
    report = SUPERVISOR.state_report()
    if os.environ.get("SWARMUI_REQUIRE_MODEL_FILES", "").lower() in ("true", "1") and not report["models"]["files"]:
        yield _error("This endpoint requires preinstalled models, but the worker found no model files. Check its volume and model root.", "models_missing")
        return
    try:
        lease = await SUPERVISOR.begin_lease()
    except RuntimeError as ex:
        # Worker concurrency is 1, so this only happens if RunPod ever hands a busy worker a second job.
        yield _error(str(ex), "lease_busy")
        return
    LEASE_OPEN = True
    opened_at = time.monotonic()
    log.info("Lease %d ready after %.3fs of preflight, model files %d", lease.lease_number, opened_at - requested_at, report["models"]["files"])
    ended = False
    try:
        yield {
            "success": True,
            "public_url": public_url(POD_ID, config.public_port),
            "token": lease.token,
            "worker_id": POD_ID,
            "lease": lease.lease_number,
            "version": WORKER_VERSION,
            "protocol": PROTOCOL_VERSION,
            "idle_seconds": idle,
            "startup_grace_seconds": grace,
            "max_lease_seconds": cap,
            # What the worker can do: "models" (where they come from, how many) and "backends" (their state).
            # The same object from every provider's worker; see SwarmUI-Worker-Base.
            **report,
        }
        reason = await SUPERVISOR.wait_for_release(*requested)
        # Revoke before reporting the release: a generator pauses at each yield, so revoking after it
        # would leave the token valid until RunPod resumes the generator, if it ever does.
        ended = True
        await _revoke()
        yield {"success": True, "released": True, "reason": reason}
    finally:
        # Cancellation and errors land here.
        if not ended:
            await _revoke()
        log.info("Lease %d for job %s finished after %.3fs", lease.lease_number, job.get("id", "?"), time.monotonic() - opened_at)


async def _revoke() -> None:
    """Ends the lease, finishing the revocation before any cancellation of this task goes through."""
    assert SUPERVISOR is not None
    global LEASE_OPEN
    task = asyncio.ensure_future(SUPERVISOR.end_lease())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # A bare shield would let the cancellation through while the token is still valid.
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                pass
        if not task.cancelled() and task.exception() is not None:
            log.error("Revoking the lease token failed: %s", task.exception())
        raise
    finally:
        if task.done():
            LEASE_OPEN = False


def main() -> int:
    global SUPERVISOR
    try:
        config = WorkerConfig.from_env()
    except ConfigError as ex:
        logs.setup()
        log.error("Invalid configuration: %s", ex)
        return 2
    logs.setup(config.log_level, config.log_json)
    if config.token:
        # A fixed token would let a finished lease's holder reach the next lease on this worker.
        log.error("SWARMUI_WORKER_CONFIG must not have a worker_token on serverless workers; each lease gets its own")
        return 2
    if not POD_ID:
        log.error("RUNPOD_POD_ID is not set; this handler only runs on RunPod Serverless")
        return 2
    SUPERVISOR = BackgroundSupervisor(config)
    try:
        started_at = time.monotonic()
        SUPERVISOR.start()
        log.info("Worker supervisor initialized in %.3fs", time.monotonic() - started_at)
        runpod.serverless.start({"handler": handler, "return_aggregate_stream": True})
    finally:
        SUPERVISOR.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

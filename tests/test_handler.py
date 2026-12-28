"""Handler tests with a fake supervisor. `runpod` is stubbed, so no SDK or GPU is needed."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import types
from dataclasses import dataclass

import pytest

sys.modules.setdefault("runpod", types.SimpleNamespace(serverless=types.SimpleNamespace(start=lambda cfg: None)))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
handler_mod = importlib.import_module("handler")


@dataclass
class FakeLease:
    token: str
    lease_number: int


class FakeConfig:
    public_port = 7801
    idle_seconds = 120.0
    max_seconds = 3600.0


@dataclass
class FakeBackends:
    status: str = "running"
    error: str = ""


class FakeSupervisor:
    def __init__(self, release_after: float = 0.0, busy: bool = False):
        self.config = FakeConfig()
        self.release_after = release_after
        self.busy = busy
        self.began = 0
        self.ended = 0
        self.end_delay = 0.0
        self.backends = FakeBackends()
        self.backend_checks = 0
        self.then: list[FakeBackends] = []

    async def check_backends(self) -> FakeBackends:
        self.backend_checks += 1
        if self.then:
            self.backends = self.then.pop(0)
        return self.backends

    def state_report(self) -> dict:
        return {"models": {"status": "ready", "root": "/runpod-volume/Models", "files": 3, "hidden_baked_files": 0, "detail": ""},
                "backends": {"status": self.backends.status, "backends": [], "error": self.backends.error}}

    async def begin_lease(self) -> FakeLease:
        if self.busy:
            raise RuntimeError("A lease is already active on this worker")
        self.began += 1
        return FakeLease(token="tok-" + "x" * 40, lease_number=self.began)

    def lease_limits(self, idle=None, grace=None, cap=None):
        self.requested = (idle, grace, cap)
        return (idle or 120.0, grace or 600.0, cap or 3600.0)

    async def wait_for_release(self, idle=None, grace=None, cap=None) -> str:
        self.waited_with = (idle, grace, cap)
        await asyncio.sleep(self.release_after)
        return "idle"

    async def end_lease(self) -> None:
        await asyncio.sleep(self.end_delay)
        self.ended += 1


@pytest.fixture
def fake(monkeypatch):
    sup = FakeSupervisor()
    monkeypatch.setattr(handler_mod, "SUPERVISOR", sup)
    monkeypatch.setattr(handler_mod, "POD_ID", "abc123")
    monkeypatch.setattr(handler_mod, "BACKEND_RECHECK_SECONDS", 0.0)
    monkeypatch.setattr(handler_mod, "LEASE_OPEN", False)
    return sup


async def collect(job) -> list:
    return [out async for out in handler_mod.handler(job)]


def test_lease_streams_address_then_release(fake):
    outputs = asyncio.run(collect({"id": "j1", "input": {"action": "lease"}}))
    first, last = outputs
    assert first["success"] and first["public_url"] == "https://abc123-7801.proxy.runpod.net"
    assert first["token"].startswith("tok-") and first["worker_id"] == "abc123"
    assert first["protocol"] == handler_mod.PROTOCOL_VERSION
    assert last == {"success": True, "released": True, "reason": "idle"}
    assert fake.began == 1 and fake.ended == 1


@pytest.mark.parametrize("required", ["true", "1", "false", ""])
def test_required_models_checked_before_opening_the_lease(fake, monkeypatch, required):
    monkeypatch.setenv("SWARMUI_REQUIRE_MODEL_FILES", required)
    report = fake.state_report()
    report["models"]["files"] = 0
    monkeypatch.setattr(fake, "state_report", lambda: report)
    first = asyncio.run(collect({"input": {"action": "lease"}}))[0]
    if required in ("true", "1"):
        assert first["error_id"] == "models_missing"
        assert fake.began == 0 and fake.ended == 0
    else:
        assert first["success"] and fake.ended == 1


def test_lease_reports_the_workers_models_and_backends(fake):
    first = asyncio.run(collect({"input": {"action": "lease"}}))[0]
    assert first["models"] == {"status": "ready", "root": "/runpod-volume/Models", "files": 3, "hidden_baked_files": 0, "detail": ""}
    assert first["backends"]["status"] == "running"
    # The state is read when the lease is asked for, not remembered from startup.
    assert fake.backend_checks == 1


def test_a_worker_whose_backend_failed_refuses_the_lease_and_says_why(fake):
    fake.backends = FakeBackends("errored", "CUDA driver 550 is older than the required 580")
    outputs = asyncio.run(collect({"input": {"action": "lease"}}))
    assert outputs == [{"success": False, "error_id": "backend_failed",
                        "error": "This worker's SwarmUI backend failed to start: CUDA driver 550 is older than the required 580"}]
    # No lease was opened, so there is no token to revoke.
    assert fake.began == 0 and fake.ended == 0
    fake.backends = FakeBackends("errored")
    assert "log has the reason" in asyncio.run(collect({"input": {"action": "lease"}}))[0]["error"]
    fake.backends = FakeBackends("none")
    assert asyncio.run(collect({"input": {"action": "lease"}}))[0]["error_id"] == "backend_failed"


def test_one_errored_reading_is_checked_again_before_refusing(fake):
    # A backend that is restarting reads as errored for a moment; the lease should not be lost to it.
    fake.then = [FakeBackends("errored", "restarting"), FakeBackends("running")]
    first = asyncio.run(collect({"input": {"action": "lease"}}))[0]
    assert first["success"] and first["backends"]["status"] == "running"
    assert fake.backend_checks == 2
    # Errored twice in a row is a failure.
    fake.then = [FakeBackends("errored", "a"), FakeBackends("errored", "b")]
    refused = asyncio.run(collect({"input": {"action": "lease"}}))[0]
    assert refused["error_id"] == "backend_failed" and refused["error"].endswith(": b")


def test_a_busy_worker_never_hands_its_backend_errors_to_someone_else(fake):
    async def body():
        gen = handler_mod.handler({"input": {"action": "lease"}})
        await gen.__anext__()
        # The holder's backend fails mid-lease.
        fake.backends = FakeBackends("errored", "secret from the holder's generation")
        second = await collect({"input": {"action": "lease"}})
        assert second == [{"success": False, "error": "A lease is already active on this worker", "error_id": "lease_busy"}]
        health = (await collect({"input": {"action": "health"}}))[0]
        assert "secret" not in str(health) and health["backends"]["status"] == "errored"
        await gen.aclose()
        await asyncio.sleep(0.05)  # the inner generator is finalized by the event loop
        assert handler_mod.LEASE_OPEN is False
    asyncio.run(body())


@pytest.mark.parametrize("state", ["loading", "unknown"])
def test_a_backend_that_is_still_loading_does_not_block_the_lease(fake, state):
    fake.backends = FakeBackends(state)
    first = asyncio.run(collect({"input": {"action": "lease"}}))[0]
    assert first["success"] and first["backends"]["status"] == state


def test_lease_is_the_default_action(fake):
    outputs = asyncio.run(collect({"input": {}}))
    assert outputs[0]["public_url"].startswith("https://abc123-")


def test_cancelled_lease_still_revokes_token(fake):
    fake.release_after = 3600

    async def body():
        gen = handler_mod.handler({"input": {"action": "lease"}})
        first = await gen.__anext__()
        assert first["success"]
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(body())
    assert fake.ended == 1


def test_repeated_cancellation_waits_for_revocation(fake):
    fake.release_after = 3600
    fake.end_delay = 0.2

    async def body():
        gen = handler_mod.handler({"input": {"action": "lease"}})
        await gen.__anext__()
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        # Cancelled again while the token is being revoked.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fake.ended == 1

    asyncio.run(body())


def test_busy_worker_refuses_second_lease(fake):
    fake.busy = True
    outputs = asyncio.run(collect({"input": {"action": "lease"}}))
    assert outputs == [{"success": False, "error": "A lease is already active on this worker", "error_id": "lease_busy"}]
    assert fake.ended == 0


def test_health_and_unknown_action(fake):
    health = asyncio.run(collect({"input": {"action": "health"}}))[0]
    assert fake.backend_checks == 1  # health reads the backends' state now, not the one remembered from startup
    assert health["success"] and health["worker_id"] == "abc123"
    assert health["backends"]["status"] == "running" and health["models"]["files"] == 3
    unknown = asyncio.run(collect({"input": {"action": "wakeup"}}))[0]
    assert unknown["error_id"] == "unknown_action"


def test_not_initialized(monkeypatch):
    monkeypatch.setattr(handler_mod, "SUPERVISOR", None)
    out = asyncio.run(collect({"input": {"action": "lease"}}))[0]
    assert out["error_id"] == "worker_not_ready"


def test_main_refuses_fixed_token_and_missing_pod_id(monkeypatch, capsys):
    monkeypatch.setenv("SWARMUI_WORKER_CONFIG", '{"worker_token": "%s"}' % ("y" * 48))
    monkeypatch.setattr(handler_mod, "POD_ID", "abc123")
    assert handler_mod.main() == 2
    assert "must not have a worker_token" in capsys.readouterr().err
    # A config without a token is fine on serverless, so this gets as far as the missing pod ID.
    monkeypatch.setenv("SWARMUI_WORKER_CONFIG", '{"public_port": 7801}')
    monkeypatch.setattr(handler_mod, "POD_ID", "")
    assert handler_mod.main() == 2
    assert "RUNPOD_POD_ID is not set" in capsys.readouterr().err


def test_lease_passes_client_limits_to_the_supervisor(fake):
    outputs = asyncio.run(collect({"input": {"action": "lease", "idle_seconds": 300, "startup_grace_seconds": 900,
                                             "max_lease_seconds": 1800, "bogus": "x"}}))
    assert fake.waited_with == (300.0, 900.0, 1800.0)
    assert outputs[0]["idle_seconds"] == 300.0 and outputs[0]["max_lease_seconds"] == 1800.0


def test_non_numeric_limits_are_ignored(fake):
    asyncio.run(collect({"input": {"action": "lease", "idle_seconds": "300", "max_lease_seconds": True}}))
    assert fake.waited_with == (None, None, None)


def test_token_is_revoked_before_the_release_is_reported(fake):
    async def body():
        gen = handler_mod.handler({"input": {"action": "lease"}})
        await gen.__anext__()
        released = await gen.__anext__()
        assert released["released"]
        # The consumer has the release result without resuming the generator again: it must already be revoked.
        assert fake.ended == 1
        await gen.aclose()
        assert fake.ended == 1
    asyncio.run(body())

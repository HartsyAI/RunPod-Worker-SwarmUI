"""Runs one real lease through the handler inside the image, on CPU.

RunPod's own `--test_input` mode calls the handler once and never iterates a generator, so it cannot
exercise a lease. This drives the handler exactly as the SDK's streaming path does, and checks the
security properties end to end: the lease token opens the gateway, no token is refused, the lease
releases itself, and the token stops working the moment it does. It also checks the lease says what
the worker can do: its backends and its models.

With SMOKE_EXPECT=backend_failed it checks the opposite case instead: a worker whose backend failed to
start refuses the lease and says why. The image as shipped is that worker on a machine with no GPU.

Run inside the image: docker run -i --entrypoint /opt/worker/venv/bin/python <image> - < lease_smoke.py
"""

import asyncio
import hashlib
import os
import secrets
import sys
from pathlib import Path

import aiohttp

sys.path.insert(0, "/opt/worker")
import handler as h  # noqa: E402
from swarmui_worker import logs  # noqa: E402
from swarmui_worker.config import WorkerConfig  # noqa: E402
from swarmui_worker.supervisor import BackgroundSupervisor  # noqa: E402

EXPECT = os.environ.get("SMOKE_EXPECT", "lease")
EXPECT_MODEL_FILES = int(os.environ.get("SMOKE_EXPECT_MODEL_FILES", "0"))


async def status(session: aiohttp.ClientSession, url: str, token: str = "") -> int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with session.post(url + "/API/GetNewSession", json={}, headers=headers) as r:
        return r.status


async def prepare_fixture(config: WorkerConfig, session: aiohttp.ClientSession, base: str, headers: dict,
                          session_id: str) -> Path:
    """Publish the tiny fixture only after the running worker asks for it. No provider or network storage."""
    data = (Path(config.model_root) / "Stable-Diffusion/smoke-fixture.safetensors").read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    name = "prepared-smoke.safetensors"
    target = Path(config.shadow_root) / "Lora" / name
    cache = Path(config.model_cache_root)
    cache.mkdir()
    request = {"id": secrets.token_hex(16), "files": [
        {"type": "LoRA", "name": name, "sha256": digest, "size": len(data)}
    ]}
    url = base + "/worker/prepare-models"
    async with session.post(url, json=request) as response:
        assert response.status == 401, "preparation accepted without a lease"
    published = False
    while True:
        async with session.post(url, json=request, headers=headers) as response:
            assert response.status == 200, f"preparation returned HTTP {response.status}"
            result = await response.json()
        if result["state"] == "ready":
            break
        assert result["state"] == "pending", result.get("error")
        if not published and result.get("missing") == [digest]:
            assert not target.exists()
            (cache / digest).write_bytes(data)
            published = True
        await asyncio.sleep(.25)
    assert published and not target.is_symlink() and target.read_bytes() == data
    query = {"session_id": session_id, "subtype": "LoRA", "path": "", "depth": 1, "allowRemote": False}
    async with session.post(base + "/API/ListModels", json=query, headers=headers) as response:
        files = (await response.json(content_type=None))["files"]
    assert name in {item["name"] for item in files}, "prepared file missing from SwarmUI"
    return target


async def drive(config: WorkerConfig) -> None:
    base = f"http://127.0.0.1:{config.public_port}"
    gen = h.handler({"id": "smoke", "input": {"action": "lease"}})
    first = await gen.__anext__()
    if EXPECT == "backend_failed":
        assert not first["success"] and first["error_id"] == "backend_failed", first
        assert "token" not in first, "a refused lease handed out a token"
        async with aiohttp.ClientSession() as s:
            assert await status(s, base) == 401, "the gateway is open on a worker that refused its lease"
        print("LEASE REFUSAL SMOKE PASS:", first["error"], flush=True)
        return
    assert first["success"], first
    assert first["public_url"] == f"https://smoke-{config.public_port}.proxy.runpod.net", first
    assert first["backends"]["status"] == "running" and first["backends"]["backends"], first["backends"]
    if EXPECT_MODEL_FILES:
        assert first["models"]["status"] == "ready" and first["models"]["files"] == EXPECT_MODEL_FILES, first["models"]
    token = first["token"]
    prepared = None
    async with aiohttp.ClientSession() as s:
        assert await status(s, base, token) == 200, "lease token rejected"
        assert await status(s, base) == 401, "request without a token accepted"
        assert await status(s, base, "wrong") == 401, "wrong token accepted"
        if EXPECT_MODEL_FILES and config.shadow_models:
            headers = {"Authorization": f"Bearer {token}"}
            async with s.post(base + "/API/GetNewSession", json={}, headers=headers) as response:
                session_id = (await response.json(content_type=None))["session_id"]
            async with s.post(base + "/API/ListServerSettings", json={"session_id": session_id}, headers=headers) as response:
                settings = (await response.json(content_type=None))["settings"]
            metadata = settings["metadata"]["value"]
            assert metadata["imagemetadataincludemodelhash"]["value"] is False, "cold workers hash linked checkpoints"
            assert metadata["editmetadatawritejson"]["value"] is True, "cold workers rewrite linked checkpoints"
            prepared = await asyncio.wait_for(prepare_fixture(config, s, base, headers, session_id), 45)
        # Leave the authenticated generation socket silent before the first request. The
        # real gateway should emit a control frame without creating a job or extending the lease.
        async with s.ws_connect(base + "/API/GenerateText2ImageWS", headers={"Authorization": f"Bearer {token}"},
                                autoping=False) as socket:
            frame = await socket.receive(timeout=30)
            assert frame.type == aiohttp.WSMsgType.PING, f"no worker heartbeat, frame type {frame.type}"
            await socket.pong(frame.data)
            print("LEASE HEARTBEAT PASS", flush=True)
    last = await gen.__anext__()
    assert last.get("released") and last["reason"] == "startup_grace_expired", last
    if prepared:
        assert not prepared.exists(), "prepared model survived the lease"
        assert (Path(config.model_root) / "Stable-Diffusion/smoke-fixture.safetensors").is_file()
        print("LEASE MODEL PREPARATION PASS", flush=True)
    async with aiohttp.ClientSession() as s:
        assert await status(s, base, token) == 401, "token still works after the lease ended"
    print("LEASE SMOKE PASS", flush=True)


def main() -> None:
    config = WorkerConfig.from_env()
    logs.setup(config.log_level, as_json=False)
    h.POD_ID = "smoke"
    h.SUPERVISOR = BackgroundSupervisor(config)
    h.SUPERVISOR.start()
    try:
        asyncio.run(drive(config))
    finally:
        h.SUPERVISOR.stop()


if __name__ == "__main__":
    main()

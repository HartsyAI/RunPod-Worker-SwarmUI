#!/usr/bin/env bash
# CPU smoke test for a built RunPod worker image. Usage: tests/smoke/smoke.sh <image>
#   1. The entrypoint picks the models by the worker config's volume_path, and stops on an invalid config.
#   2. Serverless: drives one real lease through the handler (tests/smoke/lease_smoke.py): the lease
#      token opens the gateway, no token is refused, the token dies when the lease releases, and the
#      lease reports the worker's backends and the models on its volume.
#   3. Serverless, as shipped: this runner has no GPU, so the image's backend cannot start. The worker
#      must refuse the lease and say why, not hand out a worker that cannot generate.
#   4. Pod: starts standalone mode and checks the gateway refuses requests without the token.
#
# The runner has no GPU, so a real generation is never part of this test.
set -euo pipefail

IMAGE="$1"
LOG=smoke-container.log
: > "$LOG"
BACKEND="$(docker inspect -f '{{ index .Config.Labels "ai.hartsy.swarmui.backend" }}' "$IMAGE")"
MODELS="$(mktemp -d)"
NAME="swarmui-rp-smoke-$$"

cleanup() {
    if docker inspect "$NAME" > /dev/null 2>&1; then
        docker logs "$NAME" >> "$LOG" 2>&1 || true
    fi
    docker rm -f "$NAME" > /dev/null 2>&1 || true
    rm -rf "$MODELS"
}
trap cleanup EXIT

fail() {
    echo "SMOKE FAIL: $*" >&2
    exit 1
}

[ "$BACKEND" = comfyui ] || [ "$BACKEND" = hartsyinference ] || fail "the image does not say which backend it has (label ai.hartsy.swarmui.backend: '$BACKEND')"

echo "== Worker config in the entrypoint =="
# An unknown mode stops the entrypoint right after it has picked the models.
entrypoint() {
    # entrypoint <worker config JSON> [docker run options...]: the entrypoint's output for that config.
    local config="$1"
    shift
    docker run --rm "$@" -e SWARM_MODE=none -e SWARMUI_WORKER_CONFIG="$config" "$IMAGE" 2>&1 || true
}
out="$(entrypoint '{"volume_path":"/data"}' --tmpfs /data/Models)"
echo "$out" >> "$LOG"
grep -qF "models: /data/Models" <<< "$out" || fail "the entrypoint did not use the config's volume_path"
out="$(entrypoint '{"volume_path":"/data/Models"}' --tmpfs /data/Models)"
echo "$out" >> "$LOG"
grep -qF "models: /data/Models" <<< "$out" || fail "a volume_path that is the Models folder itself was not used as it is"
# A configured path with no models is used and reported. The image must not go and find another one.
out="$(entrypoint '{"volume_path":"/data"}' --tmpfs /data --tmpfs /workspace/Models)"
echo "$out" >> "$LOG"
grep -qF "models: /data" <<< "$out" || fail "a configured volume path with no Models folder was replaced by another path"
grep -qF "holds no Models folder" <<< "$out" || fail "a configured volume path with no Models folder was not reported"
out="$(entrypoint '{}' --tmpfs /workspace/Models)"
echo "$out" >> "$LOG"
grep -qF "models: /workspace/Models" <<< "$out" || fail "the usual mount points were not searched when no volume path is configured"
out="$(entrypoint '{"unknown":1}')"
echo "$out" >> "$LOG"
grep -qF "Invalid configuration: SWARMUI_WORKER_CONFIG" <<< "$out" || fail "an invalid config was not reported"
grep -qF "starting in" <<< "$out" && fail "the entrypoint carried on with an invalid config"

# A real, tiny safetensors file, so the worker counts it as a model.
mkdir -p "$MODELS/Models/Stable-Diffusion"
python3 - "$MODELS/Models/Stable-Diffusion/smoke-fixture.safetensors" << 'EOF'
import json, struct, sys
header = json.dumps({"__metadata__": {}, "w": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]}}).encode()
header += b" " * (-len(header) % 8)
with open(sys.argv[1], "wb") as f:
    f.write(struct.pack("<Q", len(header)) + header + b"\0\0\0\0")
EOF
chmod -R a+rX "$MODELS"

echo "== Serverless lease =="
# The image ships its backend in its GPU form; this lease runs it in the CPU form the build's own boot uses.
# shellcheck disable=SC2016
out="$(docker run --rm -i -e SWARMUI_STARTUP_GRACE_SECONDS=10 -e SWARMUI_POLL_INTERVAL=1 \
    -v "$MODELS:/runpod-volume:ro" -e SWARMUI_MODEL_ROOT=/runpod-volume/Models -e SMOKE_EXPECT_MODEL_FILES=1 \
    --entrypoint /bin/sh "$IMAGE" -c 'python3 /build/backends.py "$1" --prewarm && exec /opt/worker/venv/bin/python -' sh "$BACKEND" \
    < tests/smoke/lease_smoke.py 2>&1)" \
    || { echo "$out" >> "$LOG"; fail "lease smoke failed (see $LOG)"; }
echo "$out" >> "$LOG"
grep -q "LEASE SMOKE PASS" <<< "$out" || fail "lease smoke did not complete"

echo "== Serverless lease on a worker whose backend cannot start =="
out="$(docker run --rm -i -e SWARMUI_POLL_INTERVAL=1 -e SMOKE_EXPECT=backend_failed \
    --entrypoint /opt/worker/venv/bin/python "$IMAGE" - < tests/smoke/lease_smoke.py 2>&1)" \
    || { echo "$out" >> "$LOG"; fail "the lease was not refused on a worker with no GPU (see $LOG)"; }
echo "$out" >> "$LOG"
grep -q "LEASE REFUSAL SMOKE PASS" <<< "$out" || fail "lease refusal smoke did not complete"

echo "== Pod mode gateway =="
TOKEN="$(head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 48)"
# base64url without padding, as the Cloud Backends extension sends it.
CONFIG="$(printf '{"worker_token":"%s"}' "$TOKEN" | base64 | tr '+/' '-_' | tr -d '=\n')"
docker run -d --name "$NAME" -p 127.0.0.1:17802:7801 -e SWARMUI_WORKER_CONFIG="$CONFIG" "$IMAGE" > /dev/null
for _ in $(seq 1 180); do
    code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{}' \
        http://127.0.0.1:17802/API/GetNewSession || true)"
    [ "$code" = "200" ] && break
    sleep 5
done
[ "$code" = "200" ] || fail "pod-mode SwarmUI never answered through the gateway (HTTP $code)"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:17802/API/GetNewSession)"
[ "$code" = "401" ] || fail "pod mode accepted a request without the token (HTTP $code)"
# Read in full first: with pipefail, grep -q stopping at a match would fail the pipe and hide the leak.
logs="$(docker logs "$NAME" 2>&1)"
grep -qF -e "$TOKEN" -e "$CONFIG" <<< "$logs" && fail "the worker token appears in the container log"

echo "SMOKE PASS"

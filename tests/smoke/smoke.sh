#!/usr/bin/env bash
# CPU smoke test for a built RunPod worker image. Usage: tests/smoke/smoke.sh <image>
#   1. The worker picks its Models folder by the worker config's volume_path, or RunPod's mount points,
#      and stops on an invalid config.
#   2. Serverless: drives one real lease through the handler (tests/smoke/lease_smoke.py): the lease
#      token opens the gateway, no token is refused, the token dies when the lease releases, and the
#      lease reports the worker's backends and models. It also stages a fixture after startup.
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

echo "== Where the worker looks for its models =="
# What the worker will pick as its Models folder, asked of the image without starting the worker.
model_root() {
    # model_root <worker config JSON> [docker run options...]: prints the folder (nothing when there is none).
    # How it was chosen goes to model_root.why, kept apart so that an explanation is never read as the answer.
    local config="$1"
    shift
    docker run --rm "$@" -e SWARMUI_WORKER_CONFIG="$config" --entrypoint /opt/worker/venv/bin/python "$IMAGE" \
        -m swarmui_worker.startup model_root 2> model_root.why || true
    cat model_root.why >> "$LOG"
}
out="$(model_root '{"volume_path":"/data"}' --tmpfs /data/Models)"
echo "$out" >> "$LOG"
[ "$out" = "/data/Models" ] || fail "the worker config's volume_path was not used: '$out'"
out="$(model_root '{"volume_path":"/data/Models"}' --tmpfs /data/Models)"
echo "$out" >> "$LOG"
[ "$out" = "/data/Models" ] || fail "a volume_path that is the Models folder itself was not used as it is: '$out'"
# A configured volume with no Models folder (a new, empty one) is reported, and no other path stands in for it.
out="$(model_root '{"volume_path":"/data"}' --tmpfs /data --tmpfs /workspace/Models)"
echo "$out" >> "$LOG"
[ -z "$out" ] || fail "a configured volume path with no Models folder was replaced by another path: '$out'"
grep -qF "holds no Models folder" model_root.why || fail "a configured volume path with no Models folder was not reported"
# With no volume path, RunPod's own mount points are searched: serverless's first, then a pod's.
out="$(model_root '{}' --tmpfs /workspace/Models)"
echo "$out" >> "$LOG"
[ "$out" = "/workspace/Models" ] || fail "a pod's /workspace volume was not found: '$out'"
out="$(model_root '{}' --tmpfs /runpod-volume/Models --tmpfs /workspace/Models)"
echo "$out" >> "$LOG"
[ "$out" = "/runpod-volume/Models" ] || fail "a serverless worker's /runpod-volume was not found first: '$out'"

echo "== An invalid worker config stops the worker =="
set +e
out="$(docker run --rm -e SWARM_MODE=pod -e SWARMUI_WORKER_CONFIG='{"unknown":1}' "$IMAGE" 2>&1)"; code=$?
set -e
echo "$out" >> "$LOG"
grep -qF "Invalid configuration: SWARMUI_WORKER_CONFIG" <<< "$out" || fail "an invalid config was not reported"
[ $code -eq 2 ] || fail "the worker carried on with an invalid config (exit $code)"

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
out="$(docker run --rm -i -e SWARMUI_STARTUP_GRACE_SECONDS=35 -e SWARMUI_POLL_INTERVAL=1 \
    -e SWARMUI_MODEL_CACHE_ROOT=/tmp/smoke-model-cache \
    -v "$MODELS:/runpod-volume:ro" -e SWARMUI_MODEL_ROOT=/runpod-volume/Models -e SMOKE_EXPECT_MODEL_FILES=1 \
    --entrypoint /bin/sh "$IMAGE" -c 'python3 /build/backends.py "$1" --prewarm && exec /opt/worker/venv/bin/python -' sh "$BACKEND" \
    < tests/smoke/lease_smoke.py 2>&1)" \
    || { echo "$out" >> "$LOG"; fail "lease smoke failed (see $LOG)"; }
echo "$out" >> "$LOG"
grep -q "LEASE SMOKE PASS" <<< "$out" || fail "lease smoke did not complete"
grep -q "LEASE MODEL PREPARATION PASS" <<< "$out" || fail "lease did not prepare and clean up the model fixture"
grep -q "LEASE HEARTBEAT PASS" <<< "$out" || fail "no WebSocket heartbeat on the idle lease"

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

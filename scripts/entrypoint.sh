#!/usr/bin/env bash
# Starts the worker in the right mode for how RunPod launched this container.
#
#   serverless  RunPod sets RUNPOD_ENDPOINT_ID only for serverless workers. The job handler is the
#               foreground process, because that is what RunPod supervises; it starts SwarmUI itself.
#   pod         Anything else. The base image's standalone supervisor runs SwarmUI behind the
#               gateway with a fixed token (in SWARMUI_WORKER_CONFIG, set when the pod is created).
#
# Set SWARM_MODE=serverless or SWARM_MODE=pod to force a mode.
#
# Models live on the network volume. The worker finds them itself when it starts (see the base image's
# README): a volume_path in the worker config is the only place searched, and otherwise RunPod's usual
# mount points are, which the image names in SWARMUI_VOLUME_MOUNTS: /runpod-volume (serverless) and
# /workspace (pods). An invalid worker config stops the worker at that point, with the reason.
set -euo pipefail

MODE="${SWARM_MODE:-auto}"
if [ "$MODE" = "auto" ]; then
    if [ -n "${RUNPOD_ENDPOINT_ID:-}" ]; then MODE=serverless; else MODE=pod; fi
fi
echo "SwarmUI worker (RunPod) starting in '$MODE' mode"

case "$MODE" in
    serverless)
        exec /opt/worker/venv/bin/python -u /opt/worker/handler.py
        ;;
    pod)
        exec /opt/worker/venv/bin/python -u -m swarmui_worker
        ;;
    *)
        echo "SWARM_MODE must be 'serverless', 'pod', or 'auto' (got '$MODE')" >&2
        exit 1
        ;;
esac

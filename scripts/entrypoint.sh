#!/usr/bin/env bash
# Starts the worker in the right mode for how RunPod launched this container.
#
#   serverless  RunPod sets RUNPOD_ENDPOINT_ID only for serverless workers. The job handler is the
#               foreground process, because that is what RunPod supervises; it starts SwarmUI itself.
#   pod         Anything else. The base image's standalone supervisor runs SwarmUI behind the
#               gateway with a fixed token (in SWARMUI_WORKER_CONFIG, set when the pod is created).
#
# Set SWARM_MODE=serverless or SWARM_MODE=pod to force a mode.
set -euo pipefail

MODE="${SWARM_MODE:-auto}"
if [ "$MODE" = "auto" ]; then
    if [ -n "${RUNPOD_ENDPOINT_ID:-}" ]; then MODE=serverless; else MODE=pod; fi
fi

# Models live on the network volume. Serverless mounts it at /runpod-volume, pods usually at /workspace.
# The base image decides which folder to use, by one rule for every provider (see its README):
# a volume_path in the worker config is the only place searched; otherwise these two mount points are.
# Version 1 of this image installed SwarmUI onto the volume, so its models are under SwarmUI/Models;
# that layout is still found, and used unless it is empty and Models is not.
if [ -z "${SWARMUI_MODEL_ROOT:-}" ]; then
    # An invalid worker config stops the container here, with the reason. How the folder was chosen is logged.
    root="$(/opt/worker/venv/bin/python -m swarmui_worker.startup model_root /runpod-volume /workspace)"
    if [ -n "$root" ]; then export SWARMUI_MODEL_ROOT="$root"; fi
fi
echo "SwarmUI worker (RunPod) starting in '$MODE' mode; models: ${SWARMUI_MODEL_ROOT:-<image default, no volume found>}"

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

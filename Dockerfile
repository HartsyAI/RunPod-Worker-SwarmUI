# syntax=docker/dockerfile:1.7
#
# Hartsy SwarmUI worker for RunPod (Serverless and Pods).
# Everything provider-neutral (SwarmUI, the backend, the auth gateway, idle release) comes from
# SwarmUI-Worker-Base; this image adds only RunPod's SDK and handler.

ARG BASE_IMAGE=kalebbroo/swarmui-worker-base
ARG BASE_VERSION=1.0.0
ARG BACKEND=comfyui
# The base image to build on. The default is the release named above. CI passes this whole, by digest,
# so the image is built on exactly the base that was tested.
ARG BASE=${BASE_IMAGE}:${BASE_VERSION}-${BACKEND}
FROM ${BASE}

ARG VERSION=dev
ARG REVISION=unknown
ARG BASE
LABEL org.opencontainers.image.title="swarmui-worker-runpod" \
      org.opencontainers.image.description="Hartsy SwarmUI worker for RunPod Serverless and Pods" \
      org.opencontainers.image.vendor="Hartsy" \
      org.opencontainers.image.url="https://hartsy.ai" \
      org.opencontainers.image.source="https://github.com/HartsyAI/RunPod-Worker-SwarmUI" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      ai.hartsy.swarmui.provider="runpod" \
      ai.hartsy.swarmui.user="swarm"

# RunPod's SDK goes into the worker's venv, held to a lock file like the rest of it (locks/runpod.txt is the
# whole venv: the base image's packages and the SDK's).
COPY --chown=swarm:swarm requirements.txt /opt/worker/requirements.txt
COPY --chown=swarm:swarm locks/runpod.txt /build/locks/runpod.txt
RUN PIP_CONSTRAINT=/build/locks/runpod.txt /opt/worker/venv/bin/pip install --no-cache-dir -r /opt/worker/requirements.txt

COPY --chown=swarm:swarm src/handler.py /opt/worker/handler.py
COPY --chown=swarm:swarm scripts/entrypoint.sh /opt/worker/entrypoint.sh

# Adds this image's layer to the build manifest the base image started (/opt/worker/build-manifest.json).
RUN /opt/worker/venv/bin/python /build/write_manifest.py --provider runpod --version "$VERSION" --revision "$REVISION" \
      --set "base_image=$BASE"

# The SDK prints at DEBUG by default, which logs every streamed output, lease tokens included.
# SWARMUI_VOLUME_MOUNTS: where RunPod mounts a network volume (serverless, then pods). The worker looks for its
# models there when the worker config names no volume path.
ENV RUNPOD_LOG_LEVEL=INFO \
    WORKER_VERSION=${VERSION} \
    SWARMUI_VOLUME_MOUNTS=/runpod-volume:/workspace

ENTRYPOINT ["/usr/bin/tini", "--", "/bin/bash", "/opt/worker/entrypoint.sh"]

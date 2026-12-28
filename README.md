# SwarmUI Worker for RunPod

Run [SwarmUI](https://github.com/mcmonkeyprojects/SwarmUI) generations on RunPod GPUs, on demand. This image is the RunPod worker used by the [Cloud Backends](https://github.com/HartsyAI/SwarmUI-CloudBackends) SwarmUI extension. The extension starts workers when you generate, sends generations straight to them, and lets them shut themselves down when idle. Under load it scales out to as many workers as you allow.

It is built on [SwarmUI-Worker-Base](https://github.com/HartsyAI/SwarmUI-Worker-Base), which provides SwarmUI, the generation backend, an authenticated gateway, and idle release. This repo adds RunPod's SDK and job handler.

## Images

`kalebbroo/swarmui-worker-runpod:<version>-<backend>` on Docker Hub:

| Backend | Tag example | Notes |
|---|---|---|
| ComfyUI | `2.0.0-comfyui` | Full ComfyUI backend. The widest model support. |
| HartsyInference | `2.0.0-hartsyinference` | Hartsy's pure C# backend. A smaller image and a faster cold start. |

Pin a release version in production. A release is never rebuilt or replaced. `edge-<backend>` tracks `main`, `pr-<number>-<backend>` is a pull request's build and `rc-<version>-<backend>` is a release candidate; those three move, and are not for production.

What an image was built from, down to every Python package, is in the image:

```bash
docker run --rm --entrypoint cat kalebbroo/swarmui-worker-runpod:2.0.0-comfyui /opt/worker/build-manifest.json
```

**Extensions and custom nodes.** These images hold SwarmUI and one backend, with no SwarmUI extensions or ComfyUI custom nodes of your own. A worker ignores the settings of an extension it does not have, so the image generates without them and says nothing. Extensions and nodes on the network volume are not loaded.

## How it works

- **Serverless:** each worker is held by one **lease** job. The lease streams the worker's address and a fresh access token, then keeps running while SwarmUI is in use. Once no generation has run for the idle window, the lease ends and RunPod scales the worker down. When every worker is busy, another queued lease makes RunPod start a new worker, up to the endpoint's Max Workers.
- **Pods:** the worker runs until you stop the pod, behind the same gateway with a fixed token.
- **Security:** SwarmUI never listens on a public port. RunPod's proxy URL is public, so the gateway refuses any request without the current token. Serverless tokens are per lease and stop working the moment the lease ends.

## Serverless setup

1. **Network volume.** Create one in the data center you want, and put your models in `Models/` at its root: `Models/Stable-Diffusion`, `Models/Lora`, `Models/VAE`, and so on (SwarmUI's standard layout). Volumes from version 1 of this image (`SwarmUI/Models/`) are detected and used as they are. If a volume has both folders, `SwarmUI/Models` is used unless it holds no models and `Models` does; the worker's log says which it chose. Put everything a model needs on the volume (its text encoder and VAE too): what SwarmUI downloads on a worker is lost when the worker stops.
2. **Endpoint.** Create a **Queue**-type serverless endpoint from `kalebbroo/swarmui-worker-runpod:<version>-<backend>`:

   | Setting | Value |
   |---|---|
   | Container disk | 30 GB (ComfyUI) or 15 GB (HartsyInference) |
   | Expose HTTP ports | `7801` (under Container configuration). Without it RunPod's proxy cannot reach the worker: its address answers `404`. |
   | Network volume | the volume from step 1 |
   | GPU | 16 GB VRAM or more (24 GB for large models) |
   | CUDA version | 12.8 or newer for ComfyUI; **13.0 or newer for HartsyInference** (its GPU kernels need a CUDA 13 driver) |
   | Active workers | 0 (scales to zero) |
   | Max workers | the most workers you want running at once |
   | Execution timeout | above the lease limit, e.g. 4200 seconds for the default 3600-second lease |
   | Idle timeout | 5 seconds (the default; the lease already covers idle time) |
   | FlashBoot | on |
   | Environment | optional, see [Configuration](#configuration) |

3. **Cloud Backends.** In SwarmUI, add a **Cloud Backends** backend, enable RunPod Serverless, and enter the endpoint ID. Put your RunPod API key in User Settings. Set **Max Workers** on the card to how far it may scale (at most the endpoint's Max workers).

Then generate as usual. The first generation starts a worker. The next ones go straight to it while it's up.

## Pod setup

The Cloud Backends extension creates, starts, and stops pods for you (RunPod GPU Pods section of the card). It sets the pod's token and volume automatically.

To run one by hand: create a pod from the same image, attach your network volume, expose port **7801 as HTTP**, and set the environment variable `SWARMUI_WORKER_CONFIG` to `{"worker_token": "<token>"}`, where the token is a random value of at least 32 printable characters without spaces (plain JSON, or JSON encoded as base64url, which is what Cloud Backends sends). Connect SwarmUI to it with a **Swarm API** backend at `https://<pod-id>-7801.proxy.runpod.net`, with `AuthorizationHeader` set to `Bearer <token>`.

- **The volume.** On a pod RunPod mounts the network volume at `/workspace`; on serverless it is `/runpod-volume`. The worker looks in both.
- **A browser gets `401`.** Every request needs the `Authorization: Bearer` header, so opening the proxy address in a browser is refused. This is intended. To look at a pod's SwarmUI while debugging, add the environment variable `SWARMUI_WORKER_ALLOW_URL_LOGIN=1` and open `https://<pod-id>-7801.proxy.runpod.net/Text2Image?worker_token=<token>`, which sets a cookie. Leave it off otherwise.
- **Downloads do not stay.** Files SwarmUI downloads on a pod, including a model's companion files fetched the first time it is used, go to the worker's temporary model tree, not to the volume. They are gone when the pod is deleted. Put everything a model needs on the volume.
- **Cold start.** The first start on a host pulls the image: about 6 minutes for the ComfyUI image and under 2 for the HartsyInference one in our tests.
- **While SwarmUI starts**, requests get `503`.
- **Tested** on an RTX A4500 (ComfyUI) and an RTX PRO 4500 Blackwell (HartsyInference).

## Configuration

These are environment variables on the endpoint or pod. The defaults suit most setups. A pod runs until it is stopped: nothing in the image shuts a pod down when it is idle (the Cloud Backends extension stops the pods it starts).

| Variable | Default | Meaning |
|---|---|---|
| `SWARMUI_IDLE_SECONDS` | `120` | Serverless only. How long a worker may sit with no generation before it shuts down. Lower saves money; higher avoids cold starts between bursts. |
| `SWARMUI_REQUIRE_MODEL_FILES` | `false` | Set to `true` for endpoints that depend on preinstalled models. An empty model tree returns `models_missing` before a lease opens. This counts all model files, so check the required checkpoint and components separately. Leave off when models are downloaded after startup. |
| `SWARMUI_STARTUP_GRACE_SECONDS` | `600` | Serverless only. How long a new worker waits for its first generation. |
| `SWARMUI_MAX_LEASE_SECONDS` | `3600` | Serverless only. Longest a single lease lasts (`0` means no limit). It never interrupts a running generation: the lease ends at the next idle moment after the cap. Keep the endpoint's execution timeout above it. |
| `SWARMUI_MODEL_ROOT` | detected on the volume | The Models folder to use, exactly as given. Set it only to override the detection. |
| `SWARMUI_WORKER_CONFIG` | *(none)* | The [worker config](https://github.com/HartsyAI/SwarmUI-Worker-Base#worker-config), one JSON object: `worker_token`, `public_port` and `volume_path`. Pods need a `worker_token`. Serverless workers refuse to start with one, because each lease must get its own token. With a `volume_path`, only that path is searched for models (it can be the Models folder itself). If it holds no Models folder, the worker says so and uses the models in its image; it never uses another path instead. Without one, the volume is looked for at `/runpod-volume` and `/workspace`. |
| `SWARMUI_WORKER_ALLOW_URL_LOGIN` | `false` | Allow a one-time browser login with `?worker_token=...` (see Pod setup). For debugging only. |
| `SWARM_MODE` | `auto` | `serverless` or `pod`. Detected from `RUNPOD_ENDPOINT_ID`. |

The base image's full list is in the [SwarmUI-Worker-Base README](https://github.com/HartsyAI/SwarmUI-Worker-Base#configuration).

## Job API

The Cloud Backends extension is the intended client. The protocol, for reference:

- `{"input": {"action": "lease"}}` is an async job. Read `GET /v2/<endpoint>/stream/<job_id>`. The first output is `{"success": true, "public_url": ..., "token": ..., "worker_id": ..., "lease": ..., "version": ..., "protocol": 2, "idle_seconds": ..., "startup_grace_seconds": ..., "max_lease_seconds": ..., "models": {...}, "backends": {...}}`. `action` defaults to `lease`. Optional inputs `idle_seconds`, `startup_grace_seconds` and `max_lease_seconds` set the lease's limits: the first two are clamped to 5 to 3600 seconds, and the cap can only be lowered, to at least 60 seconds. The job completes with `{"released": true, "reason": ...}` when the lease ends (`idle`, `startup_grace_expired`, `max_lifetime`, `swarmui_unresponsive` or `swarmui_exited`). Cancelling the job ends the lease at once.
- `models` and `backends` say what the worker can do, in the [same shape from every provider's worker](https://github.com/HartsyAI/SwarmUI-Worker-Base#building-a-provider-image). `models.status` is `ready`, `empty`, `no_model_root` or `failed`, with the folder, the number of model files, and how many models baked into the image a volume is hiding. `backends.status` is `running`, `loading` or `unknown` (SwarmUI did not answer the check) in a lease reply; `health` can also report `errored` and `none`. `backends.backends` lists each backend's `id`, `type` and `status`, and `backends.error` is SwarmUI's last error text.
- A worker whose backend failed to start refuses the lease: the job ends as failed, with the message "This worker's SwarmUI backend failed to start" and SwarmUI's own error where there is one (a GPU driver the backend cannot use, for example), or ". The worker's log has the reason." when there is none. A SwarmUI with no backend says "This worker's SwarmUI has no backend, so it cannot generate." An errored reading is checked once more after 2 seconds before the lease is refused. No token is issued.
- Every refusal is a failed job that carries only its message: RunPod's SDK drops the handler's `error_id` (`backend_failed`, `lease_busy`, `unknown_action`, `worker_not_ready`), so a client can only match on the text. A busy worker answers "A lease is already active on this worker" before it looks at its backend, so a second caller never sees what the lease holder's backend printed.
- `{"input": {"action": "health"}}` checks the backends again and returns `success`, `worker_id`, the worker version, the protocol, and the same `models` and `backends`. While a lease is open, `backends.error` is blank.

Send requests to `public_url` with `Authorization: Bearer <token>`. HTTP responses through RunPod's proxy are limited to about 100 seconds (a plain request is answered `524` after that, which a model load can cause), so run generations over SwarmUI's WebSocket API (SwarmUI's own Swarm API backend does this).

## Upgrading from version 1

Version 1 installed SwarmUI and ComfyUI onto the network volume, and ran SwarmUI unauthenticated on the proxy URL. Version 2 bakes both into the image and reads only models from the volume.

- Your models keep working where they are.
- ComfyUI custom nodes installed on the volume aren't loaded. Everything the image needs is built in and pinned.
- Version 2 needs a Cloud Backends version with lease support. Older versions of the extension can't use it.

## Development

```bash
git clone https://github.com/HartsyAI/SwarmUI-Worker-Base ../SwarmUI-Worker-Base
PYTHONPATH=../SwarmUI-Worker-Base/src python -m pytest tests
# On the released base image (once the base has a release; until then use the two lines below):
docker build --build-arg BACKEND=comfyui -t swarmui-worker-runpod:local .
# On unreleased base changes instead:
docker build --build-arg BACKEND=comfyui -t swarmui-worker-base:local-comfyui ../SwarmUI-Worker-Base
docker build --build-arg BASE=swarmui-worker-base:local-comfyui -t swarmui-worker-runpod:local .
bash tests/smoke/smoke.sh swarmui-worker-runpod:local
```

`locks/runpod.txt` lists every Python package in the worker's venv at an exact version: the base image's and the RunPod SDK's. CI fails when the built image differs from it, and uploads what it found as the `locks-<backend>` artifact: replace `locks/runpod.txt` with that artifact's `locks-out/worker.txt`.

### Which base image CI builds on

- **By default** CI builds the base image from source, from the branch in the `BASE_REF` repo variable (`main`).
- **To build on one exact base image**, set the repo variables `BASE_IMAGE_COMFYUI` and `BASE_IMAGE_HARTSYINFERENCE` to that image by digest, for example `kalebbroo/swarmui-worker-base@sha256:...`. Each variable must be the matching backend's image, by digest (`name@sha256:...`), and both must come from the same base commit. Use this to test against a base pull request's image, and for release candidates, which are built on a base release or release candidate.

## Releasing

A release is a tested image given its release tags. Nothing is built for it.

1. Set `BASE_IMAGE_COMFYUI` and `BASE_IMAGE_HARTSYINFERENCE` to the base release (or release candidate) to build on, by digest. Pushing needs the Docker Hub secrets and the repository variable `PUBLISH_IMAGES` set to `true`; without them CI builds and tests but pushes nothing.
2. From `main`, run the **CI** workflow by hand with the release version, three numbers such as `2.0.0`. It builds, tests and pushes `rc-2.0.0-<backend>`. It will not replace a candidate it already pushed for the same commit; a rebuild from a newer commit does.
3. Test those images on real GPUs.
4. Tag the commit they were built from `v2.0.0` and push the tag. The **Release** workflow copies each candidate, by digest, to `2.0.0-<backend>` and `2.0-<backend>`.

The tag must be `v` and three numbers. The Release workflow first runs a **check** job for every backend and copies nothing until all pass. It stops if there is no candidate, if the registry cannot be read, if the candidate was built from a different commit than the tag, if its version label is not the tag's version, or if the release tag already points at a different image. A release tag that already points at this candidate is fine, so use **Re-run failed jobs** to finish a promotion that failed halfway. The series tag (`2.0-<backend>`) only moves forward. There is no `latest` tag. The CI workflow cannot publish a release tag at all.

## License

MIT, see [LICENSE](LICENSE).

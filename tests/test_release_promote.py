"""scripts/release_promote.sh against a stand-in for skopeo and a registry kept in a folder. Needs bash and jq."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "release_promote.sh"
REPO = "docker.io/ns/img"
SHA = "a" * 40

pytestmark = pytest.mark.skipif(not (shutil.which("bash") and shutil.which("jq")), reason="needs bash and jq")

STUB = r"""#!/usr/bin/env bash
# inspect: prints the image stored for the tag, or "manifest unknown". copy: appends source and target to copies.log.
registry="$STUB_REGISTRY"
if [ "$1" = "inspect" ]; then
    ref="${@: -1}"; ref="${ref#docker://}"
    file="$registry/${ref//[\/:]/_}.json"
    if [ -f "$registry/_down" ]; then echo "connection refused" >&2; exit 1; fi
    if [ -f "$file" ]; then cat "$file"; exit 0; fi
    echo "manifest unknown" >&2; exit 1
fi
if [ "$1" = "copy" ]; then
    echo "${@: -2:1} ${@: -1}" >> "$registry/copies.log"; exit 0
fi
exit 2
"""


@pytest.fixture
def registry(tmp_path):
    reg = tmp_path / "registry"
    reg.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "skopeo"
    stub.write_text(STUB, encoding="utf-8", newline="\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return reg


def put(reg: Path, tag: str, digest: str, version: str, revision: str = SHA) -> None:
    ref = f"{REPO}:{tag}"
    (reg / (ref.replace("/", "_").replace(":", "_") + ".json")).write_text(json.dumps({
        "Digest": digest,
        "Labels": {"org.opencontainers.image.version": version, "org.opencontainers.image.revision": revision}}))


def run(reg: Path, mode: str, ref: str = "v1.2.3", backend: str = "comfyui"):
    env = {**os.environ, "PATH": f"{reg.parent / 'bin'}{os.pathsep}{os.environ['PATH']}", "STUB_REGISTRY": str(reg),
           "REPO": REPO, "BACKEND": backend, "GITHUB_REF_NAME": ref, "GITHUB_SHA": SHA}
    return subprocess.run(["bash", str(SCRIPT), mode], env=env, capture_output=True, text=True)


def copies(reg: Path) -> list[str]:
    log = reg / "copies.log"
    return log.read_text().splitlines() if log.exists() else []


def test_promotes_the_candidate_by_digest_to_the_release_and_series_tags(registry):
    put(registry, "rc-1.2.3-comfyui", "sha256:cand", "1.2.3")
    result = run(registry, "copy")
    assert result.returncode == 0, result.stderr
    assert copies(registry) == [f"docker://{REPO}@sha256:cand docker://{REPO}:1.2.3-comfyui",
                                f"docker://{REPO}@sha256:cand docker://{REPO}:1.2-comfyui"]


def test_check_copies_nothing(registry):
    put(registry, "rc-1.2.3-comfyui", "sha256:cand", "1.2.3")
    assert run(registry, "check").returncode == 0
    assert copies(registry) == []


@pytest.mark.parametrize("setup,message", [
    (lambda r: None, "There is no candidate"),
    (lambda r: put(r, "rc-1.2.3-comfyui", "sha256:cand", "1.2.3", revision="b" * 40), "was built from commit"),
    (lambda r: put(r, "rc-1.2.3-comfyui", "sha256:cand", "9.9.9"), "says it is version"),
    (lambda r: (put(r, "rc-1.2.3-comfyui", "sha256:cand", "1.2.3"), put(r, "1.2.3-comfyui", "sha256:other", "1.2.3")),
     "already exists and is not this candidate"),
    (lambda r: (put(r, "rc-1.2.3-comfyui", "sha256:cand", "1.2.3"), (r / "_down").write_text("")), "Could not read the candidate"),
])
def test_refuses_what_it_should_and_copies_nothing(registry, setup, message):
    setup(registry)
    result = run(registry, "copy")
    assert result.returncode != 0 and message in result.stdout + result.stderr
    assert copies(registry) == []


def test_a_rerun_finishes_a_promotion_whose_series_copy_failed(registry):
    put(registry, "rc-1.2.3-comfyui", "sha256:cand", "1.2.3")
    put(registry, "1.2.3-comfyui", "sha256:cand", "1.2.3")  # the release copy went through, the series copy did not
    assert run(registry, "copy").returncode == 0
    assert any(line.endswith(f"{REPO}:1.2-comfyui") for line in copies(registry))


def test_the_series_tag_never_moves_back_to_an_older_release(registry):
    put(registry, "rc-1.2.3-comfyui", "sha256:cand", "1.2.3")
    put(registry, "1.2-comfyui", "sha256:newer", "1.2.5")
    assert run(registry, "copy").returncode == 0
    assert copies(registry) == [f"docker://{REPO}@sha256:cand docker://{REPO}:1.2.3-comfyui"]


def test_a_bad_tag_is_refused(registry):
    assert run(registry, "check", ref="v1.2").returncode != 0

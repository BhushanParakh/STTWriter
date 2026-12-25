"""Create (or reuse) a local speaches Docker container and install the configured model.

Used by ``sttw service install --with-speaches``. The container mirrors speaches' own
quick-start: a named volume for the Hugging Face cache, ``--restart unless-stopped`` so
it comes back after reboots, and ``--gpus all`` with the CUDA image when an NVIDIA GPU is
present. The port is published on 127.0.0.1 only, so the API isn't exposed on the network.
"""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from sttw import docker
from sttw.docker import ContainerSpec, DockerSetupError, Runner, has_nvidia_gpu

__all__ = ["DockerSetupError", "ensure_container", "ensure_model", "has_nvidia_gpu", "run_args", "wait_healthy"]

CONTAINER = "speaches"
IMAGE = "ghcr.io/speaches-ai/speaches"


def spec(gpu: bool) -> ContainerSpec:
    return ContainerSpec(
        name=CONTAINER, image=f"{IMAGE}:{'latest-cuda' if gpu else 'latest-cpu'}", port=8000,
        volume="speaches-cache", mount="/home/ubuntu/.cache/huggingface", gpu=gpu,
        cpu_flag="--speaches-cpu")


def run_args(port: int, gpu: bool) -> list[str]:
    return docker.run_args(spec(gpu), port)


def ensure_container(port: int, gpu: bool, log: Callable[[str], None] = print,
                     run: Runner = subprocess.run) -> int:
    return docker.ensure_container(spec(gpu), port, log, run)


def wait_healthy(url: str, timeout: float = 180.0) -> None:
    docker.wait_healthy(url, CONTAINER, timeout)


def ensure_model(url: str, model: str, log: Callable[[str], None] = print) -> None:
    """Download the model into speaches (POST /v1/models/<id>) unless it's already installed."""
    with urllib.request.urlopen(f"{url}/v1/models", timeout=30) as resp:
        installed = {m["id"] for m in json.loads(resp.read()).get("data", [])}
    if model in installed:
        log(f"model {model} already installed")
        return
    log(f"downloading model {model} into speaches (this can take a while)")
    req = urllib.request.Request(f"{url}/v1/models/{urllib.parse.quote(model)}", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=3600):
            pass
    except urllib.error.HTTPError as exc:
        raise DockerSetupError(f"speaches could not install {model}: HTTP {exc.code} "
                               f"{exc.read().decode(errors='replace')[:200]}") from exc
    log(f"model {model} installed")

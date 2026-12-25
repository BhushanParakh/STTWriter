"""The llama.cpp container that serves S1-mini for transcript cleanup (``sttw cleanup on``)."""

from __future__ import annotations

import subprocess
from typing import Callable

from sttw.docker import ContainerSpec, Runner, check_docker, docker, ensure_container

CONTAINER = "sttw-cleanup"
# Pinned: the llama.cpp build the model was tested with.
BUILD = "b13681"
IMAGE = "ghcr.io/ggml-org/llama.cpp"
MODEL_REPO = "superwhisper/s1-mini-GGUF:Q4_K_M"


def spec(gpu: bool, model: str = "s1-mini") -> ContainerSpec:
    command = ["-hf", MODEL_REPO, "--alias", model, "--jinja", "--temp", "0",
               # S1-mini needs thinking disabled through the template; per its model card,
               # --reasoning-budget 0 is not equivalent and degrades the output.
               "--chat-template-kwargs", '{"enable_thinking":false}',
               # One request at a time and a small context keep VRAM use around 700 MiB.
               "-c", "2048", "-np", "1", "--host", "0.0.0.0", "--port", "8080"]
    # More than 4 CPU threads doesn't help: generation is limited by memory bandwidth.
    command += ["-ngl", "99"] if gpu else ["-t", "4"]
    return ContainerSpec(
        name=CONTAINER, image=f"{IMAGE}:server-{'cuda-' if gpu else ''}{BUILD}", port=8080,
        volume="sttw-cleanup-cache", mount="/root/.cache", gpu=gpu, command=tuple(command),
        pinned=True, cpu_flag="--cpu")


def current_image(run: Runner = subprocess.run) -> str:
    """Image of the existing container, or "" if there is none."""
    res = docker(run, "inspect", "--format", "{{.Config.Image}}", CONTAINER)
    return res.stdout.strip() if res.returncode == 0 else ""


def start(port: int, gpu: bool, model: str = "s1-mini", log: Callable[[str], None] = print,
          run: Runner = subprocess.run) -> int:
    check_docker(run)
    want = spec(gpu, model)
    image = current_image(run)
    if image and image != want.image:
        # Switching between GPU and CPU (or upgrading). Models live in the volume, so
        # nothing is downloaded again.
        log(f"replacing the {CONTAINER!r} container ({image} -> {want.image})")
        docker(run, "rm", "-f", CONTAINER)
    return ensure_container(want, port, log, run)


def stop(run: Runner = subprocess.run) -> bool:
    """Stop the container, freeing its memory. It stays stopped across reboots."""
    return docker(run, "stop", CONTAINER).returncode == 0

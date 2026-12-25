"""The llama.cpp container that serves S1-mini for transcript cleanup (``sttw cleanup on``)."""

from __future__ import annotations

import subprocess
from typing import Callable
from urllib.parse import urlsplit

from sttw.docker import ContainerSpec, Runner, check_docker, docker, ensure_container, existing_port

CONTAINER = "sttw-cleanup"
PORT = 8080  # inside the container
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
               "-c", "2048", "-np", "1", "--host", "0.0.0.0", "--port", str(PORT)]
    # More than 4 CPU threads doesn't help: generation is limited by memory bandwidth.
    command += ["-ngl", "99"] if gpu else ["-t", "4"]
    return ContainerSpec(
        name=CONTAINER, image=f"{IMAGE}:server-{'cuda-' if gpu else ''}{BUILD}", port=PORT,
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
    """Stop the container, freeing its memory. Returns whether it was running.

    It stays stopped across reboots until `resume` or `start`.
    """
    try:
        found = existing_port(run, CONTAINER, PORT)
        return bool(found and found[0]) and docker(run, "stop", CONTAINER).returncode == 0
    except OSError:
        return False  # docker isn't installed


def resume(url: str, run: Runner = subprocess.run) -> bool:
    """Start the existing container again if ``url`` points at it (after `sttw quit`).

    Never creates one: that can mean a large download, so it's left to `sttw cleanup on`.
    """
    try:
        found = existing_port(run, CONTAINER, PORT)
        if not found or found[0]:
            return False
        target = urlsplit(url)
        if target.hostname not in ("localhost", "127.0.0.1") or target.port != found[1]:
            return False  # the user runs their own server
        return docker(run, "start", CONTAINER).returncode == 0
    except (OSError, ValueError):
        return False

"""Create (or reuse) a local speaches Docker container and install the configured model.

Used by ``sttw service install --with-speaches``. The container mirrors speaches' own
quick-start: a named volume for the Hugging Face cache, ``--restart unless-stopped`` so
it comes back after reboots, and ``--gpus all`` with the CUDA image when an NVIDIA GPU is
present. The port is published on 127.0.0.1 only, so the API isn't exposed on the network.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

CONTAINER = "speaches"
VOLUME = "speaches-cache"
IMAGE = "ghcr.io/speaches-ai/speaches"
CACHE_MOUNT = "/home/ubuntu/.cache/huggingface"


class DockerSetupError(RuntimeError):
    pass


Runner = Callable[..., subprocess.CompletedProcess]


def _docker(run: Runner, *args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return run(["docker", *args], capture_output=capture, text=True, check=False)


def has_nvidia_gpu() -> bool:
    return shutil.which("nvidia-smi") is not None


def run_args(port: int, gpu: bool) -> list[str]:
    """The ``docker run`` arguments for a fresh container."""
    args = ["run", "-d", "--name", CONTAINER, "--restart", "unless-stopped",
            "-p", f"127.0.0.1:{port}:8000", "-v", f"{VOLUME}:{CACHE_MOUNT}"]
    if gpu:
        args += ["--gpus", "all"]
    return args + [f"{IMAGE}:{'latest-cuda' if gpu else 'latest-cpu'}"]


def existing_port(run: Runner) -> tuple[bool, int | None] | None:
    """(running, host port) of the existing container, or None if there isn't one."""
    res = _docker(run, "inspect", "--format", "{{.State.Running}} {{json .HostConfig.PortBindings}}", CONTAINER)
    if res.returncode != 0:
        return None
    running, _, bindings = res.stdout.strip().partition(" ")
    port = None
    try:
        port = int(json.loads(bindings)["8000/tcp"][0]["HostPort"])
    except (ValueError, KeyError, IndexError, TypeError):
        pass
    return running == "true", port


def ensure_container(port: int, gpu: bool, log: Callable[[str], None] = print,
                     run: Runner = subprocess.run) -> int:
    """Make sure a speaches container is running; return the host port it listens on."""
    if not shutil.which("docker") and run is subprocess.run:
        raise DockerSetupError("docker is not installed")
    info = _docker(run, "info", "--format", "{{.ServerVersion}}")
    if info.returncode != 0:
        raise DockerSetupError(f"cannot talk to Docker ({info.stderr.strip() or 'docker info failed'}); "
                               "is the daemon running and are you in the 'docker' group?")

    found = existing_port(run)
    if found is not None:
        running, host_port = found
        if host_port is None:
            raise DockerSetupError(f"container {CONTAINER!r} exists but doesn't publish port 8000; "
                                   f"remove it (`docker rm -f {CONTAINER}`) or publish the port")
        if host_port != port:
            log(f"using the existing {CONTAINER!r} container on port {host_port} (not {port})")
        if not running:
            log(f"starting the existing {CONTAINER!r} container")
            res = _docker(run, "start", CONTAINER)
            if res.returncode != 0:
                raise DockerSetupError(f"docker start failed: {res.stderr.strip()}")
        else:
            log(f"reusing the running {CONTAINER!r} container")
        return host_port

    args = run_args(port, gpu)
    log(f"pulling {args[-1]} (several GB on first install)")
    # Not captured, so the user sees docker's pull progress.
    if _docker(run, "pull", args[-1], capture=False).returncode != 0:
        raise DockerSetupError(f"docker pull {args[-1]} failed")
    res = _docker(run, *args)
    if res.returncode != 0:
        hint = " (no GPU support in Docker? retry with --speaches-cpu)" if gpu else ""
        raise DockerSetupError(f"docker run failed: {res.stderr.strip()}{hint}")
    log(f"started container {CONTAINER!r} on 127.0.0.1:{port}")
    return port


def wait_healthy(url: str, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=5) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        if time.monotonic() > deadline:
            raise DockerSetupError(f"speaches at {url} did not become healthy within {timeout:.0f}s "
                                   f"(see `docker logs {CONTAINER}`)")
        time.sleep(2)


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

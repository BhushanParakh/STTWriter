"""Create, reuse and stop the local Docker containers sttw depends on."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable


class DockerSetupError(RuntimeError):
    pass


Runner = Callable[..., subprocess.CompletedProcess]


@dataclass(frozen=True)
class ContainerSpec:
    name: str
    image: str
    port: int  # port the server listens on inside the container
    volume: str  # named volume that keeps downloaded models
    mount: str  # where the volume is mounted
    gpu: bool = False
    command: tuple[str, ...] = ()  # arguments after the image name
    pinned: bool = False  # the tag never changes, so don't contact the registry if it's present
    cpu_flag: str = ""  # sttw flag that avoids the GPU, mentioned if `docker run` fails


def docker(run: Runner, *args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return run(["docker", *args], capture_output=capture, text=True, check=False)


def has_nvidia_gpu() -> bool:
    return shutil.which("nvidia-smi") is not None


def run_args(spec: ContainerSpec, host_port: int) -> list[str]:
    """The ``docker run`` arguments for a fresh container (published on localhost only)."""
    args = ["run", "-d", "--name", spec.name, "--restart", "unless-stopped",
            "-p", f"127.0.0.1:{host_port}:{spec.port}", "-v", f"{spec.volume}:{spec.mount}"]
    if spec.gpu:
        args += ["--gpus", "all"]
    return [*args, spec.image, *spec.command]


def existing_port(run: Runner, name: str, port: int) -> tuple[bool, int | None] | None:
    """(running, host port) of the existing container, or None if there isn't one."""
    res = docker(run, "inspect", "--format", "{{.State.Running}} {{json .HostConfig.PortBindings}}", name)
    if res.returncode != 0:
        return None
    running, _, bindings = res.stdout.strip().partition(" ")
    host_port = None
    try:
        host_port = int(json.loads(bindings)[f"{port}/tcp"][0]["HostPort"])
    except (ValueError, KeyError, IndexError, TypeError):
        pass
    return running == "true", host_port


def check_docker(run: Runner) -> None:
    if not shutil.which("docker") and run is subprocess.run:
        raise DockerSetupError("docker is not installed")
    info = docker(run, "info", "--format", "{{.ServerVersion}}")
    if info.returncode != 0:
        raise DockerSetupError(f"cannot talk to Docker ({info.stderr.strip() or 'docker info failed'}); "
                               "is the daemon running and are you in the 'docker' group?")


def ensure_container(spec: ContainerSpec, port: int, log: Callable[[str], None] = print,
                     run: Runner = subprocess.run) -> int:
    """Make sure the container is running; return the host port it listens on."""
    check_docker(run)
    found = existing_port(run, spec.name, spec.port)
    if found is not None:
        running, host_port = found
        if host_port is None:
            raise DockerSetupError(f"container {spec.name!r} exists but doesn't publish port {spec.port}; "
                                   f"remove it (`docker rm -f {spec.name}`) or publish the port")
        if host_port != port:
            log(f"using the existing {spec.name!r} container on port {host_port} (not {port})")
        if not running:
            log(f"starting the existing {spec.name!r} container")
            res = docker(run, "start", spec.name)
            if res.returncode != 0:
                raise DockerSetupError(f"docker start failed: {res.stderr.strip()}")
        else:
            log(f"reusing the running {spec.name!r} container")
        return host_port

    if not (spec.pinned and docker(run, "image", "inspect", spec.image).returncode == 0):
        log(f"pulling {spec.image} (can be several GB on first install)")
        # Not captured, so the user sees docker's pull progress.
        if docker(run, "pull", spec.image, capture=False).returncode != 0:
            raise DockerSetupError(f"docker pull {spec.image} failed")
    res = docker(run, *run_args(spec, port))
    if res.returncode != 0:
        hint = f" (no GPU support in Docker? retry with {spec.cpu_flag})" if spec.gpu else ""
        raise DockerSetupError(f"docker run failed: {res.stderr.strip()}{hint}")
    log(f"started container {spec.name!r} on 127.0.0.1:{port}")
    return port


def wait_healthy(url: str, name: str, timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=5) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass  # not up yet, or HTTP 503 while the model loads
        if time.monotonic() > deadline:
            raise DockerSetupError(f"{name} at {url} did not become healthy within {timeout:.0f}s "
                                   f"(see `docker logs {name}`)")
        time.sleep(2)

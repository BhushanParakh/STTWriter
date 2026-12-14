"""Tiny client for the daemon's newline-delimited JSON socket protocol."""

from __future__ import annotations

import json
import socket
from typing import Any

from sttw import paths


def send(cmd: str, timeout: float = 5.0) -> dict[str, Any]:
    """Send a command to the daemon. Raises OSError if it isn't running."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(paths.socket_path()))
        s.sendall((json.dumps({"cmd": cmd}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode() or "{}")


def is_running() -> bool:
    try:
        return bool(send("status", timeout=1.0).get("ok"))
    except (OSError, ValueError):
        return False

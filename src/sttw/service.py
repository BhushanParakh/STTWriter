"""systemd --user service management."""

from __future__ import annotations

import subprocess
from pathlib import Path

from sttw import paths

UNIT = "sttw.service"
SYSTEM_UNIT = Path("/usr/lib/systemd/user") / UNIT  # shipped by the .deb


def user_unit_path() -> Path:
    return paths.config_dir().parent / "systemd" / "user" / UNIT


def unit_text(exec_start: str) -> str:
    return f"""[Unit]
Description=STT Writer dictation daemon
PartOf=graphical-session.target
After=graphical-session.target

[Service]
Type=simple
ExecStart={exec_start} daemon
Restart=on-failure
RestartSec=3

[Install]
WantedBy=graphical-session.target
"""


def _exec_start() -> str:
    from sttw.hotkey.gnome import sttw_executable

    return sttw_executable()


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=check)


def install() -> str:
    """Enable and start the service. Uses the packaged unit if present."""
    if not SYSTEM_UNIT.exists():
        path = user_unit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(unit_text(_exec_start()))
        where = str(path)
    else:
        where = str(SYSTEM_UNIT)
    _systemctl("daemon-reload")
    _systemctl("enable", "--now", UNIT)
    return where


def uninstall() -> None:
    _systemctl("disable", "--now", UNIT, check=False)
    path = user_unit_path()
    if path.exists():
        path.unlink()
    _systemctl("daemon-reload", check=False)


def restart() -> None:
    _systemctl("restart", UNIT)


def status() -> str:
    res = _systemctl("is-active", UNIT, check=False)
    enabled = _systemctl("is-enabled", UNIT, check=False)
    return f"{res.stdout.strip() or 'unknown'} ({enabled.stdout.strip() or 'not installed'})"

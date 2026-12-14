"""Register the trigger hotkey as a GNOME custom keyboard shortcut (X11 and Wayland).

GNOME runs ``<sttw> trigger`` when the shortcut is pressed -- and again on every key
auto-repeat while it is held. It never reports the release; the daemon handles both
(see ``Daemon.trigger``).
"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path

from sttw import paths

MEDIA_KEYS = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_SCHEMA = f"{MEDIA_KEYS}.custom-keybinding"
BASE_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
OUR_PATH = BASE_PATH + "sttw-toggle/"

# Schemas whose keys may already claim the accelerator we want.
CONFLICT_SCHEMAS = (
    "org.gnome.desktop.wm.keybindings",
    "org.gnome.shell.keybindings",
    "org.gnome.mutter.keybindings",
    "org.gnome.mutter.wayland.keybindings",
    MEDIA_KEYS,
)


class GnomeError(RuntimeError):
    pass


def available() -> bool:
    if not shutil.which("gsettings"):
        return False
    out = subprocess.run(["gsettings", "list-schemas"], capture_output=True, text=True).stdout
    return MEDIA_KEYS in out.split()


def _gs(*args: str) -> str:
    res = subprocess.run(["gsettings", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise GnomeError(res.stderr.strip() or f"gsettings {' '.join(args)} failed")
    return res.stdout.strip()


def _parse(value: str):
    value = value.strip()
    for prefix in ("@as ", "@a{sv} "):
        if value.startswith(prefix):
            value = value[len(prefix):]
    return ast.literal_eval(value)


def _fmt_list(items: list[str]) -> str:
    return "[" + ", ".join(repr(i) for i in items) + "]" if items else "@as []"


def _normalize(accel: str) -> str:
    """Case-insensitive, modifier-order-insensitive form of a GNOME accelerator."""
    accel = accel.lower().replace("<primary>", "<control>").replace("<ctrl>", "<control>")
    mods = sorted(part + ">" for part in accel.split(">")[:-1])
    return "".join(mods) + accel.split(">")[-1]


def sttw_executable() -> str:
    """Absolute command for sttw: the script beside our interpreter, else PATH, else -m."""
    beside = Path(sys.executable).parent / "sttw"  # don't resolve(): it would leave the venv
    if beside.exists():
        return str(beside)
    return shutil.which("sttw") or f"{sys.executable} -m sttw"


def toggle_command() -> str:
    # `trigger` (not `toggle`): the daemon filters GNOME's auto-repeat re-fires and,
    # on X11, watches for the key release (push-to-talk).
    return f"{sttw_executable()} trigger"


def find_conflicts(binding: str) -> list[tuple[str, str, list[str]]]:
    """(schema, key, current value) for every existing shortcut using ``binding``."""
    want = _normalize(binding)
    hits = []
    for schema in CONFLICT_SCHEMAS:
        try:
            listing = _gs("list-recursively", schema)
        except GnomeError:
            continue
        for line in listing.splitlines():
            parts = line.split(" ", 2)
            if len(parts) != 3:
                continue
            _, key, raw = parts
            try:
                value = _parse(raw)
            except (ValueError, SyntaxError):
                continue
            if isinstance(value, str):
                value = [value]
            if isinstance(value, list) and any(isinstance(v, str) and _normalize(v) == want for v in value):
                hits.append((schema, key, value))
    # Other custom shortcuts (not ours)
    for path in _parse(_gs("get", MEDIA_KEYS, "custom-keybindings")):
        if path == OUR_PATH:
            continue
        b = _parse(_gs("get", f"{CUSTOM_SCHEMA}:{path}", "binding"))
        if b and _normalize(b) == want:
            name = _parse(_gs("get", f"{CUSTOM_SCHEMA}:{path}", "name"))
            hits.append((f"{CUSTOM_SCHEMA}:{path}", f"binding ({name})", [b]))
    return hits


def _stolen_file() -> Path:
    return paths.state_dir() / "gnome-stolen-bindings.json"


def steal(conflicts: list[tuple[str, str, list[str]]], binding: str) -> None:
    """Remove ``binding`` from conflicting shortcuts, remembering them for restore()."""
    want = _normalize(binding)
    stolen_path = _stolen_file()
    stolen = json.loads(stolen_path.read_text()) if stolen_path.exists() else []
    for schema, key, value in conflicts:
        if schema.startswith(CUSTOM_SCHEMA):
            _gs("set", schema, "binding", "''")
            stolen.append({"schema": schema, "key": "binding", "value": value[0], "scalar": True})
            continue
        remaining = [v for v in value if _normalize(v) != want]
        _gs("set", schema, key, _fmt_list(remaining))
        stolen.append({"schema": schema, "key": key, "value": value, "scalar": False})
    stolen_path.parent.mkdir(parents=True, exist_ok=True)
    stolen_path.write_text(json.dumps(stolen, indent=2))


def restore() -> list[str]:
    stolen_path = _stolen_file()
    if not stolen_path.exists():
        return []
    restored = []
    for item in json.loads(stolen_path.read_text()):
        value = repr(item["value"]) if item["scalar"] else _fmt_list(item["value"])
        try:
            _gs("set", item["schema"], item["key"], value)
            restored.append(f"{item['schema']} {item['key']}")
        except GnomeError:
            pass
    stolen_path.unlink()
    return restored


def install(binding: str, command: str | None = None) -> None:
    command = command or toggle_command()
    current = _parse(_gs("get", MEDIA_KEYS, "custom-keybindings"))
    if OUR_PATH not in current:
        _gs("set", MEDIA_KEYS, "custom-keybindings", _fmt_list([*current, OUR_PATH]))
    target = f"{CUSTOM_SCHEMA}:{OUR_PATH}"
    _gs("set", target, "name", "'STT Writer: toggle dictation'")
    _gs("set", target, "command", repr(command))
    _gs("set", target, "binding", repr(binding))


def uninstall() -> None:
    current = _parse(_gs("get", MEDIA_KEYS, "custom-keybindings"))
    if OUR_PATH in current:
        _gs("set", MEDIA_KEYS, "custom-keybindings", _fmt_list([p for p in current if p != OUR_PATH]))
    target = f"{CUSTOM_SCHEMA}:{OUR_PATH}"
    for key in ("name", "command", "binding"):
        subprocess.run(["gsettings", "reset", target, key], capture_output=True)


def current() -> dict[str, str] | None:
    if OUR_PATH not in _parse(_gs("get", MEDIA_KEYS, "custom-keybindings")):
        return None
    target = f"{CUSTOM_SCHEMA}:{OUR_PATH}"
    return {k: _parse(_gs("get", target, k)) for k in ("name", "command", "binding")}

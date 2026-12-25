"""TOML configuration with defaults, dotted-key get/set and type coercion."""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

import tomli_w

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

from sttw import paths
from sttw.cleanup import STYLES

MODES = ("toggle", "toggle_vad", "push_to_talk")
HOTKEY_BACKENDS = ("gnome", "x11", "evdev")

DEFAULTS: dict[str, Any] = {
    "general": {
        # toggle: hotkey starts/stops. toggle_vad: also stops after silence.
        # push_to_talk: hold the hotkey to speak, release to insert.
        "mode": "toggle_vad",
        "silence_timeout": 3.0,  # seconds of silence after speech that ends a toggle_vad session
        "no_speech_timeout": 8.0,  # cancel a toggle_vad session if nothing is said at all
        "max_duration": 300.0,  # hard cap on a session, seconds
    },
    "hotkey": {
        # gnome: GNOME custom shortcut (any session; push-to-talk on X11 only)
        # x11:   X server key grab (X11; avoid <Super> combos on GNOME, Mutter owns Super)
        # evdev: read /dev/input (any session; needs 'input' group; keys still reach apps)
        "backend": "gnome",
        "binding": "<Super>space",  # GNOME accelerator syntax
        "manage_gnome_shortcut": True,  # gnome backend: daemon installs/repairs the shortcut
        # evdev backend: key names from linux/input-event-codes.h
        "evdev_keys": ["KEY_LEFTMETA", "KEY_SPACE"],
    },
    "audio": {
        "backend": "auto",  # auto | parec | pw-record | sounddevice
        "device": "",  # backend-specific source name; empty = default mic
        "energy_threshold": 0.01,  # RMS level that counts as speech (splits live-preview segments)
    },
    "engine": {
        "name": "speaches",
        "partial_interval": 0.8,  # seconds between live-transcription refreshes (one HTTP call each)
        "segment_pause": 0.6,  # pause (s) that commits the current segment
        "max_segment": 20.0,  # force a segment commit after this many seconds
    },
    # Optional LLM pass over the final transcript; see `sttw cleanup on`.
    "cleanup": {
        "enabled": False,
        "url": "http://localhost:8011",
        "model": "s1-mini",
        "styling": "semi-formal",  # casual | semi-casual | semi-formal | formal
        "timeout": 8.0,  # seconds; after that the raw transcript is inserted
        "max_words": 200,  # longer dictations are inserted without cleanup
    },
    "inject": {
        "backend": "auto",  # auto | x11 | wayland | clipboard
        "append_space": True,
        "restore_clipboard": True,
        "paste_keys": "ctrl+v",
        "terminal_paste_keys": "ctrl+shift+v",
        # WM_CLASS (lower-case) of windows that need terminal_paste_keys (X11 only)
        "terminal_classes": [
            "gnome-terminal-server", "org.gnome.ptyxis", "ptyxis", "kitty", "alacritty",
            "konsole", "xterm", "urxvt", "tilix", "terminator", "wezterm", "foot",
            "org.wezfurlong.wezterm", "com.mitchellh.ghostty", "ghostty",
        ],
    },
    "ui": {
        "width": 620,  # text bubble width in px (capped to the screen)
        "bottom_margin": 64,
        "font_size": 13,
        "opacity": 0.88,  # text bubble background
        "force_xwayland": True,  # on Wayland, run the overlay through XWayland so it can be positioned
        # The animated voice blob above the text.
        "blob": {
            "size": 60,  # diameter in px
            "colors": ["#e66100", "#a51d2d", "#f8e45c"],  # cycled across the layers
            "layers": 5,
            "gain": 1.3,  # how strongly it reacts to the voice level
            "wobble": 0.45,  # how much the outline ripples when loud (0-1)
            "speed": 1.2,  # swirl speed
            "glow": 0.75,  # halo strength (0-1)
        },
    },
    # Per-engine options, handed to the engine as EngineSettings.options.
    "engines": {
        "speaches": {
            "url": "http://localhost:8000",
            "model": "Systran/faster-distil-whisper-large-v3",
            "language": "",  # e.g. "en"; empty = auto-detect
            "timeout": 30.0,  # seconds per request
        },
    },
}


class ConfigError(ValueError):
    pass


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load(path: Path | None = None) -> dict[str, Any]:
    path = path or paths.config_file()
    user: dict[str, Any] = {}
    if path.exists():
        with path.open("rb") as fh:
            user = tomllib.load(fh)
    cfg = _merge(DEFAULTS, user)
    validate(cfg)
    return cfg


def load_user(path: Path | None = None) -> dict[str, Any]:
    """Only the values the user set explicitly (what gets written back)."""
    path = path or paths.config_file()
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def save_user(user: dict[str, Any], path: Path | None = None) -> Path:
    path = path or paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as fh:
        tomli_w.dump(user, fh)
    tmp.replace(path)
    return path


def validate(cfg: dict[str, Any]) -> None:
    mode = cfg["general"]["mode"]
    if mode not in MODES:
        raise ConfigError(f"general.mode must be one of {MODES}, got {mode!r}")
    if cfg["hotkey"]["backend"] not in HOTKEY_BACKENDS:
        raise ConfigError(f"hotkey.backend must be one of {HOTKEY_BACKENDS}")
    if cfg["cleanup"]["styling"] not in STYLES:
        raise ConfigError(f"cleanup.styling must be one of {STYLES}")


def get(cfg: dict[str, Any], dotted: str) -> Any:
    node: Any = cfg
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            raise ConfigError(f"unknown config key: {dotted}")
        node = node[part]
    return node


def coerce(raw: str, like: Any) -> Any:
    """Convert a CLI string to the type of the existing/default value."""
    if isinstance(like, bool):
        if raw.lower() in ("1", "true", "yes", "on"):
            return True
        if raw.lower() in ("0", "false", "no", "off"):
            return False
        raise ConfigError(f"expected a boolean, got {raw!r}")
    if isinstance(like, int):
        return int(raw)
    if isinstance(like, float):
        return float(raw)
    if isinstance(like, list):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return raw


def set_value(dotted: str, raw: str, path: Path | None = None) -> Any:
    """Set a dotted key in the user config file, coercing to the default's type."""
    effective = load(path)
    parts = dotted.split(".")
    try:
        like = get(effective, dotted)
    except ConfigError:
        # Engine-specific tables (engines.<name>.<option>) are free-form.
        if parts[0] != "engines" or len(parts) < 3:
            raise
        like = raw
    if isinstance(like, dict):
        raise ConfigError(f"{dotted} is a table; set one of its keys instead")
    value = coerce(raw, like) if isinstance(raw, str) else raw

    user = load_user(path)
    node = user
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value
    validate(_merge(DEFAULTS, user))
    save_user(user, path)
    return value


def engine_options(cfg: dict[str, Any], engine_name: str) -> dict[str, Any]:
    return dict(cfg.get("engines", {}).get(engine_name, {}))

"""Global hotkey by reading keyboards directly from /dev/input (any session type).

Needed for push-to-talk, because it sees key releases. Requires read access to
/dev/input/event* (``sudo usermod -aG input $USER``, then log out and back in).
Devices are not grabbed, so the keys still reach other applications.
"""

from __future__ import annotations

import logging
import selectors
import threading
from typing import Callable

log = logging.getLogger(__name__)

# Treat left/right variants of a modifier as the same key.
_ALIASES = {
    "KEY_RIGHTMETA": "KEY_LEFTMETA", "KEY_RIGHTCTRL": "KEY_LEFTCTRL",
    "KEY_RIGHTSHIFT": "KEY_LEFTSHIFT", "KEY_RIGHTALT": "KEY_LEFTALT",
}


def _canon(code: int) -> int:
    from evdev import ecodes

    name = ecodes.KEY.get(code)
    if isinstance(name, list):
        name = name[0]
    alias = _ALIASES.get(name or "")
    return ecodes.ecodes[alias] if alias else code


def keyboards():
    import evdev
    from evdev import ecodes

    devices = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        keys = dev.capabilities().get(ecodes.EV_KEY, [])
        if ecodes.KEY_SPACE in keys and ecodes.KEY_A in keys and "sttw" not in dev.name:
            devices.append(dev)
        else:
            dev.close()
    return devices


def check_access() -> str | None:
    """None if usable, else a human-readable reason."""
    try:
        import evdev
    except ImportError:
        return "python-evdev is not installed"
    paths = evdev.list_devices()
    if not paths:
        return ("no readable /dev/input devices: add yourself to the 'input' group "
                "(sudo usermod -aG input $USER) and log in again")
    if not keyboards():
        return "no keyboard devices found under /dev/input"
    return None


class EvdevHotkey(threading.Thread):
    def __init__(self, key_names: list[str], on_press: Callable[[], None], on_release: Callable[[], None]):
        super().__init__(name="sttw-evdev", daemon=True)
        from evdev import ecodes

        unknown = [k for k in key_names if k not in ecodes.ecodes]
        if unknown or not key_names:
            raise ValueError(f"unknown evdev key names: {unknown or key_names}")
        self.combo = {_canon(ecodes.ecodes[k]) for k in key_names}
        self.on_press = on_press
        self.on_release = on_release
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        from evdev import ecodes

        devices = keyboards()
        if not devices:
            log.error("evdev hotkey: %s", check_access())
            return
        log.info("evdev hotkey on %s", ", ".join(d.name for d in devices))
        sel = selectors.DefaultSelector()
        for dev in devices:
            sel.register(dev, selectors.EVENT_READ)
        down: set[int] = set()
        active = False
        try:
            while not self._stop_event.is_set():
                for key, _ in sel.select(timeout=0.5):
                    dev = key.fileobj
                    try:
                        events = list(dev.read())
                    except OSError:  # device unplugged
                        sel.unregister(dev)
                        continue
                    for ev in events:
                        if ev.type != ecodes.EV_KEY or ev.value == 2:  # ignore autorepeat
                            continue
                        code = _canon(ev.code)
                        if ev.value == 1:
                            down.add(code)
                        else:
                            down.discard(code)
                        if not active and self.combo <= down:
                            active = True
                            self.on_press()
                        elif active and not self.combo <= down:
                            active = False
                            self.on_release()
        finally:
            for dev in devices:
                dev.close()


_NON_TYPING = {
    "KEY_LEFTMETA", "KEY_RIGHTMETA", "KEY_LEFTCTRL", "KEY_RIGHTCTRL", "KEY_LEFTSHIFT",
    "KEY_RIGHTSHIFT", "KEY_LEFTALT", "KEY_RIGHTALT", "KEY_PAUSE", "KEY_SCROLLLOCK",
    "KEY_CAPSLOCK", "KEY_NUMLOCK", "KEY_COMPOSE", "KEY_MENU",
} | {f"KEY_F{n}" for n in range(13, 25)}


def typing_keys(key_names: list[str]) -> list[str]:
    """Keys in the combo that would also act in the focused app (we don't grab devices)."""
    return [k for k in key_names if k not in _NON_TYPING]


_ACCEL_TO_EVDEV = {
    "super": "KEY_LEFTMETA", "meta": "KEY_LEFTMETA", "control": "KEY_LEFTCTRL", "ctrl": "KEY_LEFTCTRL",
    "primary": "KEY_LEFTCTRL", "shift": "KEY_LEFTSHIFT", "alt": "KEY_LEFTALT",
    "space": "KEY_SPACE", "return": "KEY_ENTER", "grave": "KEY_GRAVE",
}


def accelerator_to_evdev(binding: str) -> list[str]:
    """'<Super><Shift>space' -> ['KEY_LEFTMETA', 'KEY_LEFTSHIFT', 'KEY_SPACE']"""
    parts = [p.strip("<").lower() for p in binding.replace(">", "> ").split()]
    keys = []
    for p in parts:
        p = p.rstrip(">")
        keys.append(_ACCEL_TO_EVDEV.get(p, f"KEY_{p.upper()}"))
    return keys


class EvdevKeyState(threading.Thread):
    """Read-only tracker of whether one key is physically held (any session type).

    Used with the GNOME shortcut backend on Wayland, where GNOME delivers (and
    swallows) the press but we still need the release for push-to-talk. Never grabs
    devices; requires read access to /dev/input.
    """

    def __init__(self, key_name: str):
        super().__init__(name="sttw-evdev-keystate", daemon=True)
        from evdev import ecodes

        if key_name not in ecodes.ecodes:
            raise ValueError(f"unknown evdev key {key_name!r}")
        self.code = _canon(ecodes.ecodes[key_name])
        self._held = False
        self._stop_event = threading.Event()
        problem = check_access()
        if problem:
            raise RuntimeError(problem)
        self.start()

    def is_held(self) -> bool:
        return self._held

    def close(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        from evdev import ecodes

        devices = keyboards()
        sel = selectors.DefaultSelector()
        for dev in devices:
            sel.register(dev, selectors.EVENT_READ)
        try:
            while not self._stop_event.is_set():
                for key, _ in sel.select(timeout=0.5):
                    try:
                        events = list(key.fileobj.read())
                    except OSError:
                        sel.unregister(key.fileobj)
                        continue
                    for ev in events:
                        if ev.type == ecodes.EV_KEY and _canon(ev.code) == self.code and ev.value != 2:
                            self._held = ev.value == 1
        finally:
            for dev in devices:
                dev.close()

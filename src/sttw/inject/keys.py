"""Keystroke senders used to trigger a paste in the focused application."""

from __future__ import annotations

import abc
import logging
import os
import shutil
import subprocess
import time

log = logging.getLogger(__name__)


def parse_combo(combo: str) -> list[str]:
    return [k.strip().lower() for k in combo.split("+") if k.strip()]


class KeySender(abc.ABC):
    name = ""

    @abc.abstractmethod
    def send(self, combo: str) -> None:
        """Press and release a combo such as ``ctrl+shift+v``."""

    def active_window_class(self) -> str:
        """Lower-cased WM_CLASS of the focused window, if knowable."""
        return ""

    def close(self) -> None:
        pass


# --------------------------------------------------------------------- X11
_X11_NAMES = {
    "ctrl": "Control_L", "control": "Control_L", "shift": "Shift_L", "alt": "Alt_L",
    "super": "Super_L", "meta": "Super_L", "insert": "Insert", "ins": "Insert",
    "enter": "Return", "return": "Return", "space": "space", "tab": "Tab",
}
_X11_MODIFIERS = ("Control_L", "Control_R", "Shift_L", "Shift_R", "Alt_L", "Alt_R",
                  "Super_L", "Super_R", "Meta_L", "Meta_R", "ISO_Level3_Shift")


class X11KeySender(KeySender):
    """XTest via python-xlib: no extra binaries or permissions needed."""

    name = "x11"

    def __init__(self) -> None:
        from Xlib import XK, display

        self._XK = XK
        self.d = display.Display()
        if not self.d.has_extension("XTEST"):
            raise RuntimeError("X server lacks the XTEST extension")

    def _keycode(self, name: str) -> int:
        keysym = self._XK.string_to_keysym(_X11_NAMES.get(name, name))
        if not keysym:
            raise ValueError(f"unknown key {name!r}")
        code = self.d.keysym_to_keycode(keysym)
        if not code:
            raise ValueError(f"key {name!r} is not on the current keyboard layout")
        return code

    def _wait_for_modifiers_released(self, timeout: float = 1.5) -> None:
        """Don't let a still-held hotkey modifier (e.g. Super) corrupt the paste combo."""
        codes = {self.d.keysym_to_keycode(self._XK.string_to_keysym(n)) for n in _X11_MODIFIERS}
        codes.discard(0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            keymap = self.d.query_keymap()
            if not any(keymap[c // 8] & (1 << (c % 8)) for c in codes):
                return
            time.sleep(0.02)

    def send(self, combo: str) -> None:
        from Xlib import X
        from Xlib.ext import xtest

        codes = [self._keycode(k) for k in parse_combo(combo)]
        self._wait_for_modifiers_released()
        for code in codes:
            xtest.fake_input(self.d, X.KeyPress, code)
        for code in reversed(codes):
            xtest.fake_input(self.d, X.KeyRelease, code)
        self.d.sync()

    def active_window_class(self) -> str:
        from Xlib import X

        try:
            root = self.d.screen().root
            prop = root.get_full_property(self.d.intern_atom("_NET_ACTIVE_WINDOW"), X.AnyPropertyType)
            if not prop or not prop.value[0]:
                return ""
            win = self.d.create_resource_object("window", prop.value[0])
            wm_class = win.get_wm_class() or ()
            return " ".join(wm_class).lower()
        except Exception:
            log.debug("could not read active window class", exc_info=True)
            return ""

    def close(self) -> None:
        self.d.close()


# ----------------------------------------------------------- uinput / evdev
_EVDEV_NAMES = {
    "ctrl": "KEY_LEFTCTRL", "control": "KEY_LEFTCTRL", "shift": "KEY_LEFTSHIFT",
    "alt": "KEY_LEFTALT", "super": "KEY_LEFTMETA", "meta": "KEY_LEFTMETA",
    "insert": "KEY_INSERT", "ins": "KEY_INSERT", "enter": "KEY_ENTER", "return": "KEY_ENTER",
    "space": "KEY_SPACE", "tab": "KEY_TAB",
}


def _evdev_code(name: str) -> int:
    from evdev import ecodes

    key = _EVDEV_NAMES.get(name, f"KEY_{name.upper()}")
    if key not in ecodes.ecodes:
        raise ValueError(f"unknown key {name!r}")
    return ecodes.ecodes[key]


class UinputKeySender(KeySender):
    """Virtual keyboard through /dev/uinput (works on Wayland and X11; needs write access).

    Note: sends physical key positions, so a non-QWERTY layout may map 'v' elsewhere.
    """

    name = "uinput"

    def __init__(self) -> None:
        from evdev import UInput, ecodes

        keys = sorted({_evdev_code(n) for n in _EVDEV_NAMES} | {ecodes.KEY_V})
        self.ui = UInput({ecodes.EV_KEY: keys}, name="sttw-virtual-keyboard")
        time.sleep(0.2)  # give the compositor a moment to pick up the new device

    def send(self, combo: str) -> None:
        from evdev import ecodes

        codes = [_evdev_code(k) for k in parse_combo(combo)]
        for code in codes:
            self.ui.write(ecodes.EV_KEY, code, 1)
            self.ui.syn()
        for code in reversed(codes):
            self.ui.write(ecodes.EV_KEY, code, 0)
            self.ui.syn()

    def close(self) -> None:
        self.ui.close()


class YdotoolKeySender(KeySender):
    """``ydotool key`` (needs the ydotoold daemon running)."""

    name = "ydotool"

    def __init__(self) -> None:
        if not shutil.which("ydotool"):
            raise RuntimeError("ydotool not installed")

    def send(self, combo: str) -> None:
        codes = [_evdev_code(k) for k in parse_combo(combo)]
        args = [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]
        subprocess.run(["ydotool", "key", *args], check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def session_type() -> str:
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("XDG_SESSION_TYPE") == "wayland":
        return "wayland"
    return "x11"


def create_key_sender(backend: str) -> KeySender | None:
    """Return a sender, or None for clipboard-only mode."""
    if backend == "clipboard":
        return None
    if backend == "auto":
        order = [X11KeySender] if session_type() == "x11" else [UinputKeySender, YdotoolKeySender]
    else:
        order = {"x11": [X11KeySender], "wayland": [UinputKeySender, YdotoolKeySender],
                 "uinput": [UinputKeySender], "ydotool": [YdotoolKeySender]}[backend]
    errors = []
    for cls in order:
        try:
            return cls()
        except Exception as exc:
            errors.append(f"{cls.name}: {exc}")
    raise RuntimeError("no way to send keystrokes (" + "; ".join(errors) + ")")

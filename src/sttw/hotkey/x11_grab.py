"""Global hotkey through an X11 passive key grab (XGrabKey).

While the combo is held, the X server sends its key events only to us, so (unlike the
evdev backend) the key never reaches the focused application -- holding Super+Space
doesn't type spaces. We get both press and release, so push-to-talk works, and no
special permissions are needed. X11 sessions only.
"""

from __future__ import annotations

import logging
import re
import select
import threading
from typing import Callable

log = logging.getLogger(__name__)

AUTOREPEAT_WINDOW = 0.04  # s to wait after a release for the matching auto-repeat press


class GrabError(RuntimeError):
    pass


def parse_accelerator(accel: str) -> tuple[list[str], str]:
    """'<Super><Shift>space' -> (['super', 'shift'], 'space')"""
    mods = [m.lower() for m in re.findall(r"<([^>]+)>", accel)]
    key = re.sub(r"<[^>]+>", "", accel).strip()
    if not key:
        raise ValueError(f"no key in accelerator {accel!r}")
    return mods, key


class X11GrabHotkey(threading.Thread):
    def __init__(self, accelerator: str, on_press: Callable[[], None], on_release: Callable[[], None]):
        super().__init__(name="sttw-x11-hotkey", daemon=True)
        from Xlib import XK, X, display, error

        self.on_press = on_press
        self.on_release = on_release
        self._stop_event = threading.Event()
        self.d = display.Display()
        self.root = self.d.screen().root

        mod_masks = {
            "super": X.Mod4Mask, "meta": X.Mod4Mask, "control": X.ControlMask, "ctrl": X.ControlMask,
            "primary": X.ControlMask, "shift": X.ShiftMask, "alt": X.Mod1Mask,
        }
        mods, key = parse_accelerator(accelerator)
        unknown = [m for m in mods if m not in mod_masks]
        if unknown:
            raise ValueError(f"unsupported modifier(s) {unknown} in {accelerator!r}")
        self.mask = 0
        for m in mods:
            self.mask |= mod_masks[m]
        keysym = XK.string_to_keysym(key) or XK.string_to_keysym(key.lower())
        if not keysym:
            raise ValueError(f"unknown key {key!r} in {accelerator!r}")
        self.keycode = self.d.keysym_to_keycode(keysym)
        if not self.keycode:
            raise ValueError(f"key {key!r} is not on the current keyboard layout")

        # Grab with every combination of the lock modifiers so CapsLock/NumLock don't matter.
        catcher = error.CatchError(error.BadAccess)
        for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
            self.root.grab_key(self.keycode, self.mask | extra, True, X.GrabModeAsync,
                               X.GrabModeAsync, onerror=catcher)
        self.d.sync()
        if catcher.get_error():
            self._ungrab()
            raise GrabError(f"{accelerator} is already grabbed by another program "
                            "(e.g. a GNOME shortcut); free it or choose another key")
        log.info("x11 hotkey grabbed: %s", accelerator)

    def _ungrab(self) -> None:
        from Xlib import X

        for extra in (0, X.LockMask, X.Mod2Mask, X.LockMask | X.Mod2Mask):
            self.root.ungrab_key(self.keycode, self.mask | extra)
        self.d.sync()

    def stop(self) -> None:
        self._stop_event.set()

    def _wait(self, timeout: float) -> bool:
        if self.d.pending_events():
            return True
        ready, _, _ = select.select([self.d.fileno()], [], [], timeout)
        return bool(ready) or bool(self.d.pending_events())

    def run(self) -> None:
        from Xlib import X

        held = False
        pending_release = None  # a KeyRelease that may turn out to be auto-repeat
        try:
            while not self._stop_event.is_set():
                if not self._wait(AUTOREPEAT_WINDOW if pending_release else 0.5):
                    if pending_release is not None:  # no repeat press followed: real release
                        pending_release = None
                        held = False
                        self.on_release()
                    continue
                while self.d.pending_events():
                    ev = self.d.next_event()
                    if ev.type not in (X.KeyPress, X.KeyRelease) or ev.detail != self.keycode:
                        continue
                    if ev.type == X.KeyPress:
                        if pending_release is not None and ev.time == pending_release.time:
                            pending_release = None  # auto-repeat pair; still held
                            continue
                        if pending_release is not None:  # released then quickly pressed again
                            pending_release = None
                            self.on_release()
                            held = False
                        if not held:
                            held = True
                            self.on_press()
                    elif held:
                        pending_release = ev
        finally:
            try:
                self._ungrab()
                self.d.close()
            except Exception:
                pass


class KeyStateWatcher:
    """Answers "is the hotkey's main key physically held right now?" on X11.

    Used with the GNOME shortcut backend: GNOME tells us about presses (and fires again
    on every auto-repeat) but never about releases, so we poll the keyboard state.
    XQueryKeymap reports physical key state regardless of who holds a grab.
    """

    def __init__(self, accelerator: str):
        from Xlib import XK, display

        _, key = parse_accelerator(accelerator)
        self.d = display.Display()
        keysym = XK.string_to_keysym(key) or XK.string_to_keysym(key.lower())
        self.keycode = self.d.keysym_to_keycode(keysym) if keysym else 0
        if not self.keycode:
            self.d.close()
            raise ValueError(f"key {key!r} of {accelerator!r} is not on the current keyboard layout")

    def is_held(self) -> bool:
        keymap = self.d.query_keymap()
        return bool(keymap[self.keycode // 8] & (1 << (self.keycode % 8)))

    def close(self) -> None:
        self.d.close()

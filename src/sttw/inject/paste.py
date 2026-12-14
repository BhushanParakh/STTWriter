"""Insert text into the focused app: put it on the clipboard, send the paste keys,
then restore the previous clipboard contents (all MIME formats, not just text).

Must be used from the Qt main thread.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from typing import Any, Callable

from PySide6.QtCore import QMimeData, QTimer
from PySide6.QtGui import QClipboard, QGuiApplication

from sttw.inject.keys import KeySender, create_key_sender

log = logging.getLogger(__name__)


class _Clipboard:
    """Qt clipboard when we can own it (X11 / XWayland), else wl-copy."""

    def __init__(self) -> None:
        self.qt = QGuiApplication.platformName() == "xcb" or not shutil.which("wl-copy")
        self.cb: QClipboard = QGuiApplication.clipboard()

    def snapshot(self) -> Any:
        if self.qt:
            src = self.cb.mimeData(QClipboard.Mode.Clipboard)
            if src is None:
                return None
            copy = QMimeData()
            for fmt in src.formats():
                copy.setData(fmt, src.data(fmt))
            return copy
        try:
            return subprocess.run(["wl-paste", "--no-newline"], capture_output=True, timeout=2).stdout
        except Exception:
            return None

    def set_text(self, text: str) -> None:
        if self.qt:
            self.cb.setText(text, QClipboard.Mode.Clipboard)
        else:
            subprocess.run(["wl-copy"], input=text.encode(), timeout=2, check=True)

    def restore(self, snap: Any) -> None:
        if snap is None:
            return
        if self.qt:
            self.cb.setMimeData(snap, QClipboard.Mode.Clipboard)
        else:
            subprocess.run(["wl-copy"], input=snap, timeout=2)


class Paster:
    def __init__(self, cfg: dict[str, Any], notify: Callable[[str], None]):
        self.cfg = cfg["inject"]
        self.notify = notify
        self.clipboard = _Clipboard()
        self._sender: KeySender | None = None
        self._sender_error = ""
        try:
            self._sender = create_key_sender(self.cfg["backend"])
            log.info("key sender: %s", self._sender.name if self._sender else "clipboard-only")
        except Exception as exc:
            self._sender_error = str(exc)
            log.warning("cannot send keystrokes, falling back to clipboard-only: %s", exc)

    def close(self) -> None:
        if self._sender:
            self._sender.close()

    def _combo(self) -> str:
        if self._sender:
            wm_class = self._sender.active_window_class()
            if wm_class and any(t in wm_class.split() for t in self.cfg["terminal_classes"]):
                return self.cfg["terminal_paste_keys"]
        return self.cfg["paste_keys"]

    def insert(self, text: str) -> None:
        if not text:
            return
        if self.cfg["append_space"]:
            text += " "
        if not self._sender:
            self.clipboard.set_text(text)
            reason = f" ({self._sender_error})" if self._sender_error else ""
            self.notify(f"Transcript copied to clipboard — paste it with Ctrl+V{reason}")
            return

        snap = self.clipboard.snapshot() if self.cfg["restore_clipboard"] else None
        self.clipboard.set_text(text)
        combo = self._combo()

        def paste() -> None:
            try:
                self._sender.send(combo)
            except Exception as exc:
                log.exception("paste keystroke failed")
                self.notify(f"Couldn't paste ({exc}); the transcript is on the clipboard")
                return
            if snap is not None:
                # Give the target app time to read the clipboard before restoring it.
                QTimer.singleShot(600, lambda: self.clipboard.restore(snap))

        # Let the clipboard ownership settle before the app asks for it.
        QTimer.singleShot(60, paste)

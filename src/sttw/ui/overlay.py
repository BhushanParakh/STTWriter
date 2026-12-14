"""The small always-on-top panel at the bottom of the screen showing live text.

It never takes keyboard focus, so the paste lands in the window the user was in.
"""

from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QPoint, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

STATE_TEXT = {
    "loading": ("Loading model…", "#f0b429"),
    "listening": ("Listening", "#ef4444"),
    "finalizing": ("Finishing…", "#60a5fa"),
}
PLACEHOLDER = "Speak now…"
MAX_CHARS = 320  # only the tail of a long transcript is shown


class LevelMeter(QWidget):
    BARS = 5

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(34, 16)
        self._level = 0.0

    def set_level(self, level: float) -> None:
        # fast attack, slow release
        self._level = level if level > self._level else self._level * 0.8 + level * 0.2
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = self.width() / self.BARS
        for i in range(self.BARS):
            on = self._level * self.BARS * 1.4 > i
            p.setBrush(QColor("#e5e7eb") if on else QColor(255, 255, 255, 50))
            p.setPen(Qt.PenStyle.NoPen)
            h = self.height() * (0.35 + 0.65 * (i + 1) / self.BARS)
            p.drawRoundedRect(QRectF(i * w + 1, self.height() - h, w - 3, h), 1.5, 1.5)


class Overlay(QWidget):
    def __init__(self, ui_cfg: dict[str, Any], on_cancel: Callable[[], None], on_stop: Callable[[], None]):
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        if QGuiApplication.platformName() == "xcb":
            # override-redirect: exact positioning, no WM decoration, never focused
            flags |= Qt.WindowType.X11BypassWindowManagerHint
        super().__init__(None, flags)
        self.cfg = ui_cfg
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWindowTitle("STT Writer")

        font = QFont()
        font.setPointSize(int(ui_cfg["font_size"]))

        self.dot = QLabel("●")
        self.status = QLabel()
        self.status.setStyleSheet("color: #d1d5db; font-weight: 600;")
        self.meter = LevelMeter()
        self.hint = QLabel()
        self.hint.setStyleSheet("color: #9ca3af;")

        def small_button(text: str, tip: str, slot: Callable[[], None]) -> QPushButton:
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedHeight(22)
            b.setStyleSheet(
                "QPushButton { color: #d1d5db; background: rgba(255,255,255,0.08); border: none;"
                " border-radius: 11px; padding: 0 10px; }"
                "QPushButton:hover { background: rgba(255,255,255,0.18); }"
            )
            b.clicked.connect(slot)
            return b

        self.done_btn = small_button("Insert", "Stop and insert the text", on_stop)
        self.cancel_btn = small_button("✕", "Cancel (discard)", on_cancel)

        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.dot)
        top.addWidget(self.status)
        top.addWidget(self.meter)
        top.addStretch(1)
        top.addWidget(self.hint)
        top.addWidget(self.done_btn)
        top.addWidget(self.cancel_btn)

        self.text = QLabel(PLACEHOLDER)
        self.text.setFont(font)
        self.text.setWordWrap(True)
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        self.text.setStyleSheet("color: #f9fafb;")
        self.text.setMinimumHeight(self.text.fontMetrics().lineSpacing())

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 12, 14, 14)
        root.setSpacing(8)
        root.addLayout(top)
        root.addWidget(self.text)

        self._has_text = False

    # -- painting ----------------------------------------------------------
    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 16, 16)
        alpha = int(255 * float(self.cfg["opacity"]))
        p.fillPath(path, QColor(22, 22, 26, alpha))
        p.setPen(QPen(QColor(255, 255, 255, 40), 1))
        p.drawPath(path)

    # -- state -------------------------------------------------------------
    def begin(self, hint: str) -> None:
        self._has_text = False
        self.text.setText(PLACEHOLDER)
        self.text.setStyleSheet("color: #9ca3af;")
        self.hint.setText(hint)
        self.meter.set_level(0)
        self.set_state("listening")
        self._reposition()
        self.show()
        self.raise_()

    def set_state(self, state: str) -> None:
        label, color = STATE_TEXT.get(state, (state, "#9ca3af"))
        self.status.setText(label)
        self.dot.setStyleSheet(f"color: {color};")
        self.done_btn.setVisible(state != "finalizing")

    def set_level(self, level: float) -> None:
        self.meter.set_level(level)

    def set_text(self, text: str) -> None:
        if not text:
            return
        if not self._has_text:
            self._has_text = True
            self.text.setStyleSheet("color: #f9fafb;")
        if len(text) > MAX_CHARS:
            text = "…" + text[-MAX_CHARS:].split(" ", 1)[-1]
        self.text.setText(text)
        QTimer.singleShot(0, self._reposition)

    def flash_error(self, message: str) -> None:
        self.set_state("error")
        self.dot.setStyleSheet("color: #ef4444;")
        self.status.setText("Error")
        self.text.setText(message)
        self.text.setStyleSheet("color: #fca5a5;")
        self._reposition()
        self.show()
        QTimer.singleShot(4000, self.hide)

    def _reposition(self) -> None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        width = max(420, int(geo.width() * float(self.cfg["width_fraction"])))
        self.setFixedWidth(min(width, geo.width() - 32))
        self.adjustSize()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + geo.height() - self.height() - int(self.cfg["bottom_margin"])
        self.move(QPoint(x, y))

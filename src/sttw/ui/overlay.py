"""The always-on-top popup at the bottom of the screen: an animated voice blob with the
live transcript in a text bubble beneath it.

It never takes keyboard focus, so the paste lands in the window the user was in.
The blob design (and its settings under ``[ui.blob]``) came from an HTML prototype; it
uses only what QPainter does cheaply: radial gradients, polygon paths and Screen blending.
"""

from __future__ import annotations

import math
import time
from typing import Any, Callable

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

STATE_TEXT = {"loading": "Loading…", "listening": "Listening", "finalizing": "Finishing…",
              "cleaning": "Polishing…"}
BUSY_STATES = ("finalizing", "cleaning", "loading")
PLACEHOLDER = "Speak now…"
MAX_CHARS = 320  # only the tail of a long transcript is shown
RADIUS = 22  # bubble corner radius
SHADOW = 18  # room around the bubble for its soft shadow
ERROR_COLORS = ("#ff4d4d", "#ff8a8a", "#c81e1e")
GOLDEN = 2.399  # radians; spreads the layers' phases evenly


def _rgba(color: str, alpha: float) -> QColor:
    c = QColor(color)
    c.setAlphaF(max(0.0, min(1.0, alpha)))
    return c


class Blob(QWidget):
    """Overlapping translucent colour layers whose outlines ripple with the voice level.

    Each layer is a circle whose radius is modulated by three rotating sine harmonics; a
    louder voice makes the layers bigger and more distorted. Layers are combined with
    Screen blending, so overlaps brighten instead of muddying.
    """

    def __init__(self, cfg: dict[str, Any], parent: QWidget | None = None):
        super().__init__(parent)
        self.cfg = cfg  # the [ui.blob] table; replaced on config reload
        self.state = "listening"
        self.idle = True  # no words yet: gentle breathing
        self._level = 0.0  # smoothed like the old level meter (fast attack, slow release)
        self._shown = 0.0  # eased towards _level every frame so motion is fluid at 60 fps
        self._t = 0.0  # animation clock, advanced by swirl speed
        self._last = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self.resize_for(cfg)

    def resize_for(self, cfg: dict[str, Any]) -> None:
        self.cfg = cfg
        side = round(float(cfg["size"]) * 1.9)  # room for the halo and wobble
        self.setFixedSize(side, side)

    def set_level(self, level: float) -> None:
        self._level = level if level > self._level else self._level * 0.8 + level * 0.2

    def start(self) -> None:
        self._level = self._shown = 0.0
        self._last = time.monotonic()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = min(0.05, now - self._last)
        self._last = now
        self._shown += (self._level - self._shown) * min(1.0, dt * 18)
        self._t += dt * float(self.cfg["speed"]) * (2.4 if self.state in BUSY_STATES else 1.0)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        cfg = self.cfg
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        mx, my, r = w / 2, h / 2, float(cfg["size"]) / 2
        t = self._t
        colors = list(cfg["colors"])[:3] or ["#ffffff"]
        level = min(1.0, self._shown * float(cfg["gain"]))
        if self.state in BUSY_STATES:
            level = 0.12 + 0.08 * math.sin(t * 3)
        elif self.state == "error":
            level, colors = 0.08, list(ERROR_COLORS)
        elif self.idle:
            level = max(level, 0.06 + 0.04 * math.sin(t * 2.2))

        glow = float(cfg["glow"])
        if glow > 0:  # halo: a radial gradient instead of a (costly) blur
            g = QRadialGradient(QPointF(mx, my), r * (1.05 + 0.35 * level))
            g.setColorAt(0.2 / (1.05 + 0.35 * level), _rgba(colors[1 % len(colors)], 0.45 * glow * (0.35 + level)))
            g.setColorAt(1, _rgba(colors[1 % len(colors)], 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(g)
            p.drawEllipse(QPointF(mx, my), r * 1.45, r * 1.45)

        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
        wobble = float(cfg["wobble"]) * (0.05 + 0.45 * level)
        for i in range(int(cfg["layers"])):
            color = colors[i % len(colors)]
            ph = i * GOLDEN
            rot = t * (0.35 + 0.12 * i) * (1 if i % 2 else -1) + ph
            base = r * (0.5 + 0.38 * level - 0.025 * i)
            # each layer's centre drifts a little, more when loud
            ox = math.cos(rot * 0.7) * r * 0.12 * (0.3 + level)
            oy = math.sin(rot * 0.9) * r * 0.12 * (0.3 + level)
            poly = QPolygonF()
            for k in range(72):
                a = k / 72 * math.tau
                rr = base * (1 + wobble * (0.5 * math.sin(3 * a + rot)
                                           + 0.3 * math.sin(5 * a - 1.3 * rot + ph)
                                           + 0.2 * math.sin(2 * a + 0.6 * rot)))
                poly.append(QPointF(mx + ox + math.cos(a) * rr, my + oy + math.sin(a) * rr))
            g = QRadialGradient(QPointF(mx + ox, my + oy), base * 1.25)
            g.setColorAt(0, _rgba(color, 0.95))
            g.setColorAt(0.6, _rgba(color, 0.7))
            g.setColorAt(1, _rgba(color, 0))
            p.setBrush(g)
            p.drawPolygon(poly)

        # specular highlight, up and to the left
        hl = QPointF(mx - r * 0.15, my - r * 0.18)
        g = QRadialGradient(hl, r * 0.45)
        g.setColorAt(0, QColor(255, 255, 255, int(255 * (0.35 + 0.3 * level))))
        g.setColorAt(1, QColor(255, 255, 255, 0))
        p.setBrush(g)
        p.drawEllipse(QPointF(mx, my), r, r)


class Bubble(QWidget):
    """The dark rounded box holding the transcript and the controls."""

    def __init__(self, overlay: "Overlay"):
        super().__init__(overlay)
        self.overlay = overlay

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), RADIUS, RADIUS)
        alpha = int(255 * float(self.overlay.cfg["opacity"]))
        p.fillPath(path, QColor(22, 22, 26, alpha))
        p.setPen(QPen(QColor(255, 255, 255, 31), 1))
        p.drawPath(path)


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

        self.blob = Blob(ui_cfg["blob"])

        font = QFont()
        font.setPointSize(int(ui_cfg["font_size"]))
        self.text = QLabel(PLACEHOLDER)
        self.text.setFont(font)
        self.text.setWordWrap(True)
        self.text.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.text.setTextFormat(Qt.TextFormat.PlainText)

        self.status = QLabel()
        self.hint = QLabel()
        for label in (self.status, self.hint):
            label.setStyleSheet("color: #9ca3af;")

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

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.status)
        row.addStretch(1)
        row.addWidget(self.hint)
        row.addWidget(self.done_btn)
        row.addWidget(self.cancel_btn)

        self.bubble = Bubble(self)
        inner = QVBoxLayout(self.bubble)
        inner.setContentsMargins(16, 12, 16, 12)
        inner.setSpacing(8)
        inner.addWidget(self.text)
        inner.addLayout(row)

        root = QVBoxLayout(self)
        root.setContentsMargins(SHADOW, 0, SHADOW, SHADOW)
        root.setSpacing(4)
        root.addWidget(self.blob, 0, Qt.AlignmentFlag.AlignHCenter)
        root.addWidget(self.bubble)

        self._has_text = False

    # -- painting ----------------------------------------------------------
    def paintEvent(self, _event) -> None:  # noqa: N802
        # Soft drop shadow under the bubble: stacked translucent rounded rects, which is
        # far cheaper than QGraphicsDropShadowEffect while the blob animates next to it.
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        base = QRectF(self.bubble.geometry()).translated(0, 8)
        for i in range(SHADOW, 0, -3):
            p.setBrush(QColor(0, 0, 0, 7))
            p.drawRoundedRect(base.adjusted(-i * 0.6, -i * 0.3, i * 0.6, i * 0.6), RADIUS + i, RADIUS + i)

    # -- state -------------------------------------------------------------
    def _text_style(self, color: str) -> None:
        self.text.setStyleSheet(f"color: {color};")

    def begin(self, hint: str) -> None:
        self._has_text = False
        self.text.setText(PLACEHOLDER)
        self._text_style("#9ca3af")
        self.hint.setText(hint)
        self.blob.resize_for(self.cfg["blob"])  # pick up config reloads
        self.blob.idle = True
        self.set_state("listening")
        self._reposition()
        self.blob.start()
        self.show()
        self.raise_()

    def hideEvent(self, event) -> None:  # noqa: N802
        self.blob.stop()  # no animation work while hidden
        super().hideEvent(event)

    def set_state(self, state: str) -> None:
        self.blob.state = state
        self.status.setText(STATE_TEXT.get(state, state))
        self.done_btn.setVisible(state not in ("finalizing", "cleaning", "error"))

    def set_level(self, level: float) -> None:
        self.blob.set_level(level)

    def set_text(self, text: str) -> None:
        if not text:
            return
        if not self._has_text:
            self._has_text = True
            self.blob.idle = False
            self._text_style("#f9fafb")
        if len(text) > MAX_CHARS:
            text = "…" + text[-MAX_CHARS:].split(" ", 1)[-1]
        self.text.setText(text)
        QTimer.singleShot(0, self._reposition)

    def flash_error(self, message: str) -> None:
        self.set_state("error")
        self.status.setText("Error")
        self.hint.setText("")
        self.text.setText(message)
        self._text_style("#fca5a5")
        self._reposition()
        self.blob.start()
        self.show()
        QTimer.singleShot(4000, self.hide)

    def _reposition(self) -> None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        geo = screen.availableGeometry()
        bubble_w = min(int(self.cfg["width"]), geo.width() - 32)
        self.setFixedWidth(bubble_w + 2 * SHADOW)
        # A word-wrapped QLabel reports its height for whatever width it last had; size it
        # for the real text width (bubble minus its 16 px side margins) so no blank lines remain.
        self.text.setMinimumHeight(0)  # heightForWidth() is clamped by the previous fixed height
        self.text.setMaximumHeight(16_777_215)
        self.text.setFixedHeight(self.text.heightForWidth(bubble_w - 32))
        # Apply the new label height now (inner layout first), or adjustSize() sees the old one.
        self.bubble.layout().activate()
        self.layout().activate()
        self.adjustSize()
        x = geo.x() + (geo.width() - self.width()) // 2
        # bottom_margin is measured to the bubble, not to the invisible shadow margin
        y = geo.y() + geo.height() - self.height() + SHADOW - int(self.cfg["bottom_margin"])
        self.move(QPoint(x, y))

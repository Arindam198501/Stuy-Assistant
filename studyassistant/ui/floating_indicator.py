"""Small frameless always-on-top recording indicator.

Shows a pulsing red dot + elapsed time. It is click-through-light: draggable but
deliberately tiny so it doesn't cover the call. Lives in its own top-level
window so it floats over Zoom/Meet/Teams.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QWidget


class FloatingIndicator(QWidget):
    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool  # keep it off the taskbar
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(150, 40)

        self._dot = _Dot()
        self._time = QLabel("00:00:00")
        self._time.setStyleSheet("color: white; font-weight: 600; font-size: 13px;")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.addWidget(self._dot)
        lay.addWidget(self._time)
        lay.addStretch(1)

        self._drag_pos = None
        # Blink the dot once a second.
        self._blink = QTimer(self)
        self._blink.timeout.connect(self._dot.toggle)
        self._blink.start(600)

    def set_elapsed(self, seconds: float) -> None:
        s = int(seconds)
        self._time.setText(f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}")

    def set_paused(self, paused: bool) -> None:
        """Recording paused: steady amber dot + amber clock (no blinking)."""
        self._dot.set_paused(paused)
        if paused:
            self._blink.stop()
        else:
            self._blink.start(600)
        colour = "#e0a030" if paused else "white"
        self._time.setStyleSheet(
            f"color: {colour}; font-weight: 600; font-size: 13px;")

    # rounded dark pill background
    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QColor(20, 20, 24, 220))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(self.rect(), 14, 14)

    # let the user drag it out of the way
    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:
        if self._drag_pos is not None:
            self.move(e.globalPosition().toPoint() - self._drag_pos)


class _Dot(QLabel):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(14, 14)
        self._on = True
        self._paused = False

    def toggle(self) -> None:
        self._on = not self._on
        self.update()

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self._on = True
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._paused:
            p.setBrush(QColor(224, 160, 48))
        else:
            p.setBrush(QColor(224, 49, 49) if self._on else QColor(120, 30, 30))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(1, 1, 12, 12)

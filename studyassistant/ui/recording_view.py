"""Live transcript column — session title, mic toggle, start/stop, live feed.

The middle column of the app. Markers/timeline were removed by design: the
live transcript feed is the single source of what is happening. Q&A lives in
the AI panel (right column); recordings and folders live in the sidebar.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QSplitter, QTextEdit, QVBoxLayout, QWidget,
)


class RecordingView(QWidget):
    # Emitted for MainWindow to handle (it owns the controller + threads).
    start_requested = pyqtSignal(str)   # session title
    stop_requested = pyqtSignal()
    pause_toggled = pyqtSignal(bool)    # True = transcription paused
    mic_mute_toggled = pyqtSignal(bool)  # True = mute mic (mid-recording)

    def __init__(self) -> None:
        super().__init__()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._elapsed_provider = None  # set by MainWindow: callable -> float
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("Live Transcript")
        title.setObjectName("H1")
        header.addWidget(title)
        header.addStretch(1)
        self.timer_label = QLabel("00:00:00")
        self.timer_label.setStyleSheet("font-size: 22px; font-weight: 700;")
        header.addWidget(self.timer_label)
        root.addLayout(header)

        # Session title input
        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText(
            "Session title (e.g. 'Team sync' or 'Algorithms — Lecture 5')")
        root.addWidget(self.title_input)

        # Controls: mic toggle + start/stop
        controls = QHBoxLayout()
        self.mic_toggle = QCheckBox("🎙 Mic")
        self.mic_toggle.setChecked(True)
        self.mic_toggle.setToolTip(
            "Before Start: choose whether your voice is recorded at all.\n"
            "During recording: works as MUTE/UNMUTE — unticking mutes the "
            "microphone device system-wide (the recording gets silence, and "
            "other apps like Zoom won't hear you either).")
        self.mic_toggle.toggled.connect(self._on_mic_toggled)
        self.start_btn = QPushButton("● Start recording")
        self.start_btn.setObjectName("Primary")
        self.start_btn.clicked.connect(self._on_start)
        self.pause_btn = QPushButton("⏸ Pause transcription")
        self.pause_btn.setCheckable(True)
        self.pause_btn.setEnabled(False)
        self.pause_btn.setToolTip(
            "Pause the live transcript (recording continues). While paused, "
            "anything YOU say on the mic is added to your notes instead, and "
            "the paused stretch is left out of the final transcript.")
        self.pause_btn.toggled.connect(self._on_pause_toggled)
        self.stop_btn = QPushButton("■ Stop")
        self.stop_btn.setObjectName("Danger")
        self.stop_btn.clicked.connect(self.stop_requested.emit)
        self.stop_btn.setEnabled(False)
        controls.addWidget(self.mic_toggle)
        controls.addStretch(1)
        controls.addWidget(self.start_btn)
        controls.addWidget(self.pause_btn)
        controls.addWidget(self.stop_btn)
        root.addLayout(controls)

        self.status = QLabel("Idle")
        self.status.setObjectName("Muted")
        root.addWidget(self.status)

        # Live feed on top, a personal notes pad below — drag the divider to
        # resize. Notes are saved into the session automatically on Stop.
        self.feed = QListWidget()
        self.feed.setWordWrap(True)

        notes_wrap = QWidget()
        nv = QVBoxLayout(notes_wrap)
        nv.setContentsMargins(0, 6, 0, 0)
        nv.setSpacing(4)
        nv.addWidget(QLabel("My notes  (saved with the session when you stop)"))
        self.notes_input = QTextEdit()
        self.notes_input.setAcceptRichText(False)
        self.notes_input.setPlaceholderText(
            "Jot thoughts while the meeting runs — they're stored with the "
            "recording and appear in its My Notes tab and exports.")
        nv.addWidget(self.notes_input)

        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        split.addWidget(self.feed)
        split.addWidget(notes_wrap)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        split.setSizes([340, 130])
        root.addWidget(split, 1)

    # ---- wiring from MainWindow --------------------------------------
    def bind_elapsed(self, provider) -> None:
        self._elapsed_provider = provider

    # ---- state transitions -------------------------------------------
    def _on_start(self) -> None:
        title = self.title_input.text().strip()
        # Disable immediately so a slow start sequence (or a double-click) can't
        # kick off a second recording. MainWindow re-enables via set_recording()
        # — set_recording(True) on success, set_recording(False) if start fails.
        self.start_btn.setEnabled(False)
        self.title_input.setEnabled(False)
        self.status.setText("Starting…")
        self.start_requested.emit(title)

    def set_recording(self, on: bool) -> None:
        self.start_btn.setEnabled(not on)
        self.title_input.setEnabled(not on)
        # During a recording the mic checkbox becomes a live MUTE control —
        # but only if the recording actually includes the mic.
        self.mic_toggle.setEnabled(self.mic_toggle.isChecked() if on else True)
        self.stop_btn.setEnabled(on)
        self.pause_btn.setEnabled(on)
        if not on and self.pause_btn.isChecked():
            self.pause_btn.setChecked(False)  # reset without leaving it stuck
        self.status.setText("Recording…" if on else "Idle")
        if on:
            self._mic_at_start = self.mic_toggle.isChecked()
            self.feed.clear()
            self.notes_input.clear()  # fresh notepad for the new session
            # Live transcript arrives in chunks once the first audio segment is
            # captured + transcribed, so show a hint until it does.
            QListWidgetItem("🎙  Listening… live transcript will appear here.",
                            self.feed)
            self._timer.start(500)
        else:
            self._timer.stop()
            # Restore the pre-recording mic choice (a mid-recording mute must
            # not silently exclude the mic from the NEXT recording).
            self.mic_toggle.setText("🎙 Mic")
            self.mic_toggle.setChecked(getattr(self, "_mic_at_start", True))

    def _on_mic_toggled(self, checked: bool) -> None:
        if not self.stop_btn.isEnabled():
            return  # before Start: plain include-mic choice, handled at start
        muted = not checked
        self.mic_toggle.setText("🎙 Mic (muted)" if muted else "🎙 Mic")
        QListWidgetItem("🔇  Mic muted." if muted else "🎙  Mic unmuted.",
                        self.feed)
        self.feed.scrollToBottom()
        self.mic_mute_toggled.emit(muted)

    def _on_pause_toggled(self, paused: bool) -> None:
        self.pause_btn.setText("▶ Resume transcription" if paused
                               else "⏸ Pause transcription")
        if self.stop_btn.isEnabled():  # only meaningful while recording
            self.status.setText(
                "Recording…  (transcription paused — mic speech goes to notes)"
                if paused else "Recording…")
            QListWidgetItem("⏸  Transcription paused — speak to add notes, "
                            "or press Resume." if paused else
                            "▶  Transcription resumed.", self.feed)
            self.feed.scrollToBottom()
            self.pause_toggled.emit(paused)

    def append_voice_note(self, text: str) -> None:
        """Add a dictated note (mic speech captured while paused)."""
        self.notes_input.append(f"🎤 {text}")

    def _tick(self) -> None:
        if self._elapsed_provider:
            self.timer_label.setText(_hms(self._elapsed_provider()))

    def add_live_text(self, timestamp: float, text: str) -> None:
        """Append a streamed transcript chunk to the live feed."""
        # Drop the "Listening…" placeholder once real text starts arriving.
        if self.feed.count() == 1 and self.feed.item(0).text().startswith("🎙"):
            self.feed.takeItem(0)
        QListWidgetItem(f"[{_hms(timestamp)}]  {text}", self.feed)
        self.feed.scrollToBottom()

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def reset_timer(self) -> None:
        self.timer_label.setText("00:00:00")


def _hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"

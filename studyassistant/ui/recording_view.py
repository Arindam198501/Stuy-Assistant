"""Live transcript column — session title, mic toggle, start/stop, live feed.

The middle column of the app. Markers/timeline were removed by design: the
live transcript feed is the single source of what is happening. Q&A lives in
the AI panel (right column); recordings and folders live in the sidebar.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer, pyqtSignal

from ..utils.windows import IS_WINDOWS, list_windows
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QSplitter, QTextEdit, QVBoxLayout, QWidget,
)


def _at_bottom(list_widget: QListWidget) -> bool:
    sb = list_widget.verticalScrollBar()
    return sb.value() >= sb.maximum() - 8


class _SourceCombo(QComboBox):
    """Combo that re-reads the open windows every time it is opened, so the
    list is never stale (no need to press refresh after opening Zoom)."""

    def __init__(self, before_popup) -> None:
        super().__init__()
        self._before_popup = before_popup

    def showPopup(self) -> None:  # noqa: N802 (Qt naming)
        self._before_popup()
        super().showPopup()


class RecordingView(QWidget):
    # Emitted for MainWindow to handle (it owns the controller + threads).
    start_requested = pyqtSignal(str)   # session title
    stop_requested = pyqtSignal()
    pause_toggled = pyqtSignal(bool)    # True = transcription paused
    record_pause_toggled = pyqtSignal(bool)  # True = whole recording paused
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

        # What to record: whole desktop or one app window. Transcription,
        # on-screen OCR and notes work the same for either.
        src_row = QHBoxLayout()
        src_row.addWidget(QLabel("Record:"))
        self._src_capture = "screen"   # remembered choice (from config)
        self._src_title = ""
        self.source_combo = _SourceCombo(self.refresh_sources)
        self.source_combo.setMinimumWidth(320)
        self.source_combo.setToolTip(
            "Full desktop records everything on screen.\n"
            "Pick a window to record just that app (e.g. Zoom, Teams, Chrome). "
            "It's brought to the front when you press Start — keep it there "
            "and don't move it while recording.\n"
            "Audio, live transcript, slide OCR and notes work the same either way.")
        src_row.addWidget(self.source_combo, 1)
        root.addLayout(src_row)
        self.refresh_sources()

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
        self.video_toggle = QCheckBox("🖥 Screen video")
        self.video_toggle.setChecked(True)
        self.video_toggle.setToolTip(
            "On: record the screen as video (whole screen, or the window "
            "picked in the Record list) together with the audio.\n"
            "Off: audio only — live transcript, notes and summary work the "
            "same; slide/on-screen text capture is skipped.")
        self.video_toggle.toggled.connect(self._on_video_toggled)
        self.transcript_toggle = QCheckBox("📝 Transcript")
        self.transcript_toggle.setChecked(True)
        self.transcript_toggle.setToolTip(
            "On: live transcript while recording, then transcript, notes and "
            "AI summary.\n"
            "Off: record only (video + audio) — nothing is transcribed. You can "
            "still make a transcript and subtitles later with 'CC Make "
            "subtitles' on the recording's page.")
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
        self.rec_pause_btn = QPushButton("⏸ Pause recording")
        self.rec_pause_btn.setCheckable(True)
        self.rec_pause_btn.setEnabled(False)
        self.rec_pause_btn.setToolTip(
            "Pause the whole recording — screen video, your mic and system "
            "audio all stop being captured. The paused stretch is left out of "
            "the saved video and the transcript entirely; Resume continues "
            "the same recording.")
        self.rec_pause_btn.toggled.connect(self._on_rec_pause_toggled)
        self.stop_btn = QPushButton("■ Stop")
        self.stop_btn.setObjectName("Danger")
        self.stop_btn.clicked.connect(self.stop_requested.emit)
        self.stop_btn.setEnabled(False)
        controls.addWidget(self.mic_toggle)
        controls.addWidget(self.video_toggle)
        controls.addWidget(self.transcript_toggle)
        controls.addStretch(1)
        controls.addWidget(self.start_btn)
        controls.addWidget(self.stop_btn)
        root.addLayout(controls)

        pauses = QHBoxLayout()
        pauses.addWidget(self.rec_pause_btn)
        pauses.addWidget(self.pause_btn)
        pauses.addStretch(1)
        root.addLayout(pauses)

        self.status = QLabel("Idle")
        self.status.setObjectName("Muted")
        root.addWidget(self.status)

        # Live feed on top, a personal notes pad below — drag the divider to
        # resize. Notes are saved into the session automatically on Stop.
        self.feed = QListWidget()
        self.feed.setWordWrap(True)
        # Smooth wheel scrolling (default per-item scrolling jumps a whole
        # wrapped paragraph per notch).
        self.feed.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)

        notes_wrap = QWidget()
        nv = QVBoxLayout(notes_wrap)
        nv.setContentsMargins(0, 6, 0, 0)
        nv.setSpacing(4)
        nv.addWidget(QLabel("My notes  (saved with the session when you stop)"))
        self.notes_input = QTextEdit()
        self.notes_input.verticalScrollBar().setSingleStep(12)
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

    # ---- recording source (full desktop / one window) -----------------
    def set_source_defaults(self, capture: str, window_title: str = "") -> None:
        """Pre-select the last-used source (from config.yaml)."""
        self._src_capture = capture or "screen"
        self._src_title = window_title or ""
        self.source_combo.clear()  # so refresh uses these, not the old pick
        self.refresh_sources()

    def refresh_sources(self) -> None:
        """Rebuild the list: Full desktop, [config region], open windows."""
        # Keep whatever is selected right now, else the remembered default.
        cur = self.source_combo.currentData()
        want_cap, want_title = cur if cur else (self._src_capture, self._src_title)
        combo = self.source_combo
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("🖥  Whole screen", ("screen", ""))
        if self._src_capture == "region":
            combo.addItem("▭  Screen region (set in config.yaml)", ("region", ""))
        titles = list_windows() if IS_WINDOWS else []
        if want_cap == "window" and want_title and want_title not in titles:
            # Last-used window isn't open right now: keep it listed so the
            # choice isn't silently lost (Start will say if it can't be found).
            titles.append(want_title)
        for t in titles:
            shown = t if len(t) <= 70 else t[:67] + "…"
            combo.addItem(f"🗔  {shown}", ("window", t))
            combo.setItemData(combo.count() - 1, t, Qt.ItemDataRole.ToolTipRole)
        idx = 0
        for i in range(combo.count()):
            if combo.itemData(i) == (want_cap, want_title if want_cap == "window" else ""):
                idx = i
                break
        combo.setCurrentIndex(idx)
        combo.blockSignals(False)

    def capture_choice(self) -> tuple[str, str]:
        """(capture, window_title) — capture is 'screen', 'region' or 'window'."""
        data = self.source_combo.currentData()
        return tuple(data) if data else ("screen", "")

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
        self.source_combo.setEnabled(not on and self.video_toggle.isChecked())
        self.video_toggle.setEnabled(not on)
        self.transcript_toggle.setEnabled(not on)
        # During a recording the mic checkbox becomes a live MUTE control —
        # but only if the recording actually includes the mic.
        self.mic_toggle.setEnabled(self.mic_toggle.isChecked() if on else True)
        self.stop_btn.setEnabled(on)
        # Pausing the transcript means nothing when not transcribing.
        self.pause_btn.setEnabled(on and self.transcript_toggle.isChecked())
        if not on and self.pause_btn.isChecked():
            self.pause_btn.setChecked(False)  # reset without leaving it stuck
        self.rec_pause_btn.setEnabled(on)
        if not on and self.rec_pause_btn.isChecked():
            self.rec_pause_btn.setChecked(False)  # stop_btn already disabled:
        self.show_rec_paused(False)               # resets look, emits nothing
        self.status.setText("Recording…" if on else "Idle")
        if on:
            self._mic_at_start = self.mic_toggle.isChecked()
            self._status_before_pause = ""
            self.feed.clear()
            self.notes_input.clear()  # fresh notepad for the new session
            # Live transcript arrives in chunks once the first audio segment is
            # captured + transcribed, so show a hint until it does.
            QListWidgetItem(
                "🎙  Listening… live transcript will appear here."
                if self.transcript_toggle.isChecked() else
                "🎬  Recording only — no transcript. Make one (and subtitles) "
                "later from the recording's page.", self.feed)
            self._timer.start(500)
        else:
            self._timer.stop()
            # Restore the pre-recording mic choice (a mid-recording mute must
            # not silently exclude the mic from the NEXT recording).
            self.mic_toggle.setText("🎙 Mic")
            self.mic_toggle.setChecked(getattr(self, "_mic_at_start", True))

    def _on_video_toggled(self, checked: bool) -> None:
        # The Record list only matters when the screen is being recorded.
        if not self.stop_btn.isEnabled():
            self.source_combo.setEnabled(checked)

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

    def _on_rec_pause_toggled(self, paused: bool) -> None:
        if not self.stop_btn.isEnabled():
            return  # programmatic reset after Stop
        if paused:
            self._status_before_pause = self.status.text()
        self.show_rec_paused(paused)
        QListWidgetItem("⏸  Recording paused — nothing is being captured. "
                        "Press Resume to continue." if paused else
                        "▶  Recording resumed.", self.feed)
        if _at_bottom(self.feed) or paused:
            self.feed.scrollToBottom()
        self.record_pause_toggled.emit(paused)

    def show_rec_paused(self, paused: bool) -> None:
        """Paused/recording look, without emitting anything (also used to
        revert the UI if MainWindow couldn't pause/resume)."""
        self.rec_pause_btn.setText("▶ Resume recording" if paused
                                   else "⏸ Pause recording")
        self.timer_label.setStyleSheet(
            "font-size: 22px; font-weight: 700;"
            + (" color: #e0a030;" if paused else ""))
        recording = self.stop_btn.isEnabled()
        # Nothing is captured while paused, so a transcription pause is moot.
        self.pause_btn.setEnabled(recording and not paused
                                  and self.transcript_toggle.isChecked())
        if recording:
            self.status.setText(
                "⏸ Recording paused — screen, mic and system audio are not "
                "being captured" if paused else
                getattr(self, "_status_before_pause", "") or "Recording…")

    def revert_rec_pause(self, paused: bool) -> None:
        """Put the button back to ``paused`` without re-triggering it."""
        self.rec_pause_btn.blockSignals(True)
        self.rec_pause_btn.setChecked(paused)
        self.rec_pause_btn.blockSignals(False)
        self.show_rec_paused(paused)

    def add_notice(self, text: str) -> None:
        """A warning/info line in the live feed (e.g. microphone fallback)."""
        QListWidgetItem(text, self.feed)
        self.feed.scrollToBottom()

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
        follow = _at_bottom(self.feed)
        minute = int(timestamp // 60)
        last = self.feed.item(self.feed.count() - 1) if self.feed.count() else None
        if last is not None and last.data(Qt.ItemDataRole.UserRole) == minute:
            # Same minute: grow the current paragraph instead of a new line.
            last.setText(f"{last.text()} {text}")
        else:
            item = QListWidgetItem(f"[{_hms(minute * 60)}]  {text}", self.feed)
            item.setData(Qt.ItemDataRole.UserRole, minute)
        if follow:  # follow the feed, but never yank the user up from reading
            self.feed.scrollToBottom()

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def reset_timer(self) -> None:
        self.timer_label.setText("00:00:00")


def _hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"

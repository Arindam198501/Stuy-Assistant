"""Main window — three columns:

  [ Sidebar: recordings + folders ] [ Live transcript / Review ] [ AI Prompt ]

The sidebar lists past recordings, optionally organised into folders (plain
subdirectories of the sessions dir). The middle column is the live-recording
view, swapped for the review view (summary / notes / transcript) when a past
recording is opened. The right column answers questions — against the live
transcript while recording, or against the opened recording afterwards.
This class owns the RecordingController and all worker threads.
"""
from __future__ import annotations

import shutil
from functools import partial
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QFileDialog, QHBoxLayout, QInputDialog, QMessageBox, QPushButton,
    QSplitter, QStackedWidget, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QWidget,
)

from ..config import AppConfig, load_config
from ..core import exporter, pipeline, summarizer
from ..core.ocr import OCRResult
from ..core.session import Session
from .ai_panel import AIPanel
from .floating_indicator import FloatingIndicator
from .recording_view import RecordingView
from .review_view import ReviewView
from .settings_dialog import SettingsDialog
from .theme import stylesheet
from .workers import FuncWorker

_IS_FOLDER = Qt.ItemDataRole.UserRole + 1
_PATH_ROLE = Qt.ItemDataRole.UserRole


class MainWindow(QWidget):
    # Bridges background threads (live transcriber) onto the Qt thread —
    # touching widgets is only safe from the GUI thread.
    _live_text = pyqtSignal(float, str)
    _voice_note = pyqtSignal(str)

    def __init__(self, config: AppConfig) -> None:
        super().__init__()
        self.config = config
        self.setWindowTitle("Study Assistant")
        self.resize(1320, 760)

        self.controller: pipeline.RecordingController | None = None
        self.last_ocr: OCRResult = OCRResult()
        self.current_session: Session | None = None
        self._worker: FuncWorker | None = None
        self._qa_worker: FuncWorker | None = None  # live ask-AI calls
        self._live_buffer: list[str] = []  # timestamped live-transcript lines

        self.indicator = FloatingIndicator()

        self._build()
        self.record_view.mic_toggle.setChecked(
            bool(config.get("recording.mic_enabled", True)))
        self._live_text.connect(self._on_live_text)
        self._voice_note.connect(self.record_view.append_voice_note)
        self._dictation = None  # active MicDictation while dictating a note
        self._refresh_tree()
        # Pre-load the local LLM in the background so the first AI question
        # doesn't pay its ~30s cold start.
        summarizer.start_ollama_keepalive(config)
        # Likewise pre-load the Whisper model so the live transcript starts
        # within seconds of the first recording instead of ~30s in.
        self._preload_transcriber(config)

    @staticmethod
    def _preload_transcriber(config) -> None:
        import threading

        from ..core.transcriber import build_transcriber

        def load() -> None:
            try:
                t = build_transcriber(config)
                if hasattr(t, "preload"):
                    t.preload()
            except Exception:
                pass  # best effort — the lazy path still works

        threading.Thread(target=load, daemon=True).start()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- column 1: sidebar (recordings + folders) -----------------
        side = QVBoxLayout()
        side.setContentsMargins(12, 16, 12, 16)
        side.setSpacing(8)

        new_rec = QPushButton("●  New recording")
        new_rec.setObjectName("Primary")
        new_rec.clicked.connect(self._show_record_view)
        side.addWidget(new_rec)

        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.itemDoubleClicked.connect(self._open_tree_item)
        side.addWidget(self.tree, 1)

        row = QHBoxLayout()
        folder_btn = QPushButton("📁 New folder")
        folder_btn.clicked.connect(self._new_folder)
        del_btn = QPushButton("🗑")
        del_btn.setToolTip("Delete the selected recording or empty folder")
        del_btn.clicked.connect(self._delete_selected)
        row.addWidget(folder_btn, 1)
        row.addWidget(del_btn)
        side.addLayout(row)

        settings_btn = QPushButton("⚙  Settings")
        settings_btn.clicked.connect(self._open_settings)
        side.addWidget(settings_btn)

        side_w = QWidget()
        side_w.setLayout(side)
        side_w.setMinimumWidth(220)

        # ---- column 2: live transcript / review -----------------------
        self.stack = QStackedWidget()
        self.record_view = RecordingView()
        self.review_view = ReviewView()
        self.stack.addWidget(self.record_view)  # 0
        self.stack.addWidget(self.review_view)  # 1
        self.stack.setMinimumWidth(360)

        # ---- column 3: AI prompt --------------------------------------
        self.ai_panel = AIPanel()
        self.ai_panel.setMinimumWidth(280)

        # Adjustable columns: drag the dividers to resize; the middle column
        # absorbs window resizes.
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(side_w)
        splitter.addWidget(self.stack)
        splitter.addWidget(self.ai_panel)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([300, 580, 420])
        root.addWidget(splitter)

        # Wire view signals
        self.record_view.start_requested.connect(self._start_recording)
        self.record_view.stop_requested.connect(self._stop_recording)
        self.record_view.pause_toggled.connect(self._on_pause_toggled)
        self.record_view.mic_mute_toggled.connect(self._on_mic_mute)
        self.review_view.dictate_toggled.connect(self._on_dictate_toggled)
        self.ai_panel.ask_requested.connect(self._ask_question)
        self.review_view.regenerate_requested.connect(self._generate_summary)
        self.review_view.export_md_requested.connect(partial(self._export, "md"))
        self.review_view.export_pdf_requested.connect(partial(self._export, "pdf"))
        self.review_view.save_requested.connect(self._save_review_edits)

    # ---- sidebar: tree of folders + recordings ------------------------
    def _refresh_tree(self) -> None:
        self.tree.clear()
        base = self.config.sessions_dir

        def session_item(folder: Path) -> QTreeWidgetItem:
            try:
                title = Session.load(folder).title
            except Exception:
                title = folder.name
            item = QTreeWidgetItem([f"🎬 {title}"])
            item.setToolTip(0, folder.name)
            item.setData(0, _PATH_ROLE, str(folder))
            item.setData(0, _IS_FOLDER, False)
            return item

        def is_session(p: Path) -> bool:
            return p.is_dir() and (p / "session.json").exists()

        dirs = sorted((p for p in base.iterdir() if p.is_dir()),
                      key=lambda p: p.name)
        folders = [p for p in dirs if not is_session(p)]
        sessions = sorted((p for p in dirs if is_session(p)),
                          key=lambda p: p.name, reverse=True)

        for folder in folders:
            fitem = QTreeWidgetItem([f"📁 {folder.name}"])
            fitem.setData(0, _PATH_ROLE, str(folder))
            fitem.setData(0, _IS_FOLDER, True)
            for sub in sorted(folder.iterdir(), key=lambda p: p.name,
                              reverse=True):
                if is_session(sub):
                    fitem.addChild(session_item(sub))
            self.tree.addTopLevelItem(fitem)
        for s in sessions:
            self.tree.addTopLevelItem(session_item(s))
        self.tree.expandAll()

    def _selected_folder(self) -> Path:
        """Folder new recordings go into: the selected folder, the folder of
        the selected recording, or the sessions root."""
        item = self.tree.currentItem()
        if item is None:
            return self.config.sessions_dir
        if item.data(0, _IS_FOLDER):
            return Path(item.data(0, _PATH_ROLE))
        parent = item.parent()
        if parent is not None and parent.data(0, _IS_FOLDER):
            return Path(parent.data(0, _PATH_ROLE))
        return self.config.sessions_dir

    def _new_folder(self) -> None:
        name, ok = QInputDialog.getText(self, "New folder",
                                        "Folder name (e.g. a subject or team):")
        name = name.strip()
        if not ok or not name:
            return
        safe = "".join(c for c in name if c.isalnum() or c in " -_").strip()
        if not safe:
            return
        (self.config.sessions_dir / safe).mkdir(exist_ok=True)
        self._refresh_tree()

    def _open_tree_item(self, item: QTreeWidgetItem) -> None:
        if item.data(0, _IS_FOLDER):
            return
        try:
            session = Session.load(Path(item.data(0, _PATH_ROLE)))
        except Exception as exc:
            QMessageBox.warning(self, "Could not open", str(exc))
            return
        self._show_review(session)

    def _delete_selected(self) -> None:
        item = self.tree.currentItem()
        if item is None:
            QMessageBox.information(self, "No selection",
                                    "Select a recording or folder first.")
            return
        path = Path(item.data(0, _PATH_ROLE))
        if item.data(0, _IS_FOLDER):
            if any(path.iterdir()):
                QMessageBox.information(
                    self, "Folder not empty",
                    "Delete or move its recordings first.")
                return
            path.rmdir()
            self._refresh_tree()
            return
        resp = QMessageBox.warning(
            self, "Delete recording?",
            f"Permanently delete this recording and all its files "
            f"(video, transcript, notes, exports)?\n\n{item.text(0)}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if resp != QMessageBox.StandardButton.Yes:
            return
        try:
            shutil.rmtree(path)
        except OSError as exc:
            QMessageBox.critical(self, "Delete failed",
                                 f"{path.name}: {exc} (a file may be in use)")
        if (self.current_session and self.current_session.folder
                and Path(self.current_session.folder) == path):
            self.current_session = None
            self._show_record_view()
        self._refresh_tree()

    # ---- middle column switching --------------------------------------
    def _show_record_view(self) -> None:
        self.stack.setCurrentIndex(0)
        if not self.controller:
            self.ai_panel.set_context_hint(
                "Start a recording, then ask about what's being said.")

    def _show_review(self, session: Session) -> None:
        self.current_session = session
        self.review_view.load_session(session)
        self.stack.setCurrentIndex(1)
        if not self.controller:
            self.ai_panel.set_context_hint(
                f"Asking about: {session.title}")

    # ---- live text -----------------------------------------------------
    def _on_live_text(self, ts: float, text: str) -> None:
        self.record_view.add_live_text(ts, text)
        # Keep the running transcript so live ask-AI questions have context.
        s = int(ts)
        self._live_buffer.append(
            f"[{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}] {text}")

    # ---- recording lifecycle -------------------------------------------
    def _start_recording(self, title: str) -> None:
        # Re-read config.yaml so edits made since launch (e.g. audio devices set
        # in Settings or by hand) take effect without needing an app restart.
        self.config = load_config()
        mic_on = self.record_view.mic_toggle.isChecked()
        self.config.raw.setdefault("recording", {})["mic_enabled"] = mic_on
        self.config.save()
        session = Session.new(self._selected_folder(), title)
        try:
            self.controller = pipeline.RecordingController(
                self.config, session, on_live_text=self._live_text.emit,
                on_voice_note=self._voice_note.emit)
            self.controller.start()
        except Exception as exc:
            QMessageBox.critical(self, "Could not start recording", str(exc))
            self.record_view.set_recording(False)
            return
        self.current_session = session
        self._live_buffer = []  # fresh context for this session's ask-AI
        self.stack.setCurrentIndex(0)
        self.ai_panel.set_context_hint("Asking about the live session.")
        self.record_view.bind_elapsed(lambda: self.controller.elapsed)
        self.record_view.set_recording(True)
        self._position_indicator()
        self.indicator.show()

    def _stop_recording(self) -> None:
        if not self.controller:
            return
        self._restore_mic()
        self.record_view.set_recording(False)
        self.indicator.hide()
        # Do ALL the heavy stop work off the GUI thread: controller.stop()
        # finalises the recording and stops the OCR/live-transcribe workers,
        # then post_process transcribes + extracts notes.
        controller = self.controller
        self.controller = None
        cfg = self.config
        # Grab the live notes on the GUI thread; the worker attaches them to
        # the session so they're saved automatically with everything else.
        live_notes = self.record_view.notes_input.toPlainText().strip()

        def work(prog):
            prog("Finalizing recording…")
            session = controller.stop()        # saves session.json
            notes = live_notes
            # A voice note spoken while paused right up to Stop is flushed
            # synchronously by controller.stop() — fold it in.
            if controller.pending_voice_note:
                extra = f"🎤 {controller.pending_voice_note}"
                notes = f"{notes}\n{extra}" if notes else extra
            if notes:
                session.user_notes = notes
            ocr = controller.ocr_result
            self.last_ocr = ocr
            return pipeline.post_process(cfg, session, ocr, prog)

        self._run_worker(
            work,
            on_done=self._on_post_processed,
            on_status=self.record_view.set_status,
        )

    def _on_post_processed(self, session: Session) -> None:
        self.record_view.reset_timer()
        self.record_view.set_status("Idle")
        self._refresh_tree()
        self._show_review(session)

    # ---- pause / mute / dictation -----------------------------------------
    def _on_pause_toggled(self, paused: bool) -> None:
        if not self.controller:
            return
        self.controller.set_transcription_paused(paused)
        # Also toggle media playback (YouTube, videos) so the speakers go
        # quiet while dictating a note — the mic can't pick up what isn't
        # playing. Live calls (Zoom) are unaffected by the media key; there
        # the echo filter handles the bleed instead.
        if self.config.get("recording.pause_media_on_pause", True):
            try:
                import ctypes
                VK_MEDIA_PLAY_PAUSE = 0xB3
                ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
                ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 2, 0)
            except Exception:
                pass

    def _on_mic_mute(self, muted: bool) -> None:
        from ..utils.mic_control import set_mic_mute
        ok, detail = set_mic_mute(
            self.config.get("recording.mic_device", "") or "", muted)
        if ok:
            self._mic_muted = muted
        else:
            QMessageBox.warning(self, "Mic mute failed", detail)

    def _restore_mic(self) -> None:
        """Never leave the user's microphone muted after we're done."""
        if getattr(self, "_mic_muted", False):
            from ..utils.mic_control import set_mic_mute
            set_mic_mute(self.config.get("recording.mic_device", "") or "",
                         False)
            self._mic_muted = False

    def _on_dictate_toggled(self, on: bool) -> None:
        """Voice note on a finished recording (review screen)."""
        from ..core.dictation import MicDictation
        from ..core.transcriber import build_transcriber

        if on:
            if self.controller:
                QMessageBox.information(
                    self, "Recording in progress",
                    "Use ⏸ Pause transcription instead — while paused, your "
                    "mic speech is added to the notes automatically.")
                self.review_view.dictate_btn.setChecked(False)
                return
            try:
                self._dictation = MicDictation(
                    self.config.get("recording.mic_device", "") or "",
                    build_transcriber(self.config),
                    self.config.get("transcription.language", "en"))
                self._dictation.start()
            except Exception as exc:
                QMessageBox.warning(self, "Can't dictate", str(exc))
                self._dictation = None
                self.review_view.dictate_btn.setChecked(False)
            return

        dictation, self._dictation = self._dictation, None
        if dictation is None:
            return
        self.review_view.dictate_btn.setEnabled(False)
        self.review_view.set_busy(True, "Transcribing your note…")

        def work(prog):
            return dictation.stop_and_transcribe()

        def done(text: str) -> None:
            self.review_view.dictate_btn.setEnabled(True)
            self.review_view.set_busy(False)
            if not text:
                self.review_view.set_busy(False, "No speech detected.")
                return
            self.review_view.append_voice_note(text)
            # Voice notes are saved immediately — no extra click needed.
            if self.current_session:
                self.current_session.user_notes = (
                    self.review_view.notes_edit.toPlainText())
                self.current_session.save()

        self._run_worker(work, on_done=done,
                         on_fail=lambda e: (
                             self.review_view.dictate_btn.setEnabled(True),
                             self.review_view.set_busy(False),
                             QMessageBox.warning(self, "Dictation failed", e)))

    # ---- live ask-AI ----------------------------------------------------
    def _ask_question(self, question: str) -> None:
        """Answer a question off-thread. Context: the live transcript while
        recording, else the opened recording's transcript.

        Uses its own worker slot: the shared self._worker is for stop/summary
        jobs and must not be clobbered by a mid-recording question.
        """
        cfg = self.config
        # Session transcript is optional context: with none, the panel still
        # answers general questions like a normal assistant.
        title = self.current_session.title if self.current_session else ""
        if self.controller:  # recording now
            context = "\n".join(self._live_buffer)
        elif self.current_session and self.current_session.transcript:
            context = "\n".join(
                f"[{int(s.start) // 60:02d}:{int(s.start) % 60:02d}] {s.text}"
                for s in self.current_session.transcript)
        else:
            context = ""

        # prog doubles as the streaming callback: FuncWorker's progress signal
        # delivers each partial answer to the GUI thread as it generates.
        worker = FuncWorker(
            lambda prog: summarizer.answer_question(
                cfg, question, context, title, on_delta=prog))
        worker.progress.connect(self.ai_panel.stream_answer)
        worker.finished_ok.connect(self.ai_panel.show_answer)
        worker.failed.connect(
            lambda e: self.ai_panel.show_answer(
                f"(couldn't answer: {e} — is your LLM provider running? "
                "See Settings → LLM provider)"))
        self._qa_worker = worker
        worker.start()

    # ---- summary / export ----------------------------------------------
    def _generate_summary(self) -> None:
        if not self.current_session:
            return
        # Always reload the session from disk first: the background worker
        # writes transcript/notes to disk, and summarizing a stale in-memory
        # copy previously wiped the transcript on save.
        if self.current_session.folder:
            self.current_session = Session.load(Path(self.current_session.folder))
        session = self.current_session
        if not session.transcript:
            QMessageBox.warning(
                self, "Nothing to summarize",
                "This session has no transcript yet, so a summary would be "
                "invented rather than based on the talk.")
            self.review_view.set_busy(False)
            return
        ocr_file = Path(session.folder) / "ocr" / "ocr_text.txt"
        ocr_text = ocr_file.read_text(encoding="utf-8") if ocr_file.exists() else ""
        cfg = self.config
        self.review_view.set_busy(True, "Generating summary…")
        self._run_worker(
            lambda prog: pipeline.run_summary(cfg, session, ocr_text, prog),
            on_done=self._on_summary_done,
            on_status=lambda m: self.review_view.set_busy(True, m),
            on_fail=lambda e: (self.review_view.set_busy(False),
                               QMessageBox.warning(self, "Summary failed", e)),
        )

    def _on_summary_done(self, session: Session) -> None:
        self.review_view.set_busy(False)
        self.review_view.load_session(session)

    def _save_review_edits(self) -> None:
        """Persist the user's notes and summary edits to the session."""
        s = self.current_session
        if not s:
            return
        s.user_notes = self.review_view.notes_edit.toPlainText()
        summary_text = self.review_view.summary_edit.toPlainText()
        # Only overwrite the structured summary if the user actually changed
        # the text — saving notes alone must not flatten a generated summary.
        if summary_text != self.review_view.loaded_summary_text:
            s.summary.overview = summary_text
            s.summary.sections = []
        s.save()
        QMessageBox.information(self, "Saved", "Notes and summary saved.")

    def _export(self, kind: str) -> None:
        if not self.current_session:
            return
        s = self.current_session
        default_dir = self.config.export_dir or Path(s.folder) / "export"
        default_dir = Path(default_dir)
        default_dir.mkdir(parents=True, exist_ok=True)
        ext = "md" if kind == "md" else "pdf"
        suggested = str(default_dir / f"{_slug(s.title)}.{ext}")
        path, _ = QFileDialog.getSaveFileName(
            self, f"Export {ext.upper()}", suggested, f"*.{ext}")
        if not path:
            return
        try:
            if kind == "md":
                exporter.export_markdown(s, Path(path))
            else:
                exporter.export_pdf(s, Path(path))
            QMessageBox.information(self, "Exported", f"Saved to:\n{path}")
        except Exception as exc:
            QMessageBox.critical(self, "Export failed", str(exc))

    # ---- settings -------------------------------------------------------
    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.config, self)
        if dlg.exec():
            self.apply_theme()

    def apply_theme(self) -> None:
        from PyQt6.QtWidgets import QApplication
        QApplication.instance().setStyleSheet(stylesheet(self.config.theme))

    # ---- worker plumbing -------------------------------------------------
    def _run_worker(self, fn, *, on_done, on_status=None, on_fail=None) -> None:
        worker = FuncWorker(fn)
        if on_status:
            worker.progress.connect(on_status)
        worker.finished_ok.connect(on_done)
        worker.failed.connect(on_fail or (lambda e: QMessageBox.warning(
            self, "Error", e)))
        # Keep a reference so the thread isn't garbage-collected mid-run.
        self._worker = worker
        worker.start()

    def _position_indicator(self) -> None:
        screen = self.screen().availableGeometry()
        self.indicator.move(screen.right() - 170, screen.top() + 20)

    def closeEvent(self, event) -> None:
        self._restore_mic()
        if self.controller:
            # Closing mid-recording: still keep the recording AND the live
            # notes typed so far.
            session = self.controller.stop()
            notes = self.record_view.notes_input.toPlainText().strip()
            if notes:
                session.user_notes = notes
                session.save()
        self.indicator.close()
        super().closeEvent(event)


def _slug(text: str) -> str:
    keep = "".join(c if c.isalnum() or c in " -_" else "" for c in text)
    return "_".join(keep.split()) or "session"

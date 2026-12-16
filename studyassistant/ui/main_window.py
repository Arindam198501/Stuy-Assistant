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

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QInputDialog, QMessageBox,
    QPushButton, QSplitter, QStackedWidget, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from ..config import AppConfig, load_config
from ..core import exporter, pipeline, summarizer
from ..core.ocr import OCRResult
from ..core.session import Session
from ..core.subtitles import (
    SAVE_FILTER, VIDEO_FILTER, burn_in, make_subtitles, subtitle_video_file)
from .ai_panel import AIPanel
from .floating_indicator import FloatingIndicator
from .recording_view import RecordingView
from .review_view import ReviewView
from .settings_dialog import SettingsDialog
from .theme import stylesheet
from .workers import FuncWorker
from ..utils.windows import exclude_from_capture

_IS_FOLDER = Qt.ItemDataRole.UserRole + 1
_PATH_ROLE = Qt.ItemDataRole.UserRole


class SessionTree(QTreeWidget):
    """Sidebar tree with drag-and-drop: drag a recording onto a folder to
    move it there; drop on empty space to move it back to the top level.
    The actual disk move is done by MainWindow via the ``move_requested``
    signal — the widget only decides source and destination."""

    move_requested = pyqtSignal(str, str)  # session folder path, dest dir path

    def __init__(self) -> None:
        super().__init__()
        self.setHeaderHidden(True)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)

    def dropEvent(self, event) -> None:
        src = self.currentItem()
        if src is None or src.data(0, _IS_FOLDER):
            event.ignore()  # only recordings are movable, not folders
            return
        target = self.itemAt(event.position().toPoint())
        if target is not None and not target.data(0, _IS_FOLDER):
            target = target.parent()  # dropped on a sibling -> its folder
        dest_dir = target.data(0, _PATH_ROLE) if target is not None else ""
        # Never let Qt restructure the tree itself — MainWindow moves the
        # folder on disk and rebuilds the tree from reality.
        event.setDropAction(Qt.DropAction.IgnoreAction)
        event.accept()
        self.move_requested.emit(src.data(0, _PATH_ROLE), dest_dir)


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
        self._burn_worker: FuncWorker | None = None  # 🔥 burn-in, own slot
        self._rec_pause_worker: FuncWorker | None = None  # pause/resume, own slot
        self._guide_worker: FuncWorker | None = None      # 📘 study guide, own slot
        self._guide_cancel = None
        self._burn_cancel = None
        self._qa_worker: FuncWorker | None = None  # live ask-AI calls
        self._live_buffer: list[str] = []  # timestamped live-transcript lines

        self.indicator = FloatingIndicator()
        # Keeps the floating indicator's clock in step with the recording
        # (it freezes while the recording is paused).
        self._indicator_timer = QTimer(self)
        self._indicator_timer.timeout.connect(self._tick_indicator)

        self._build()
        self.record_view.mic_toggle.setChecked(
            bool(config.get("recording.mic_enabled", True)))
        self.record_view.set_source_defaults(
            config.get("recording.capture", "screen"),
            config.get("recording.window_title", ""))
        self.record_view.video_toggle.setChecked(
            bool(config.get("recording.screen_video", True)))
        self.record_view.transcript_toggle.setChecked(
            bool(config.get("recording.transcribe", True)))
        # Keep the app + its red-dot indicator out of the screen recording
        # (and out of slide OCR) while still visible to you.
        if config.get("app.hide_from_recording", True):
            exclude_from_capture(self)
            exclude_from_capture(self.indicator)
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
        # New PC: make sure the local AI is usable (start it, or offer to
        # install it — always asking first).
        QTimer.singleShot(2500, self._check_local_ai)

    def _check_local_ai(self) -> None:
        from ..core import ai_setup
        cfg = self.config

        def work(_prog):
            st = ai_setup.status(cfg)
            if st == "not_running" and ai_setup.start_ollama(cfg):
                st = ai_setup.status(cfg)  # installed: just start it, no prompt
            return st

        worker = FuncWorker(work)
        worker.finished_ok.connect(self._on_ai_status)
        self._ai_check_worker = worker
        worker.start()

    def _on_ai_status(self, st: str) -> None:
        self._ai_check_worker = None
        if st in ("ready", "cloud") or self.config.get("app.ai_setup_dismissed", False):
            return
        if self.controller:  # never interrupt a recording with a dialog
            return
        from .ai_setup_dialog import AISetupDialog
        AISetupDialog(self, self.config, st, from_startup=True).exec()

    @staticmethod
    def _preload_transcriber(config) -> None:
        import threading

        from ..core.transcriber import build_transcriber, live_model

        def load() -> None:
            # Live-preview model first: it's needed seconds after Start.
            for model in dict.fromkeys([live_model(config), None]):
                try:
                    t = build_transcriber(config, model)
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

        self.tree = SessionTree()
        self.tree.itemDoubleClicked.connect(self._open_tree_item)
        self.tree.move_requested.connect(self._move_session)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        self.tree.setToolTip("Right-click a folder to rename or delete it; "
                             "drag recordings onto folders to organise.")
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

        self.subfile_btn = QPushButton("🎞 Subtitle a video file…")
        self.subfile_btn.setToolTip(
            "Pick any video on your computer and save a copy with ENGLISH "
            "subtitles burned in — other languages are translated. "
            "The original video isn't changed.")
        self.subfile_btn.clicked.connect(self._subtitle_file_or_cancel)
        side.addWidget(self.subfile_btn)

        edit_btn = QPushButton("🎬 Edit videos — cut · split · merge")
        edit_btn.setToolTip(
            "Delete or keep portions, split into parts, or merge videos — "
            "recordings or any file (.mp4, .wmv, .mkv, .mov, .avi…).")
        edit_btn.clicked.connect(lambda: self._open_video_tools())
        side.addWidget(edit_btn)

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
        self.record_view.record_pause_toggled.connect(
            self._on_record_pause_toggled)
        self.record_view.mic_mute_toggled.connect(self._on_mic_mute)
        self.review_view.dictate_toggled.connect(self._on_dictate_toggled)
        self.ai_panel.ask_requested.connect(self._ask_question)
        self.review_view.regenerate_requested.connect(self._generate_summary)
        self.review_view.subtitles_requested.connect(self._make_subtitles)
        self.review_view.burn_requested.connect(self._burn_or_cancel)
        self.review_view.edit_video_requested.connect(
            lambda: self._open_video_tools(self.current_session))
        self.review_view.study_guide_requested.connect(self._study_guide_or_cancel)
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
            item.setToolTip(0, f"{folder.name} — drag onto a folder to move")
            item.setData(0, _PATH_ROLE, str(folder))
            item.setData(0, _IS_FOLDER, False)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled
                          | Qt.ItemFlag.ItemIsSelectable
                          | Qt.ItemFlag.ItemIsDragEnabled)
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
            fitem.setFlags(Qt.ItemFlag.ItemIsEnabled
                           | Qt.ItemFlag.ItemIsSelectable
                           | Qt.ItemFlag.ItemIsDropEnabled)
            for sub in sorted(folder.iterdir(), key=lambda p: p.name,
                              reverse=True):
                if is_session(sub):
                    fitem.addChild(session_item(sub))
            self.tree.addTopLevelItem(fitem)
        for s in sessions:
            self.tree.addTopLevelItem(session_item(s))
        self.tree.expandAll()

    def _move_session(self, src_path: str, dest_dir: str) -> None:
        """Move a recording's folder into ``dest_dir`` ('' = sessions root)."""
        src = Path(src_path)
        dest_parent = Path(dest_dir) if dest_dir else self.config.sessions_dir
        if not src.exists() or dest_parent == src.parent:
            return  # vanished, or dropped where it already lives
        if (self.controller and self.controller.session.folder
                and Path(self.controller.session.folder) == src):
            QMessageBox.information(
                self, "Recording in progress",
                "This session is being recorded right now — stop it first.")
            return
        dest = dest_parent / src.name
        suffix = 1
        while dest.exists():  # same timestamp already there: de-collide
            suffix += 1
            dest = dest_parent / f"{src.name}_{suffix}"
        try:
            shutil.move(str(src), str(dest))
        except OSError as exc:
            QMessageBox.critical(self, "Move failed",
                                 f"{exc}\n(A file may be open or in use.)")
            return
        # The session stores absolute paths (e.g. recording.mp4) — repoint
        # them at the new location.
        try:
            session = Session.load(dest)
            session.recording_path = str(dest / Path(session.recording_path).name)
            session.save()
        except Exception:
            pass  # cosmetic; the files themselves moved fine
        if (self.current_session and self.current_session.folder
                and Path(self.current_session.folder) == src):
            self.current_session = Session.load(dest)
            self.review_view.load_session(self.current_session)
        self._refresh_tree()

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

    def _recording_inside(self, path: Path) -> bool:
        """Is an active recording writing somewhere under ``path``?"""
        if not (self.controller and self.controller.session.folder):
            return False
        active = Path(self.controller.session.folder)
        return active == path or path in active.parents

    def _tree_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        from PyQt6.QtWidgets import QMenu
        self.tree.setCurrentItem(item)
        menu = QMenu(self)
        if item.data(0, _IS_FOLDER):
            menu.addAction("✏  Rename folder",
                           lambda: self._rename_folder(item))
            menu.addAction("🗑  Delete folder", self._delete_selected)
        else:
            menu.addAction("🗑  Delete recording", self._delete_selected)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _rename_folder(self, item: QTreeWidgetItem) -> None:
        path = Path(item.data(0, _PATH_ROLE))
        if self._recording_inside(path):
            QMessageBox.information(self, "Recording in progress",
                                    "Stop the recording first.")
            return
        name, ok = QInputDialog.getText(self, "Rename folder", "New name:",
                                        text=path.name)
        safe = "".join(c for c in name if c.isalnum() or c in " -_").strip()
        if not ok or not safe or safe == path.name:
            return
        new = path.parent / safe
        if new.exists():
            QMessageBox.warning(self, "Name taken",
                                f"'{safe}' already exists.")
            return
        try:
            path.rename(new)
        except OSError as exc:
            QMessageBox.critical(self, "Rename failed",
                                 f"{exc} (a file may be open or in use)")
            return
        # Sessions inside store absolute paths — repoint them.
        for meta in new.glob("*/session.json"):
            try:
                s = Session.load(meta.parent)
                s.recording_path = str(meta.parent
                                       / Path(s.recording_path).name)
                s.save()
            except Exception:
                pass
        if (self.current_session and self.current_session.folder
                and path in [Path(self.current_session.folder)]
                + list(Path(self.current_session.folder).parents)):
            moved = new / Path(self.current_session.folder).name
            try:
                self.current_session = Session.load(moved)
                self.review_view.load_session(self.current_session)
            except Exception:
                self.current_session = None
                self._show_record_view()
        self._refresh_tree()

    def _delete_selected(self) -> None:
        item = self.tree.currentItem()
        if item is None:
            QMessageBox.information(self, "No selection",
                                    "Select a recording or folder first.")
            return
        path = Path(item.data(0, _PATH_ROLE))
        if self._recording_inside(path):
            QMessageBox.information(self, "Recording in progress",
                                    "Stop the recording first.")
            return
        if item.data(0, _IS_FOLDER):
            n_sessions = sum(1 for p in path.iterdir()
                             if (p / "session.json").exists())
            n_files = sum(1 for p in path.rglob("*") if p.is_file())
            detail = (f"{n_sessions} recording(s)" if n_sessions
                      else f"{n_files} file(s)")
            if n_files:
                resp = QMessageBox.warning(
                    self, "Delete folder?",
                    f"Permanently delete the folder '{path.name}' and "
                    f"EVERYTHING inside it ({detail})?\n\n"
                    "This cannot be undone.",
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel)
                if resp != QMessageBox.StandardButton.Yes:
                    return
            try:
                shutil.rmtree(path)
            except OSError as exc:
                QMessageBox.critical(self, "Delete failed",
                                     f"{exc} (a file may be open or in use)")
            if (self.current_session and self.current_session.folder
                    and path in list(Path(
                        self.current_session.folder).parents)
                    + [Path(self.current_session.folder)]):
                self.current_session = None
                self._show_record_view()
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
        # Full desktop or one window — remembered for next time.
        capture, win_title = self.record_view.capture_choice()
        screen_video = self.record_view.video_toggle.isChecked()
        self.config.raw["recording"]["screen_video"] = screen_video
        transcribe = self.record_view.transcript_toggle.isChecked()
        self.config.raw["recording"]["transcribe"] = transcribe
        self.config.raw["recording"]["capture"] = capture
        if capture == "window":
            self.config.raw["recording"]["window_title"] = win_title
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
        what = ("audio only" if not screen_video else
                f"window: {win_title}" if capture == "window" else "whole screen")
        if not transcribe:
            what += ", no transcript"
        self.record_view.set_status(f"Recording…  ({what})")
        self._crash_warned = False
        if getattr(self.controller, "mic_problem", ""):
            self.record_view.add_notice(f"⚠  {self.controller.mic_problem}")
            if self.controller.mic_substitute:
                # Remember the microphone that works on this PC.
                self.config.raw["recording"]["mic_device"] = self.controller.mic_substitute
                self.config.save()
            else:
                self.record_view.set_status(
                    f"Recording…  ({what}) — without your microphone (see the feed)")
        self._position_indicator()
        self.indicator.set_paused(False)
        self.indicator.set_elapsed(0)
        self.indicator.show()
        self._indicator_timer.start(500)
        if self.config.get("app.hide_from_recording", True):
            # Re-apply in case Qt recreated a native window since launch.
            exclude_from_capture(self)
            exclude_from_capture(self.indicator)

    def _stop_recording(self) -> None:
        if not self.controller:
            return
        self._restore_mic()
        self.record_view.set_recording(False)
        self._indicator_timer.stop()
        self.indicator.hide()
        self.indicator.set_paused(False)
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
            return pipeline.post_process(cfg, session, ocr, prog,
                                         transcribe=controller.transcribe)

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
    def _tick_indicator(self) -> None:
        if self.controller:
            self.indicator.set_elapsed(self.controller.elapsed)
            # Watchdog: never show "Recording…" while the screen recorder
            # has actually died (e.g. a device was unplugged).
            reason = self.controller.recorder.crashed
            if reason and not getattr(self, "_crash_warned", False):
                self._crash_warned = True
                self.record_view.add_notice(
                    "⚠  The screen recorder stopped unexpectedly — video and "
                    f"microphone are no longer being captured. ({reason})  "
                    "Press Stop to keep what was recorded, then Start again.")
                self.record_view.set_status("⚠ Screen recorder stopped — press Stop")

    def _on_record_pause_toggled(self, paused: bool) -> None:
        """Pause/resume the WHOLE recording (screen, mic, system audio).

        ffmpeg needs about a second to finish or start a recording part, so
        this runs off the GUI thread; the button stays disabled until done
        so rapid clicks can't interleave.
        """
        controller = self.controller
        if controller is None:
            return
        btn = self.record_view.rec_pause_btn
        btn.setEnabled(False)
        self.indicator.set_paused(paused)

        def work(_prog):
            ok = (controller.pause_recording() if paused
                  else controller.resume_recording())
            if not ok:
                raise RuntimeError("The recording is no longer running.")
            return ok

        def done(_ok) -> None:
            self._rec_pause_worker = None
            if self.controller is controller:
                btn.setEnabled(True)

        def failed(err: str) -> None:
            self._rec_pause_worker = None
            if self.controller is not controller:
                return  # stopped meanwhile — nothing to revert
            # Show the state the recorder is actually in.
            actual = controller.recording_paused
            self.record_view.revert_rec_pause(actual)
            self.indicator.set_paused(actual)
            btn.setEnabled(True)
            QMessageBox.warning(
                self, "Couldn't " + ("pause" if paused else "resume")
                + " the recording", err)

        worker = FuncWorker(work)
        worker.finished_ok.connect(done)
        worker.failed.connect(failed)
        self._rec_pause_worker = worker
        worker.start()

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

        # RAG: exclude the session already fully present in the context.
        exclude = (str(self.current_session.folder)
                   if self.current_session and self.current_session.folder
                   else None)
        sessions_dir = cfg.sessions_dir

        def work(prog):
            # Retrieval runs off-thread too — it reads session.json files.
            past = []
            try:
                from ..core.rag import TranscriptIndex
                past = TranscriptIndex(sessions_dir).search(
                    question, k=4, exclude=exclude)
            except Exception:
                pass
            return summarizer.answer_question(
                cfg, question, context, title, on_delta=prog,
                past_chunks=past)

        # prog doubles as the streaming callback: FuncWorker's progress signal
        # delivers each partial answer to the GUI thread as it generates.
        worker = FuncWorker(work)
        worker.progress.connect(self.ai_panel.stream_answer)
        worker.finished_ok.connect(self.ai_panel.show_answer)
        worker.failed.connect(
            lambda e: self.ai_panel.show_answer(
                f"(couldn't answer: {e} — if the local AI isn't installed or "
                "running, open ⚙ Settings → 🤖 Set up local AI)"))
        self._qa_worker = worker
        worker.start()

    # ---- 📘 study guide (opt-in, per recording) ----------------------------
    def _study_guide_or_cancel(self) -> None:
        if self._guide_worker is not None:
            if self._guide_cancel is not None:
                self._guide_cancel.set()
                self.review_view.set_guide_running(True, "cancelling…")
            return
        if not self.current_session or not self.current_session.folder:
            return
        from ..core import study_guide as sg
        session = Session.load(Path(self.current_session.folder))
        if not session.transcript:
            msg = (f"“{session.title}” has no transcript yet.\n\nTranscribe it "
                   "first (this can take a while for long recordings), then "
                   "write the study guide?")
        else:
            mins = sg.estimate_minutes(self.config, session)
            msg = (f"Make a step-by-step study guide (Word document) from "
                   f"“{session.title}”?\n\nYour AI reads the transcript part by "
                   "part and adds screenshots from the video. For this recording "
                   f"that takes roughly {mins} minute{'s' if mins != 1 else ''} — "
                   "you can keep using the app meanwhile, and cancel anytime.\n\n"
                   "It's saved in the recording's export folder.")
        if QMessageBox.question(self, "Make study guide", msg) != \
                QMessageBox.StandardButton.Yes:
            return
        import threading as _th
        cfg = self.config
        cancel = _th.Event()
        self._guide_cancel = cancel

        def work(prog):
            sess = session
            if not sess.transcript:
                sess, _srt, _emb = make_subtitles(cfg, sess, prog)
            return sg.make_study_guide(
                cfg, sess, progress=lambda pct, m: prog(f"{pct}|{m}"),
                cancel=cancel)

        worker = FuncWorker(work)
        worker.progress.connect(self._on_guide_progress)
        worker.finished_ok.connect(self._on_guide_done)
        worker.failed.connect(self._on_guide_failed)
        self._guide_worker = worker
        self.review_view.set_guide_running(True, "starting…")
        worker.start()

    def _on_guide_progress(self, msg: str) -> None:
        if self._guide_cancel is not None and self._guide_cancel.is_set():
            return
        pct, sep, text = msg.partition("|")
        status = f"{pct}%" if sep and pct.isdigit() else msg.split(" — ")[0][:40]
        self.review_view.set_guide_running(True, status)
        self.review_view.guide_btn.setToolTip(
            f"{text or msg}\n\nClick to cancel the study guide.")

    def _guide_finished(self) -> None:
        self._guide_worker = None
        self._guide_cancel = None
        self.review_view.set_guide_running(False)

    def _on_guide_done(self, path) -> None:
        self._guide_finished()
        box = QMessageBox(self)
        box.setWindowTitle("Study guide ready")
        box.setText(f"Your study guide is ready:\n{path}")
        open_btn = box.addButton("📘 Open it", QMessageBox.ButtonRole.AcceptRole)
        folder_btn = box.addButton("📂 Show in folder", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        if box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        elif box.clickedButton() is folder_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

    def _on_guide_failed(self, err: str) -> None:
        cancelled = self._guide_cancel is not None and self._guide_cancel.is_set()
        self._guide_finished()
        if cancelled or not err:
            return
        QMessageBox.warning(self, "Couldn't make the study guide", err)

    # ---- 🎬 edit videos (cut / split / merge) -----------------------------
    def _open_video_tools(self, session: Session | None = None) -> None:
        from .video_tools_dialog import VideoToolsDialog, session_video
        if getattr(self, "_video_tools", None) is None:
            self._video_tools = VideoToolsDialog(
                self, self.config.sessions_dir, self._library_folder_for)
            self._video_tools.library_changed.connect(self._on_library_added)
        video = None
        if session is not None and session.folder:
            session = Session.load(Path(session.folder))  # latest transcript
            video = session_video(session)
            if video is None:
                QMessageBox.information(self, "No video",
                                        "This recording has no video file.")
                return
        self._video_tools.open_for(video, session if video else None)

    def _library_folder_for(self, session: Session | None) -> Path:
        """Where results go in the library: beside the source recording
        (same folder), else the folder selected in the sidebar."""
        if session is not None and session.folder:
            return Path(session.folder).parent
        return self._selected_folder()

    def _on_library_added(self, session: Session) -> None:
        self._refresh_tree()
        if not self.controller:  # don't pull the user off a live recording
            self._show_review(session)

    # ---- summary / export ----------------------------------------------
    def _burn_or_cancel(self) -> None:
        """🔥 Burn in subtitles… (or Cancel, while one is running)."""
        if getattr(self, "_burn_worker", None) is not None:
            if getattr(self, "_burn_kind", "session") != "session":
                QMessageBox.information(
                    self, "Busy", "A video file is being subtitled — wait for "
                    "it to finish or cancel it from the left panel.")
                return
            if self._burn_cancel is not None:
                self._burn_cancel.set()
                self.review_view.video_info.setText("Cancelling…")
            return
        if not self.current_session or not self.current_session.folder:
            return
        session = Session.load(Path(self.current_session.folder))
        video = Path(session.recording_path)
        if not video.is_file():
            video = Path(session.folder) / "recording.mp4"
        if not video.is_file():
            return
        srt = video.with_suffix(".srt")
        if not srt.is_file():
            ask = QMessageBox.question(
                self, "Make subtitles first?",
                "This recording has no subtitles yet. Make them now "
                "(transcribing it if needed), then burn them in?")
            if ask != QMessageBox.StandardButton.Yes:
                return
        import re as _re
        name = _re.sub(r'[\\/:*?"<>|]+', "_", session.title or "").strip() or video.stem
        start = Path.home() / "Videos"
        if not start.is_dir():
            start = Path.home()
        dest, chosen = QFileDialog.getSaveFileName(
            self, "Save video with subtitles as",
            str(start / f"{name} (subtitles).mp4"), SAVE_FILTER)
        if not dest:
            return
        if Path(dest).suffix.lower() not in (".mp4", ".wmv"):
            dest = str(Path(dest).with_suffix(".wmv" if "wmv" in chosen else ".mp4"))
        if Path(dest).resolve() == video.resolve():
            QMessageBox.warning(self, "Choose another name",
                                "The original recording can't be overwritten.")
            return
        import threading as _th
        cfg = self.config
        cancel = _th.Event()
        self._burn_cancel = cancel

        def work(prog):
            sess = session
            if not srt.is_file():
                sess, _srt, _emb = make_subtitles(cfg, sess, prog)
            return burn_in(video, srt, Path(dest), prog, cancel)

        worker = FuncWorker(work)  # own slot: summary etc. can still run
        worker.progress.connect(self._on_burn_progress)
        worker.finished_ok.connect(self._on_burn_done)
        worker.failed.connect(self._on_burn_failed)
        self._burn_worker = worker
        self._burn_kind = "session"
        self._burn_session_folder = str(session.folder)
        self.review_view.set_burning(True, "Starting…")
        worker.start()

    # ---- 🎞 subtitle any video file -------------------------------------
    def _subtitle_file_or_cancel(self) -> None:
        if self._burn_worker is not None:
            if getattr(self, "_burn_kind", "") == "file" and self._burn_cancel:
                self._burn_cancel.set()
                self.subfile_btn.setText("Cancelling…")
            else:
                QMessageBox.information(
                    self, "Busy", "Subtitles are being burned into a recording "
                    "— wait for it to finish or cancel it first.")
            return
        start = str(Path.home() / "Videos") if (Path.home() / "Videos").is_dir() else str(Path.home())
        src, _ = QFileDialog.getOpenFileName(
            self, "Choose a video to add English subtitles to", start, VIDEO_FILTER)
        if not src:
            return
        src_p = Path(src)
        # Default to the same kind of file as the original (.wmv stays .wmv).
        ext = ".wmv" if src_p.suffix.lower() == ".wmv" else ".mp4"
        dest, chosen = QFileDialog.getSaveFileName(
            self, "Save the subtitled copy as",
            str(src_p.with_name(f"{src_p.stem} (English subtitles){ext}")),
            SAVE_FILTER, "Windows Media video (*.wmv)" if ext == ".wmv"
            else "MP4 video (*.mp4)")
        if not dest:
            return
        if Path(dest).suffix.lower() not in (".mp4", ".wmv"):
            dest = str(Path(dest).with_suffix(".wmv" if "wmv" in chosen else ".mp4"))
        if Path(dest).resolve() == src_p.resolve():
            QMessageBox.warning(self, "Choose another name",
                                "The original video can't be overwritten.")
            return
        import threading as _th
        cfg = self.config
        cancel = _th.Event()
        self._burn_cancel = cancel
        worker = FuncWorker(
            lambda prog: subtitle_video_file(cfg, src_p, Path(dest), prog, cancel))
        worker.progress.connect(self._on_subfile_progress)
        worker.finished_ok.connect(self._on_subfile_done)
        worker.failed.connect(self._on_subfile_failed)
        self._burn_worker = worker
        self._burn_kind = "file"
        self.subfile_btn.setText("✖ Cancel — starting…")
        self.subfile_btn.setToolTip(f"Subtitling {src_p.name}. Click to cancel.")
        worker.start()

    def _on_subfile_progress(self, msg: str) -> None:
        if self._burn_cancel is not None and self._burn_cancel.is_set():
            return
        short = (msg.replace("Burning in subtitles…", "burning")
                    .split(" — ")[0].split(" (")[0].rstrip("…"))
        self.subfile_btn.setText(f"✖ Cancel — {short}")

    def _subfile_finished(self) -> None:
        self._burn_worker = None
        self._burn_cancel = None
        self._burn_kind = ""
        self.subfile_btn.setText("🎞 Subtitle a video file…")
        self.subfile_btn.setToolTip(
            "Pick any video on your computer and save a copy with ENGLISH "
            "subtitles burned in — other languages are translated. "
            "The original video isn't changed.")

    def _on_subfile_done(self, result) -> None:
        dest, srt, source = result
        self._subfile_finished()
        names = {"ja": "Japanese", "hi": "Hindi", "zh": "Chinese", "ko": "Korean",
                 "fr": "French", "de": "German", "es": "Spanish", "ta": "Tamil",
                 "te": "Telugu", "bn": "Bengali", "mr": "Marathi", "ur": "Urdu"}
        lang = (f"\n\nSpoken language detected: {names.get(source, source)} — "
                "translated to English." if source and source != "en" else "")
        box = QMessageBox(self)
        box.setWindowTitle("English subtitles added")
        box.setText(f"Saved:\n{dest}\n\nAlso saved {Path(srt).name} beside it."
                    + lang)
        show = box.addButton("📂 Show in folder", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Ok)
        box.exec()
        if box.clickedButton() is show:
            import subprocess as _sp, sys as _sys
            if _sys.platform.startswith("win"):
                _sp.Popen(f'explorer /select,"{dest}"')

    def _on_subfile_failed(self, err: str) -> None:
        self._subfile_finished()
        if err:
            QMessageBox.warning(self, "Couldn't add subtitles", err)

    def _burn_view_active(self) -> bool:
        cs = self.current_session
        return bool(cs and str(cs.folder) == getattr(self, "_burn_session_folder", ""))

    def _on_burn_progress(self, msg: str) -> None:
        if self._burn_view_active():
            self.review_view.video_info.setText(msg)

    def _burn_finished(self) -> None:
        self._burn_worker = None
        self._burn_cancel = None
        self._burn_kind = ""
        self.review_view.set_burning(False)

    def _on_burn_done(self, dest) -> None:
        self._burn_finished()
        box = QMessageBox(self)
        box.setWindowTitle("Video with subtitles saved")
        box.setText(f"Saved:\n{dest}\n\nThe subtitles are part of the picture, "
                    "so they show in any player.")
        show = box.addButton("📂 Show in folder", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Ok)
        box.exec()
        if box.clickedButton() is show:
            import subprocess as _sp, sys as _sys
            if _sys.platform.startswith("win"):
                _sp.Popen(f'explorer /select,"{dest}"')

    def _on_burn_failed(self, err: str) -> None:
        self._burn_finished()
        if err:  # BurnCancelled has an empty message
            QMessageBox.warning(self, "Burn-in failed", err)
        else:
            self.review_view.video_info.setText("Burn-in cancelled.")

    def _make_subtitles(self) -> None:
        """CC: transcribe if needed, then write recording.srt next to the
        video and embed it as a subtitle track."""
        if not self.current_session or not self.current_session.folder:
            return
        session = Session.load(Path(self.current_session.folder))
        self.current_session = session
        cfg = self.config
        self.review_view.set_busy(True, "Making subtitles…")

        def done(result) -> None:
            sess, srt, embedded = result
            self.review_view.set_busy(False)
            self._refresh_tree()
            self._show_review(sess)
            QMessageBox.information(
                self, "Subtitles ready",
                f"Saved {srt.name} next to the video.\n\n"
                + ("They're also built into the video as a CC track — turn "
                   "them on in your player's subtitles menu if they don't "
                   "show.\n\n" if embedded else
                   "Players like VLC and Windows Media Player show them "
                   "automatically.\n\n")
                + "Press ▶ Play recording to watch.")

        self._run_worker(
            lambda prog: make_subtitles(cfg, session, prog),
            on_done=done,
            on_status=lambda m: self.review_view.set_busy(True, m),
            on_fail=lambda e: (self.review_view.set_busy(False),
                               QMessageBox.warning(self, "Subtitles failed", e)),
        )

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
        running = [w for w in (getattr(self, "_worker", None),
                               getattr(self, "_guide_worker", None))
                   if w is not None and w.isRunning()]
        if running:
            ask = QMessageBox.question(
                self, "Still working",
                "Study Assistant is still processing (transcribing a recording, "
                "or writing a summary or study guide). Long recordings can take "
                "a while.\n\n"
                "If you close now it stops — a recording that was being "
                "transcribed will show as not transcribed, and you can finish "
                "it later with 'CC Make subtitles'. Close anyway?")
            if ask != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            if self._guide_cancel is not None:
                self._guide_cancel.set()
        if self._burn_worker is not None:
            ask = QMessageBox.question(
                self, "Burn-in still running",
                "Subtitles are still being burned into a video copy. Stop it "
                "and close? (Your original recording is not affected.)")
            if ask != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            if self._burn_cancel is not None:
                self._burn_cancel.set()
            self._burn_worker.wait(15000)  # ffmpeg is stopped, part file removed
        tools = getattr(self, "_video_tools", None)
        if tools is not None and tools.busy():
            ask = QMessageBox.question(
                self, "Video edit still running",
                "A video is still being cut/split/merged. Stop it and close? "
                "(Your originals are not affected.)")
            if ask != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            tools.cancel_and_wait()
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

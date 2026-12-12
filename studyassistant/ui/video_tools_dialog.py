"""🎬 Edit video — cut / trim, split and merge (MP4, WMV and more).

A non-modal window so the app stays usable while a long job runs. All the
ffmpeg work lives in core/video_tools.py; this file only collects choices,
runs the job on a worker thread and reports progress.

Results go either to a file on the computer or straight into the recordings
library as a new recording. From a recording that already has a transcript,
the transcript is carried over (remapped to the edited timeline), so the new
recording can be summarised immediately without re-transcribing.
"""
from __future__ import annotations

import re
import threading
import uuid
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtCore import Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QComboBox, QDialog, QDialogButtonBox,
    QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMessageBox, QProgressBar, QPushButton, QRadioButton, QSpinBox, QTabWidget,
    QVBoxLayout, QWidget,
)

from ..core import video_tools as vt
from ..core.session import Session
from ..core.subtitles import VIDEO_FILTER
from .workers import FuncWorker

_CUT, _SPLIT, _MERGE = 0, 1, 2


def session_video(s: Session) -> Optional[Path]:
    """The recording's video file, if it exists."""
    if s.recording_path and Path(s.recording_path).is_file():
        return Path(s.recording_path)
    if s.folder and (Path(s.folder) / "recording.mp4").is_file():
        return Path(s.folder) / "recording.mp4"
    return None


def _safe_name(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", text or "").strip() or "video"


def _videos_dir() -> Path:
    v = Path.home() / "Videos"
    return v if v.is_dir() else Path.home()


class RecordingPicker(QDialog):
    """Choose recordings from the library (one, or several in order)."""

    def __init__(self, parent, sessions_dir: Path, multi: bool) -> None:
        super().__init__(parent)
        self.setWindowTitle("Choose recordings" if multi else "Choose a recording")
        self.resize(520, 420)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel(
            "Select the recordings to add — Ctrl+click picks several; they're "
            "added in the order shown (you can reorder afterwards)."
            if multi else "Select a recording:"))
        self.list = QListWidget()
        self.list.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection if multi
            else QAbstractItemView.SelectionMode.SingleSelection)
        items = []
        for meta in Path(sessions_dir).rglob("session.json"):
            try:
                s = Session.load(meta.parent)
            except Exception:
                continue
            video = session_video(s)
            if video is None:
                continue
            items.append((s.created, s, video))
        for _created, s, video in sorted(items, key=lambda t: t[0], reverse=True):
            where = Path(s.folder).parent.name if Path(s.folder).parent != Path(sessions_dir) else ""
            it = QListWidgetItem(
                f"🎬 {s.title}   —   {vt.fmt_time(s.duration)}"
                f"{'   📁 ' + where if where else ''}   ({str(s.created)[:10]})")
            it.setData(Qt.ItemDataRole.UserRole, (s, video))
            self.list.addItem(it)
        if not items:
            self.list.addItem("(no recordings with a video file yet)")
        self.list.itemDoubleClicked.connect(lambda _i: self.accept())
        lay.addWidget(self.list, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def chosen(self) -> list[tuple[Session, Path]]:
        rows = sorted(self.list.row(i) for i in self.list.selectedItems())
        out = []
        for r in rows:
            data = self.list.item(r).data(Qt.ItemDataRole.UserRole)
            if data:
                out.append(data)
        return out


class VideoToolsDialog(QDialog):
    # Emitted (on the GUI thread) with the last Session added to the library.
    library_changed = pyqtSignal(object)

    def __init__(self, parent, sessions_dir: Path,
                 library_folder: Callable[[Optional[Session]], Path]) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit video — cut, split, merge")
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.resize(720, 560)
        self.sessions_dir = Path(sessions_dir)
        self._library_folder = library_folder
        self._src: Optional[Path] = None
        self._src_session: Optional[Session] = None
        self._src_info: Optional[vt.VideoInfo] = None
        self._worker: Optional[FuncWorker] = None
        self._cancel: Optional[threading.Event] = None
        self._build()

    # ---- layout -----------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)

        # Source video (cut + split)
        self.src_box = QWidget()
        sl = QVBoxLayout(self.src_box)
        sl.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        row.addWidget(QLabel("<b>Video:</b>"))
        self.src_label = QLabel("none chosen")
        self.src_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.src_label, 1)
        b = QPushButton("📂 Choose file…")
        b.clicked.connect(self._choose_src_file)
        row.addWidget(b)
        b = QPushButton("🎬 From my recordings…")
        b.clicked.connect(self._choose_src_recording)
        row.addWidget(b)
        self.play_btn = QPushButton("▶ Play")
        self.play_btn.setToolTip("Open it in your video player to find the times "
                                 "you want to cut at")
        self.play_btn.clicked.connect(lambda: self._open(self._src))
        self.play_btn.setEnabled(False)
        row.addWidget(self.play_btn)
        sl.addLayout(row)
        self.src_info_label = QLabel("")
        self.src_info_label.setObjectName("Muted")
        sl.addWidget(self.src_info_label)
        root.addWidget(self.src_box)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_cut(), "✂ Cut / trim")
        self.tabs.addTab(self._build_split(), "➗ Split")
        self.tabs.addTab(self._build_merge(), "➕ Merge")
        self.tabs.currentChanged.connect(self._on_tab)
        root.addWidget(self.tabs, 1)

        # Output
        out = QHBoxLayout()
        out.addWidget(QLabel("Save as:"))
        self.format_combo = QComboBox()
        self.format_combo.addItem("MP4 video (.mp4)", ".mp4")
        self.format_combo.addItem("Windows Media video (.wmv)", ".wmv")
        self.format_combo.currentIndexChanged.connect(self._refresh_merge_plan)
        out.addWidget(self.format_combo)
        out.addSpacing(16)
        out.addWidget(QLabel("Save to:"))
        self.to_library = QRadioButton("my recordings")
        self.to_library.setToolTip(
            "Add the result to your recordings in Study Assistant — "
            "transcribe, summarise or ask AI about it like any other. "
            "A transcript from the original is carried over.")
        self.to_file = QRadioButton("a file on my computer")
        self.to_file.setChecked(True)
        grp = QButtonGroup(self)
        grp.addButton(self.to_library)
        grp.addButton(self.to_file)
        out.addWidget(self.to_library)
        out.addWidget(self.to_file)
        out.addStretch(1)
        root.addLayout(out)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.bar.setTextVisible(True)
        root.addWidget(self.bar)
        self.status = QLabel("Choose a video, then what to do with it.")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        btns = QHBoxLayout()
        btns.addStretch(1)
        self.start_btn = QPushButton("▶ Start")
        self.start_btn.setObjectName("Primary")
        self.start_btn.clicked.connect(self._start_or_cancel)
        btns.addWidget(self.start_btn)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        btns.addWidget(close)
        root.addLayout(btns)

    def _build_cut(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.cut_delete = QRadioButton("Delete these portions — keep the rest, joined seamlessly")
        self.cut_delete.setChecked(True)
        self.cut_keep = QRadioButton("Keep only these portions — delete everything else (trim)")
        grp = QButtonGroup(w)
        grp.addButton(self.cut_delete)
        grp.addButton(self.cut_keep)
        lay.addWidget(self.cut_delete)
        lay.addWidget(self.cut_keep)
        lay.addWidget(QLabel("Portions (FROM-TO, as shown in your video player):"))
        self.ranges_edit = QLineEdit()
        self.ranges_edit.setPlaceholderText(
            "e.g. 5:00-7:30      several:  5:00-7:30, 41:10-43:00      hours: 1:02:00-1:05:30")
        lay.addWidget(self.ranges_edit)
        self.cut_preview = QLabel("")
        self.cut_preview.setWordWrap(True)
        lay.addWidget(self.cut_preview)
        for sig in (self.ranges_edit.textChanged, self.cut_delete.toggled):
            sig.connect(self._refresh_cut_preview)
        hint = QLabel("Cuts are exact to the frame. The original video is never changed.")
        hint.setObjectName("Muted")
        lay.addWidget(hint)
        lay.addStretch(1)
        return w

    def _build_split(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        grp = QButtonGroup(w)
        r1 = QHBoxLayout()
        self.split_at = QRadioButton("At these times:")
        self.split_at.setChecked(True)
        self.split_at_edit = QLineEdit()
        self.split_at_edit.setPlaceholderText("e.g. 10:00, 25:30, 1:02:00")
        r1.addWidget(self.split_at)
        r1.addWidget(self.split_at_edit, 1)
        lay.addLayout(r1)
        r2 = QHBoxLayout()
        self.split_parts = QRadioButton("Into")
        self.split_parts_spin = QSpinBox()
        self.split_parts_spin.setRange(2, 50)
        self.split_parts_spin.setValue(2)
        r2.addWidget(self.split_parts)
        r2.addWidget(self.split_parts_spin)
        r2.addWidget(QLabel("equal parts"))
        r2.addStretch(1)
        lay.addLayout(r2)
        r3 = QHBoxLayout()
        self.split_every = QRadioButton("Every")
        self.split_every_spin = QSpinBox()
        self.split_every_spin.setRange(1, 600)
        self.split_every_spin.setValue(10)
        r3.addWidget(self.split_every)
        r3.addWidget(self.split_every_spin)
        r3.addWidget(QLabel("minutes"))
        r3.addStretch(1)
        lay.addLayout(r3)
        for r in (self.split_at, self.split_parts, self.split_every):
            grp.addButton(r)
            r.toggled.connect(self._refresh_split_preview)
        self.split_at_edit.textChanged.connect(self._refresh_split_preview)
        self.split_at_edit.textEdited.connect(lambda _t: self.split_at.setChecked(True))
        self.split_parts_spin.valueChanged.connect(
            lambda _v: (self.split_parts.setChecked(True), self._refresh_split_preview()))
        self.split_every_spin.valueChanged.connect(
            lambda _v: (self.split_every.setChecked(True), self._refresh_split_preview()))
        self.split_preview = QLabel("")
        self.split_preview.setWordWrap(True)
        lay.addWidget(self.split_preview)
        lay.addStretch(1)
        return w

    def _build_merge(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.addWidget(QLabel("Videos to join, top to bottom:"))
        body = QHBoxLayout()
        self.merge_list = QListWidget()
        self.merge_list.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.merge_list.model().rowsMoved.connect(lambda *_: self._refresh_merge_plan())
        body.addWidget(self.merge_list, 1)
        side = QVBoxLayout()
        for text, fn in (("📂 Add files…", self._merge_add_files),
                         ("🎬 Add recordings…", self._merge_add_recordings),
                         ("▲ Up", lambda: self._merge_move(-1)),
                         ("▼ Down", lambda: self._merge_move(1)),
                         ("✖ Remove", self._merge_remove)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            side.addWidget(b)
        side.addStretch(1)
        body.addLayout(side)
        lay.addLayout(body, 1)
        self.merge_plan_label = QLabel("Add two or more videos (any mix of .mp4, .wmv, …).")
        self.merge_plan_label.setWordWrap(True)
        lay.addWidget(self.merge_plan_label)
        return w

    # ---- opening ------------------------------------------------------------
    def open_for(self, video: Optional[Path] = None,
                 session: Optional[Session] = None, tab: int = _CUT) -> None:
        if video is not None and not self.busy():
            self._set_source(video, session)
        self.tabs.setCurrentIndex(tab)
        self._on_tab(tab)
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_tab(self, idx: int) -> None:
        self.src_box.setVisible(idx != _MERGE)
        if idx == _MERGE:
            self._refresh_merge_plan()

    # ---- source -------------------------------------------------------------
    def _choose_src_file(self) -> None:
        start = str(self._src.parent) if self._src else str(_videos_dir())
        path, _ = QFileDialog.getOpenFileName(self, "Choose a video", start, VIDEO_FILTER)
        if path:
            self._set_source(Path(path), None)

    def _choose_src_recording(self) -> None:
        dlg = RecordingPicker(self, self.sessions_dir, multi=False)
        if dlg.exec() and dlg.chosen():
            s, video = dlg.chosen()[0]
            self._set_source(video, s)

    def _set_source(self, video: Path, session: Optional[Session]) -> None:
        try:
            info = vt.probe(video)
        except Exception as exc:
            QMessageBox.warning(self, "Can't use this file", str(exc))
            return
        self._src, self._src_session, self._src_info = Path(video), session, info
        name = f"🎬 {session.title}" if session else Path(video).name
        self.src_label.setText(name)
        self.src_label.setToolTip(str(video))
        bits = [f"length {vt.fmt_time(info.duration)}"]
        if info.has_video and info.width:
            bits.append(f"{info.width}×{info.height}")
        bits.append(Path(video).suffix.lower().lstrip(".").upper())
        if not info.has_audio:
            bits.append("no sound")
        if session is not None:
            bits.append("transcript will be carried over" if session.transcript
                        else "not transcribed yet")
        self.src_info_label.setText(" · ".join(bits))
        self.play_btn.setEnabled(True)
        self._select_format(video.suffix)
        (self.to_library if session is not None else self.to_file).setChecked(True)
        self._refresh_cut_preview()
        self._refresh_split_preview()

    def _select_format(self, suffix: str) -> None:
        self.format_combo.setCurrentIndex(1 if suffix.lower() == ".wmv" else 0)

    # ---- previews -------------------------------------------------------------
    def _cut_ranges(self) -> list[vt.Range]:
        """Ranges to KEEP, from the Cut tab (raises ValueError if invalid)."""
        if self._src_info is None:
            raise ValueError("Choose a video first.")
        dur = self._src_info.duration
        portions = vt.parse_ranges(self.ranges_edit.text(), dur)
        keep = vt.complement(portions, dur) if self.cut_delete.isChecked() else portions
        if not keep:
            raise ValueError("That would delete the whole video.")
        return keep

    def _refresh_cut_preview(self) -> None:
        if self._src_info is None or not self.ranges_edit.text().strip():
            self.cut_preview.setText("")
            return
        try:
            keep = self._cut_ranges()
        except ValueError as exc:
            self.cut_preview.setText(f"⚠ {exc}")
            return
        new_len = sum(b - a for a, b in keep)
        removed = self._src_info.duration - new_len
        self.cut_preview.setText(
            f"→ removes {vt.fmt_time(removed)}; the new video is "
            f"{vt.fmt_time(new_len)} long (was {vt.fmt_time(self._src_info.duration)}).")

    def _split_pieces(self) -> list[vt.Range]:
        if self._src_info is None:
            raise ValueError("Choose a video first.")
        dur = self._src_info.duration
        if self.split_at.isChecked():
            if not self.split_at_edit.text().strip():
                raise ValueError("Enter the times to split at, e.g. 10:00, 25:30")
            return vt.split_points(dur, at=self.split_at_edit.text())
        if self.split_parts.isChecked():
            return vt.split_points(dur, parts=self.split_parts_spin.value())
        pieces = vt.split_points(dur, every_min=self.split_every_spin.value())
        if len(pieces) < 2:
            raise ValueError("The video is shorter than that — nothing to split.")
        return pieces

    def _refresh_split_preview(self) -> None:
        if self._src_info is None:
            self.split_preview.setText("")
            return
        try:
            pieces = self._split_pieces()
        except ValueError as exc:
            self.split_preview.setText(f"⚠ {exc}")
            return
        listed = ", ".join(f"{vt.fmt_time(a)}–{vt.fmt_time(b)}" for a, b in pieces[:8])
        more = f" … (+{len(pieces) - 8} more)" if len(pieces) > 8 else ""
        self.split_preview.setText(f"→ {len(pieces)} parts: {listed}{more}")

    # ---- merge list -------------------------------------------------------------
    def _merge_items(self) -> list[tuple[Path, Optional[Session]]]:
        return [self.merge_list.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self.merge_list.count())]

    def _merge_add(self, video: Path, session: Optional[Session]) -> None:
        try:
            info = vt.probe(video)
        except Exception as exc:
            QMessageBox.warning(self, "Can't use this file", str(exc))
            return
        label = f"🎬 {session.title}" if session else video.name
        it = QListWidgetItem(f"{label}   —   {vt.fmt_time(info.duration)}"
                             f"   ({video.suffix.lower().lstrip('.').upper()})")
        it.setToolTip(str(video))
        it.setData(Qt.ItemDataRole.UserRole, (video, session))
        self.merge_list.addItem(it)

    def _merge_add_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Add videos to merge",
                                                str(_videos_dir()), VIDEO_FILTER)
        for p in paths:
            self._merge_add(Path(p), None)
        self._after_merge_change()

    def _merge_add_recordings(self) -> None:
        dlg = RecordingPicker(self, self.sessions_dir, multi=True)
        if dlg.exec():
            for s, video in dlg.chosen():
                self._merge_add(video, s)
        self._after_merge_change()

    def _merge_move(self, step: int) -> None:
        r = self.merge_list.currentRow()
        if r < 0 or not 0 <= r + step < self.merge_list.count():
            return
        it = self.merge_list.takeItem(r)
        self.merge_list.insertItem(r + step, it)
        self.merge_list.setCurrentRow(r + step)
        self._refresh_merge_plan()

    def _merge_remove(self) -> None:
        for it in self.merge_list.selectedItems():
            self.merge_list.takeItem(self.merge_list.row(it))
        self._after_merge_change()

    def _after_merge_change(self) -> None:
        items = self._merge_items()
        if items:
            self._select_format(items[0][0].suffix)
            all_lib = all(s is not None for _v, s in items)
            (self.to_library if all_lib else self.to_file).setChecked(True)
        self._refresh_merge_plan()

    def _refresh_merge_plan(self) -> None:
        if self.tabs.currentIndex() != _MERGE:
            return
        items = self._merge_items()
        if len(items) < 2:
            self.merge_plan_label.setText(
                "Add two or more videos (any mix of .mp4, .wmv, …). "
                "Drag or use ▲▼ to set the order.")
            return
        try:
            total = sum(vt.probe(v).duration for v, _s in items)
            _lossless, why = vt.merge_plan([v for v, _s in items], self._ext())
        except Exception as exc:
            self.merge_plan_label.setText(f"⚠ {exc}")
            return
        self.merge_plan_label.setText(
            f"→ {len(items)} videos, {vt.fmt_time(total)} in total — {why}.")

    # ---- running --------------------------------------------------------------
    def _ext(self) -> str:
        return self.format_combo.currentData()

    def busy(self) -> bool:
        return self._worker is not None

    def _start_or_cancel(self) -> None:
        if self.busy():
            if self._cancel is not None:
                self._cancel.set()
                self.status.setText("Cancelling…")
            return
        try:
            work, describe = self._plan_job()
        except ValueError as exc:
            QMessageBox.information(self, "Not ready yet", str(exc))
            return
        if work is None:
            return  # user cancelled a file dialog
        self._cancel = threading.Event()
        cancel = self._cancel

        def run(prog):
            def progress(pct: int, msg: str) -> None:
                prog(f"{pct}|{msg}")
            return work(progress, cancel)

        self._worker = FuncWorker(run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(lambda res: self._on_done(res, describe))
        self._worker.failed.connect(self._on_failed)
        self.start_btn.setText("✖ Cancel")
        self.tabs.setEnabled(False)
        self.src_box.setEnabled(False)
        self.bar.setValue(0)
        self.status.setText("Starting…")
        self._worker.start()

    def _plan_job(self):
        """Validate the current tab and return (work(progress, cancel), label).

        Returns (None, '') if the user backed out of a file dialog."""
        tab = self.tabs.currentIndex()
        ext = self._ext()
        lib = self.to_library.isChecked()

        if tab in (_CUT, _SPLIT):
            if self._src is None:
                raise ValueError("Choose a video first.")
            src, session = self._src, self._src_session
            title = session.title if session else src.stem
            lib_folder = self._library_folder(session) if lib else None

        if tab == _CUT:
            keep = self._cut_ranges()
            suffix = "edited" if self.cut_delete.isChecked() else "clip"
            if lib:
                dest = lib_folder / f".editing-{uuid.uuid4().hex[:8]}{ext}"
            else:
                start = src.parent if session is None else _videos_dir()
                path, _ = QFileDialog.getSaveFileName(
                    self, "Save the edited video as",
                    str(start / f"{_safe_name(title)} ({suffix}){ext}"),
                    "MP4 video (*.mp4)" if ext == ".mp4" else "Windows Media video (*.wmv)")
                if not path:
                    return None, ""
                dest = Path(path).with_suffix(ext)

            def work(progress, cancel):
                out = vt.keep_ranges(src, keep, dest, progress=progress, cancel=cancel,
                                     label="Cutting" if suffix == "clip"
                                     else "Deleting the portion")
                if not lib:
                    return {"files": [out]}
                s = vt.add_to_library(
                    out, lib_folder, f"{title} ({suffix})",
                    transcript=vt.remap_transcript(session.transcript, keep)
                    if session and session.transcript else None,
                    user_notes=session.user_notes if session else "",
                    source_language=session.source_language if session else "",
                    language=session.language if session else "en")
                return {"sessions": [s]}
            return work, "cut"

        if tab == _SPLIT:
            pieces = self._split_pieces()
            if lib:
                out_dir = lib_folder
            else:
                start = src.parent if session is None else _videos_dir()
                d = QFileDialog.getExistingDirectory(
                    self, "Choose a folder for the parts", str(start))
                if not d:
                    return None, ""
                out_dir = Path(d)
            base = (f".splitting-{uuid.uuid4().hex[:8]}" if lib
                    else _safe_name(title))

            def work(progress, cancel):
                outs = vt.split(src, pieces, out_dir, base, ext,
                                progress=progress, cancel=cancel)
                if not lib:
                    return {"files": outs}
                made = []
                for i, (out, rng) in enumerate(zip(outs, pieces), 1):
                    made.append(vt.add_to_library(
                        out, out_dir, f"{title} (part {i})",
                        transcript=vt.remap_transcript(session.transcript, [rng])
                        if session and session.transcript else None,
                        user_notes=session.user_notes if session else "",
                        source_language=session.source_language if session else "",
                        language=session.language if session else "en"))
                return {"sessions": made}
            return work, "split"

        # merge
        items = self._merge_items()
        if len(items) < 2:
            raise ValueError("Add at least two videos to merge.")
        files = [v for v, _s in items]
        sessions = [s for _v, s in items]
        first = sessions[0].title if sessions[0] else files[0].stem
        title = f"{first} + {len(items) - 1} more (merged)"
        if lib:
            folder = self._library_folder(sessions[0])
            dest = folder / f".merging-{uuid.uuid4().hex[:8]}{ext}"
        else:
            path, _ = QFileDialog.getSaveFileName(
                self, "Save the merged video as",
                str((files[0].parent if sessions[0] is None else _videos_dir())
                    / f"{_safe_name(first)} (merged){ext}"),
                "MP4 video (*.mp4)" if ext == ".mp4" else "Windows Media video (*.wmv)")
            if not path:
                return None, ""
            dest = Path(path).with_suffix(ext)

        def work(progress, cancel):
            out = vt.merge(files, dest, progress=progress, cancel=cancel)
            if not lib:
                return {"files": [out]}
            # Carry transcripts over only if EVERY part has one — a partial
            # transcript would look complete but silently miss sections.
            transcript = None
            if all(s is not None and s.transcript for s in sessions):
                from ..core.session import TranscriptSegment
                transcript, offset = [], 0.0
                for f, s in zip(files, sessions):
                    for seg in s.transcript:
                        transcript.append(TranscriptSegment(
                            seg.start + offset, seg.end + offset, seg.text, seg.speaker))
                    offset += vt.probe(f).duration
            notes = "\n\n".join(f"— {s.title} —\n{s.user_notes.strip()}"
                                for s in sessions if s is not None and s.user_notes.strip())
            src0 = sessions[0]
            s = vt.add_to_library(
                out, folder, title, transcript=transcript, user_notes=notes,
                source_language=src0.source_language if src0 else "",
                language=src0.language if src0 else "en")
            return {"sessions": [s]}
        return work, "merge"

    def _on_progress(self, msg: str) -> None:
        if self._cancel is not None and self._cancel.is_set():
            return
        pct, _, text = msg.partition("|")
        if pct.isdigit():
            self.bar.setValue(int(pct))
        self.status.setText(text or msg)

    def _finish_ui(self) -> None:
        self._worker = None
        self._cancel = None
        self.start_btn.setText("▶ Start")
        self.tabs.setEnabled(True)
        self.src_box.setEnabled(True)

    def _on_done(self, result: dict, kind: str) -> None:
        self._finish_ui()
        self.bar.setValue(100)
        if result.get("sessions"):
            made = result["sessions"]
            names = ", ".join(f"“{s.title}”" for s in made[:3])
            more = f" and {len(made) - 3} more" if len(made) > 3 else ""
            carried = all(s.transcript for s in made)
            self.status.setText(
                f"✅ Added to your recordings: {names}{more}. "
                + ("The transcript was carried over — you can summarise it right away."
                   if carried else "Use “CC Make subtitles” on its page to transcribe it."))
            self.library_changed.emit(made[-1])
        else:
            files = result.get("files", [])
            listed = "\n".join(str(f) for f in files[:6])
            self.status.setText(f"✅ Saved {len(files)} file(s).")
            box = QMessageBox(self)
            box.setWindowTitle("Done")
            box.setText(f"Saved:\n{listed}" + ("\n…" if len(files) > 6 else ""))
            show = box.addButton("📂 Show in folder", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Ok)
            box.exec()
            if box.clickedButton() is show and files:
                self._open(files[0].parent)

    def _on_failed(self, err: str) -> None:
        cancelled = self._cancel is not None and self._cancel.is_set()
        self._finish_ui()
        self.bar.setValue(0)
        if cancelled or "EditCancelled" in err or not err:
            self.status.setText("Cancelled — nothing was saved.")
            return
        self.status.setText("❌ Failed.")
        QMessageBox.warning(self, "Couldn't finish", err)

    @staticmethod
    def _open(path: Optional[Path]) -> None:
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def cancel_and_wait(self, ms: int = 15000) -> None:
        """For app shutdown: stop a running job and wait for ffmpeg to exit."""
        if self._worker is not None:
            if self._cancel is not None:
                self._cancel.set()
            self._worker.wait(ms)

    def closeEvent(self, event) -> None:
        if self.busy():
            ask = QMessageBox.question(
                self, "Still working",
                "A video is still being processed. Cancel it and close?")
            if ask != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.cancel_and_wait()
        super().closeEvent(event)

"""Review view — summary, notes and transcript of a finished recording.

Loads a Session and lets the user read the transcript, regenerate or edit the
AI summary, and export to Markdown / PDF. The actual summary generation and
export run via MainWindow (which owns threads); this view just renders and
emits intent signals.
"""
from __future__ import annotations

import html
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from PyQt6.QtCore import QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton, QTabWidget,
    QTextEdit, QVBoxLayout, QWidget,
)

from ..core.session import Session, minute_paragraphs


class ReviewView(QWidget):
    regenerate_requested = pyqtSignal()
    export_md_requested = pyqtSignal()
    export_pdf_requested = pyqtSignal()
    save_requested = pyqtSignal()      # save summary + notes edits
    dictate_toggled = pyqtSignal(bool)  # True = start voice note, False = stop
    subtitles_requested = pyqtSignal()  # CC: make/update subtitles
    burn_requested = pyqtSignal()       # burn subtitles into a video copy
    edit_video_requested = pyqtSignal()  # ✂ cut / split / merge this video
    study_guide_requested = pyqtSignal()  # 📘 make (or cancel) a study guide
    _copy_done = pyqtSignal(str, str)   # (destination, error) from copy thread

    def __init__(self) -> None:
        super().__init__()
        self.session: Session | None = None
        # What the summary editor was loaded with — lets MainWindow tell a
        # user edit apart from the unchanged generated summary on save.
        self.loaded_summary_text: str = ""
        self._build()

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)

        header = QHBoxLayout()
        self.title_label = QLabel("No session loaded")
        self.title_label.setObjectName("H1")
        header.addWidget(self.title_label)
        header.addStretch(1)
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("Muted")
        header.addWidget(self.meta_label)
        root.addLayout(header)

        # Recording: play it, find it, or save a copy anywhere.
        video_bar = QHBoxLayout()
        self.play_btn = QPushButton("▶ Play recording")
        self.play_btn.setToolTip("Open the recorded video in your default player")
        self.play_btn.clicked.connect(self._play_video)
        self.folder_btn = QPushButton("📂 Show in folder")
        self.folder_btn.setToolTip("Open the folder that holds this recording")
        self.folder_btn.clicked.connect(self._show_in_folder)
        self.save_video_btn = QPushButton("⬇ Save video as…")
        self.save_video_btn.setToolTip(
            "Save a copy of the recording anywhere on your computer "
            "(e.g. Videos, Desktop, a USB drive)")
        self.save_video_btn.clicked.connect(self._save_video_as)
        self.video_info = QLabel("")
        self.video_info.setObjectName("Muted")
        video_bar.addWidget(self.play_btn)
        video_bar.addWidget(self.folder_btn)
        video_bar.addWidget(self.save_video_btn)
        self.edit_video_btn = QPushButton("✂ Edit video…")
        self.edit_video_btn.setToolTip(
            "Delete a portion, keep only a part, split into pieces, or merge "
            "with other videos. The original recording is kept; the result "
            "can be added to your recordings (with its transcript).")
        self.edit_video_btn.clicked.connect(self.edit_video_requested.emit)
        video_bar.addWidget(self.edit_video_btn)
        self.subs_btn = QPushButton("CC Make subtitles")
        self.subs_btn.setToolTip(
            "Make subtitles for this video from its transcript (transcribing "
            "it first if it was recorded without one). Saved as a .srt file "
            "next to the video and built into the video as a CC track.")
        self.subs_btn.clicked.connect(self.subtitles_requested.emit)
        video_bar.addWidget(self.subs_btn)
        self.burn_btn = QPushButton("🔥 Burn in subtitles…")
        self.burn_btn.setToolTip(
            "Save a COPY of this video with the subtitles drawn into the "
            "picture — they then show in every player (Windows Media Player, "
            "phones, WhatsApp…) and can't be switched off. The original is "
            "kept. Takes a while: roughly 5–15 minutes per hour of video.")
        self.burn_btn.clicked.connect(self.burn_requested.emit)
        video_bar.addWidget(self.burn_btn)
        video_bar.addWidget(self.video_info, 1)
        root.addLayout(video_bar)
        self._copy_done.connect(self._on_copy_done)

        # Tabs: Summary / Notes / Transcript — nothing else.
        self.tabs = QTabWidget()

        self.summary_edit = QTextEdit()
        self.summary_edit.setPlaceholderText(
            "No summary yet. Click 'Generate summary'.")
        self.tabs.addTab(self.summary_edit, "Summary")

        self.notes_edit = QTextEdit()
        self.notes_edit.setPlaceholderText(
            "Type your own notes here — anything you want to remember about "
            "this session. Click 'Save edits' to store them with the session; "
            "they are included in Markdown/PDF exports.")
        self.notes_edit.setAcceptRichText(False)
        self.tabs.addTab(self.notes_edit, "My Notes")

        self.transcript_edit = QTextEdit()
        self.transcript_edit.setReadOnly(True)
        self.tabs.addTab(self.transcript_edit, "Transcript")

        # Fine-grained scrolling: Qt recomputes a text edit's scroll step from
        # the document, which gets coarse on long content — pin it small.
        for te in (self.summary_edit, self.notes_edit, self.transcript_edit):
            te.verticalScrollBar().setSingleStep(12)

        root.addWidget(self.tabs, 1)

        # Action bar
        bar = QHBoxLayout()
        self.gen_btn = QPushButton("✨ Generate summary")
        self.gen_btn.setObjectName("Primary")
        self.gen_btn.clicked.connect(self.regenerate_requested.emit)
        self.save_btn = QPushButton("💾 Save edits")
        self.save_btn.setToolTip("Save your notes and summary edits to the session")
        self.save_btn.clicked.connect(self.save_requested.emit)
        self.dictate_btn = QPushButton("🎤 Dictate note")
        self.dictate_btn.setCheckable(True)
        self.dictate_btn.setToolTip(
            "Speak a note into your mic — press, talk, press again to stop; "
            "the text is added to My Notes and saved.")
        self.dictate_btn.toggled.connect(self._on_dictate)
        self.md_btn = QPushButton("Export Markdown")
        self.md_btn.clicked.connect(self.export_md_requested.emit)
        self.pdf_btn = QPushButton("Export PDF")
        self.pdf_btn.clicked.connect(self.export_pdf_requested.emit)
        self.guide_btn = QPushButton("📘 Make study guide…")
        self.guide_btn.setToolTip(
            "Optional: turn this recording into a step-by-step how-to guide "
            "(Word document) — tasks, numbered steps with screenshots from the "
            "video, tips, and times to rewatch. Runs in the background; long "
            "classes take a while with the local AI.")
        self.guide_btn.clicked.connect(self.study_guide_requested.emit)
        bar.addWidget(self.gen_btn)
        bar.addWidget(self.save_btn)
        bar.addWidget(self.dictate_btn)
        bar.addStretch(1)
        bar.addWidget(self.guide_btn)
        bar.addWidget(self.md_btn)
        bar.addWidget(self.pdf_btn)
        root.addLayout(bar)

    # ---- rendering ---------------------------------------------------
    def load_session(self, session: Session) -> None:
        # Re-rendering resets each tab's scroll to the top, which is jarring
        # when the SAME session reloads (save, summary regenerate). Keep the
        # reading position in that case.
        same = (self.session is not None and session.folder
                and self.session.folder == session.folder)
        widgets = (self.summary_edit, self.notes_edit, self.transcript_edit)
        positions = ({w: w.verticalScrollBar().value() for w in widgets}
                     if same else {})
        self.session = session
        self.title_label.setText(session.title)
        self.meta_label.setText(self._meta_text())
        self._update_video_bar()
        self._render_notes()
        self._render_transcript()
        self._render_summary()
        for w in widgets:
            # Re-pin after render: setting new content resets the step size.
            w.verticalScrollBar().setSingleStep(12)
        for w, value in positions.items():
            w.verticalScrollBar().setValue(value)

    def _render_transcript(self) -> None:
        # One paragraph per minute (and per speaker change), each headed by
        # its start time — easy to read and to find a moment in the video.
        blocks: list[str] = []
        for start, spk, text in minute_paragraphs(self.session.transcript):
            who = f" <b>{html.escape(spk)}:</b>" if spk else ""
            blocks.append(
                f"<p><span style='color:#8a8f98'>[{_hms(start)}]</span>{who} "
                f"{html.escape(text)}</p>")
        empty = ("<i>No transcript yet (recorded without one, or transcription "
                 "was interrupted). Press <b>CC Make subtitles</b> to transcribe "
                 "it and add subtitles.</i>"
                 if not getattr(self.session, "transcribed", True)
                 else "<i>No transcript.</i>")
        self.transcript_edit.setHtml("".join(blocks) or empty)

    def _render_notes(self) -> None:
        # The Notes tab is the user's own editable notepad. If they haven't
        # written anything yet, prefill it with the auto-extracted notes as a
        # starting point they can edit or delete.
        if self.session.user_notes.strip():
            self.notes_edit.setPlainText(self.session.user_notes)
            return
        n = self.session.notes
        parts: list[str] = []

        def section(title, items):
            if items:
                parts.append(f"{title}:")
                parts.extend(f"- {i}" for i in items)
                parts.append("")

        section("Key points", n.key_points)
        section("Definitions", n.definitions)
        section("Action items", n.action_items)
        section("Questions", n.questions)
        if n.code_snippets:
            parts.append("Captured code / formulas:")
            parts.extend(n.code_snippets)
        self.notes_edit.setPlainText("\n".join(parts))

    def _render_summary(self) -> None:
        s = self.session.summary
        if not (s.overview or s.sections):
            self.summary_edit.setPlainText("")
            self.loaded_summary_text = ""
            return
        # Render summary as editable markdown so the user can tweak it.
        md = [f"# Overview\n\n{s.overview}\n"]
        for sec in s.sections:
            t = sec.get("time", "")
            md.append(f"## [{t}] {sec.get('title','')}\n\n{sec.get('body','')}\n")
        if s.key_concepts:
            md.append("## Concepts to learn\n\n"
                      + "\n".join(f"- {c}" for c in s.key_concepts))
        if s.action_items:
            md.append("## Action items\n\n" + "\n".join(f"- {a}" for a in s.action_items))
        if s.follow_up_questions:
            md.append("## Follow-up questions\n\n"
                      + "\n".join(f"- {q}" for q in s.follow_up_questions))
        text = "\n".join(md)
        self.summary_edit.setPlainText(text)
        self.loaded_summary_text = text

    def set_guide_running(self, running: bool, status: str = "") -> None:
        """Button shows progress (click = cancel) while a guide is written."""
        if running:
            self.guide_btn.setText(f"✖ Cancel guide — {status}" if status
                                   else "✖ Cancel study guide")
            self.guide_btn.setToolTip("Writing a study guide. Click to cancel.")
        else:
            self.guide_btn.setText("📘 Make study guide…")
            self.guide_btn.setToolTip(
                "Optional: turn this recording into a step-by-step how-to "
                "guide (Word document) with screenshots, tips and rewatch times.")

    def _on_dictate(self, on: bool) -> None:
        self.dictate_btn.setText("■ Stop & add note" if on else "🎤 Dictate note")
        if on:
            self.tabs.setCurrentWidget(self.notes_edit)  # show where it lands
        self.dictate_toggled.emit(on)

    def append_voice_note(self, text: str) -> None:
        self.notes_edit.append(f"🎤 {text}")

    def set_busy(self, busy: bool, msg: str = "") -> None:
        self.gen_btn.setEnabled(not busy)
        if busy:
            self.subs_btn.setEnabled(False)
            if not getattr(self, "_burning", False):
                self.burn_btn.setEnabled(False)
        else:
            self._update_video_bar()
            if self.session:
                self.meta_label.setText(self._meta_text())
        if msg:
            self.meta_label.setText(msg)


    def _meta_text(self) -> str:
        s = self.session
        text = _hms(s.duration)
        src = (getattr(s, "source_language", "") or "").lower()
        if src and src != "en" and (s.language or "en") == "en":
            text += f"  ·  translated from {_LANG_NAMES.get(src, src)}"
        return text

    # ---- recording file ---------------------------------------------
    def _video_path(self) -> Path | None:
        s = self.session
        if not s:
            return None
        candidates = []
        if s.recording_path:
            candidates.append(Path(s.recording_path))
        if s.folder:
            candidates.append(Path(s.folder) / "recording.mp4")
        for p in candidates:
            if p.is_file():
                return p
        return None

    def _update_video_bar(self) -> None:
        p = self._video_path()
        has_video = bool(getattr(self.session, "has_video", True))
        # Transcript-only sessions (Screen video was off): nothing to watch.
        self.play_btn.setEnabled(p is not None and has_video)
        self.save_video_btn.setEnabled(p is not None and has_video)
        self.folder_btn.setEnabled(p is not None)
        # Subtitles only make sense on a real video.
        self.subs_btn.setVisible(has_video)
        self.subs_btn.setEnabled(p is not None and has_video)
        has_srt = p is not None and p.with_suffix(".srt").is_file()
        self.subs_btn.setText("CC Update subtitles" if has_srt
                              else "CC Make subtitles")
        self.burn_btn.setVisible(has_video)
        if not getattr(self, "_burning", False):
            self.burn_btn.setText("🔥 Burn in subtitles…")
            self.burn_btn.setEnabled(p is not None and has_video)
        if p is not None and not has_video:
            self.video_info.setText("Transcript only — screen video was off "
                                    "for this session")
            self.video_info.setToolTip(str(p))
        elif p is None:
            self.video_info.setText("No recording file for this session")
            self.video_info.setToolTip("")
        else:
            mb = p.stat().st_size / (1024 * 1024)
            size = f"{mb / 1024:.1f} GB" if mb >= 1024 else f"{mb:.0f} MB"
            self.video_info.setText(f"{p.name} · {size}")
            self.video_info.setToolTip(str(p))

    def _play_video(self) -> None:
        p = self._video_path()
        if p and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(p))):
            QMessageBox.warning(self, "Couldn't play recording",
                                f"No app is set up to open MP4 files.\n\n{p}")

    def _show_in_folder(self) -> None:
        p = self._video_path()
        if not p:
            return
        if sys.platform.startswith("win"):
            # Opens Explorer with the video selected.
            subprocess.Popen(f'explorer /select,"{p}"')
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p.parent)))

    def _save_video_as(self) -> None:
        p = self._video_path()
        if not p or not self.session:
            return
        name = re.sub(r'[\\/:*?"<>|]+', "_", self.session.title or "").strip()
        name = (name or p.stem) + p.suffix
        start = Path.home() / "Videos"
        if not start.is_dir():
            start = Path.home()
        dest, _ = QFileDialog.getSaveFileName(
            self, "Save recording as", str(start / name),
            "MP4 video (*.mp4);;All files (*)")
        if not dest:
            return
        if Path(dest).resolve() == p.resolve():
            return
        # Recordings can be several GB: copy off the UI thread.
        self.save_video_btn.setEnabled(False)
        self.video_info.setText("Saving copy…")

        def work() -> None:
            try:
                shutil.copyfile(p, dest)
                for ext in (".srt", ".smi"):  # keep subtitles beside the copy
                    sub = p.with_suffix(ext)
                    if sub.is_file():
                        shutil.copyfile(sub, Path(dest).with_suffix(ext))
                self._copy_done.emit(dest, "")
            except OSError as exc:
                self._copy_done.emit(dest, str(exc))

        threading.Thread(target=work, daemon=True).start()

    def set_burning(self, on: bool, msg: str = "") -> None:
        """While a burn-in runs, its button becomes Cancel."""
        self._burning = on
        if on:
            self.burn_btn.setText("✖ Cancel burn-in")
            self.burn_btn.setEnabled(True)
            self.subs_btn.setEnabled(False)
            self.video_info.setText(msg or "Burning in subtitles…")
        else:
            self._update_video_bar()

    def _on_copy_done(self, dest: str, error: str) -> None:
        self._update_video_bar()
        if error:
            QMessageBox.warning(self, "Couldn't save recording",
                                f"{error}\n\n{dest}")
        else:
            self.video_info.setText(f"Saved to {dest}")
            self.video_info.setToolTip(dest)


_LANG_NAMES = {"ja": "Japanese", "hi": "Hindi", "zh": "Chinese", "ko": "Korean",
               "fr": "French", "de": "German", "es": "Spanish", "bn": "Bengali",
               "ta": "Tamil", "te": "Telugu", "mr": "Marathi", "kn": "Kannada",
               "ml": "Malayalam", "gu": "Gujarati", "ur": "Urdu", "pa": "Punjabi",
               "ar": "Arabic", "ru": "Russian", "pt": "Portuguese", "it": "Italian"}


def _hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"

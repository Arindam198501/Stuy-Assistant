"""Review view — summary, notes and transcript of a finished recording.

Loads a Session and lets the user read the transcript, regenerate or edit the
AI summary, and export to Markdown / PDF. The actual summary generation and
export run via MainWindow (which owns threads); this view just renders and
emits intent signals.
"""
from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QTabWidget, QTextEdit, QVBoxLayout,
    QWidget,
)

from ..core.session import Session


class ReviewView(QWidget):
    regenerate_requested = pyqtSignal()
    export_md_requested = pyqtSignal()
    export_pdf_requested = pyqtSignal()
    save_requested = pyqtSignal()      # save summary + notes edits
    dictate_toggled = pyqtSignal(bool)  # True = start voice note, False = stop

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
        bar.addWidget(self.gen_btn)
        bar.addWidget(self.save_btn)
        bar.addWidget(self.dictate_btn)
        bar.addStretch(1)
        bar.addWidget(self.md_btn)
        bar.addWidget(self.pdf_btn)
        root.addLayout(bar)

    # ---- rendering ---------------------------------------------------
    def load_session(self, session: Session) -> None:
        self.session = session
        self.title_label.setText(session.title)
        self.meta_label.setText(_hms(session.duration))
        self._render_notes()
        self._render_transcript()
        self._render_summary()

    def _render_transcript(self) -> None:
        # Group consecutive segments by speaker and show speaker-attributed
        # paragraphs without per-line timestamps (cleaner, speaker-focused).
        blocks: list[str] = []
        cur_spk, cur_text = None, []
        for seg in self.session.transcript:
            spk = seg.speaker or "Speaker"
            if spk != cur_spk and cur_text:
                blocks.append(f"<p><b>{cur_spk}:</b> {' '.join(cur_text)}</p>")
                cur_text = []
            cur_spk = spk
            cur_text.append(seg.text)
        if cur_text:
            blocks.append(f"<p><b>{cur_spk}:</b> {' '.join(cur_text)}</p>")
        self.transcript_edit.setHtml("".join(blocks) or "<i>No transcript.</i>")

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
            md.append("## Key concepts\n\n" + "\n".join(f"- {c}" for c in s.key_concepts))
        if s.action_items:
            md.append("## Action items\n\n" + "\n".join(f"- {a}" for a in s.action_items))
        if s.follow_up_questions:
            md.append("## Follow-up questions\n\n"
                      + "\n".join(f"- {q}" for q in s.follow_up_questions))
        text = "\n".join(md)
        self.summary_edit.setPlainText(text)
        self.loaded_summary_text = text

    def _on_dictate(self, on: bool) -> None:
        self.dictate_btn.setText("■ Stop & add note" if on else "🎤 Dictate note")
        if on:
            self.tabs.setCurrentWidget(self.notes_edit)  # show where it lands
        self.dictate_toggled.emit(on)

    def append_voice_note(self, text: str) -> None:
        self.notes_edit.append(f"🎤 {text}")

    def set_busy(self, busy: bool, msg: str = "") -> None:
        self.gen_btn.setEnabled(not busy)
        if msg:
            self.meta_label.setText(msg)


def _hms(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"

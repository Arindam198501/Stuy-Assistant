"""AI Prompt panel — the right column: ask questions, see Q&A history.

Works in two contexts, both owned by MainWindow: during a live recording the
question is answered against the live transcript captured so far; with a past
recording open it is answered against that session's full transcript. General
questions are answered from model knowledge.

History policy: Q&A pairs are persisted to ai_chat.json (next to config.yaml)
and shown for 24 HOURS — older entries are pruned on load, on save, and every
10 minutes while the app runs. The Clear button wipes the history immediately.
"""
from __future__ import annotations

import json
import time
from typing import Optional

from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QVBoxLayout, QWidget,
)


def _at_bottom(list_widget: QListWidget) -> bool:
    sb = list_widget.verticalScrollBar()
    return sb.value() >= sb.maximum() - 8

from ..config import ROOT

_STORE = ROOT / "ai_chat.json"
_TTL_SECONDS = 24 * 3600
_PRUNE_EVERY_MS = 10 * 60 * 1000


class AIPanel(QWidget):
    ask_requested = pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        # (epoch_seconds, role 'q'|'a', text) — the persisted chat history.
        self._entries: list[tuple[float, str, str]] = []
        self._pending = False  # a question is awaiting its answer
        self._answer_item: Optional[QListWidgetItem] = None
        self._build()
        self._load()
        self._render()
        timer = QTimer(self)
        timer.timeout.connect(self._prune_and_render)
        timer.start(_PRUNE_EVERY_MS)

    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 20, 16, 20)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("AI Prompt")
        title.setObjectName("H1")
        header.addWidget(title)
        header.addStretch(1)
        clear_btn = QPushButton("🗑 Clear")
        clear_btn.setToolTip("Delete all previous questions and answers")
        clear_btn.clicked.connect(self.clear_chat)
        header.addWidget(clear_btn)
        root.addLayout(header)

        self.hint = QLabel("Ask anything. Questions about the live session or "
                           "an opened recording use its transcript. History "
                           "is kept for 24 hours.")
        self.hint.setObjectName("Muted")
        self.hint.setWordWrap(True)
        root.addWidget(self.hint)

        self.qa = QListWidget()
        self.qa.setWordWrap(True)
        # Smooth wheel scrolling instead of jumping a whole answer per notch.
        self.qa.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)
        root.addWidget(self.qa, 1)

        ask_row = QHBoxLayout()
        self.ask_input = QLineEdit()
        self.ask_input.setPlaceholderText("Ask a question…  (Enter to send)")
        self.ask_input.returnPressed.connect(self._on_ask)
        self.ask_btn = QPushButton("Ask")
        self.ask_btn.setObjectName("Primary")
        self.ask_btn.clicked.connect(self._on_ask)
        ask_row.addWidget(self.ask_input, 1)
        ask_row.addWidget(self.ask_btn)
        root.addLayout(ask_row)

    # ---- persistence (24h TTL) -----------------------------------------
    def _load(self) -> None:
        try:
            raw = json.loads(_STORE.read_text(encoding="utf-8"))
            self._entries = [(float(e["ts"]), str(e["role"]), str(e["text"]))
                             for e in raw]
        except (OSError, ValueError, KeyError, TypeError):
            self._entries = []
        self._prune()

    def _save(self) -> None:
        self._prune()
        try:
            _STORE.write_text(json.dumps(
                [{"ts": ts, "role": role, "text": text}
                 for ts, role, text in self._entries]), encoding="utf-8")
        except OSError:
            pass  # history is a convenience; never break the app over it

    def _prune(self) -> None:
        cutoff = time.time() - _TTL_SECONDS
        self._entries = [e for e in self._entries if e[0] >= cutoff]

    def _prune_and_render(self) -> None:
        before = len(self._entries)
        self._prune()
        if len(self._entries) != before:
            self._save()
            self._render(follow=False)  # background tick: don't move the view

    # ---- rendering ------------------------------------------------------
    def _render(self, *, follow: bool = True) -> None:
        was_at_bottom = _at_bottom(self.qa)
        pos = self.qa.verticalScrollBar().value()
        self.qa.clear()
        self._answer_item = None
        for _ts, role, text in self._entries:
            icon = "❓" if role == "q" else "🤖"
            QListWidgetItem(f"{icon}  {text}", self.qa)
        if self._pending:
            self._answer_item = QListWidgetItem("🤖  Thinking…", self.qa)
        if follow or was_at_bottom:
            self.qa.scrollToBottom()
        else:  # background refresh (prune timer): keep the reading position
            self.qa.verticalScrollBar().setValue(pos)

    # ---- interactions ---------------------------------------------------
    def _on_ask(self) -> None:
        q = self.ask_input.text().strip()
        if not q or self._pending:
            return  # empty, or an answer is already pending
        self.ask_input.clear()
        self.ask_btn.setEnabled(False)
        self._entries.append((time.time(), "q", q))
        self._pending = True
        self._save()
        self._render()
        self.ask_requested.emit(q)

    def stream_answer(self, partial: str) -> None:
        """Live-update the pending answer item while the model generates."""
        if self._pending and self._answer_item is not None:
            follow = _at_bottom(self.qa)
            self._answer_item.setText(f"🤖  {partial}")
            if follow:  # keep streaming in view, but don't fight the user
                self.qa.scrollToBottom()

    def show_answer(self, text: str) -> None:
        """Resolve the pending 'Thinking…' item with the LLM's answer."""
        self._entries.append((time.time(), "a", text))
        self._pending = False
        self._save()
        self._render()
        self.ask_btn.setEnabled(True)

    def clear_chat(self) -> None:
        self._entries = []
        self._save()
        self._render()

    def set_context_hint(self, text: str) -> None:
        self.hint.setText(text)

"""🤖 Set up local AI — asks permission, then installs Ollama + the model.

Shown on first launch when the AI isn't available (unless the user ticked
"Don't ask again"), and any time from Settings. Nothing is downloaded until
the user clicks the install button.
"""
from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path

from PyQt6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton,
    QVBoxLayout,
)

from ..core import ai_setup
from .workers import FuncWorker


def _free_gb() -> float:
    try:
        return shutil.disk_usage(os.environ.get("LOCALAPPDATA") or Path.home()).free / 2**30
    except OSError:
        return 999.0


class AISetupDialog(QDialog):
    def __init__(self, parent, config, status: str, from_startup: bool = False) -> None:
        super().__init__(parent)
        self.config = config
        self.status = status
        self._worker: FuncWorker | None = None
        self._cancel: threading.Event | None = None
        self.setWindowTitle("Set up the local AI")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)

        model = ai_setup.model_name(config)
        if status == "not_installed":
            size = "about 4 GB in total: Ollama ≈ 2 GB + the AI model ≈ 2 GB"
            body = (
                "<b>AI summaries, the AI Prompt and study guides need Ollama</b> — "
                "a free program that runs the AI on this computer, so nothing you "
                "record is sent to the internet.<br><br>"
                "Study Assistant can download and install it for you:<br>"
                "&nbsp;• <b>Ollama</b> from ollama.com (its official installer; the "
                "app checks it is digitally signed by Ollama Inc. before running it)<br>"
                f"&nbsp;• the AI model <b>{model}</b><br><br>"
                f"Download size: <b>{size}</b>. Installs for your Windows user only "
                "(no admin prompt). Takes roughly 10–30 minutes depending on your "
                "internet; you can keep using the app meanwhile.")
            self.go_text = "⬇ Download and install"
        elif status == "no_model":
            size = "about 2 GB"
            body = (f"Ollama is installed, but the AI model <b>{model}</b> isn't "
                    f"downloaded yet (<b>{size}</b>). Download it now?")
            self.go_text = "⬇ Download the AI model"
        elif status == "not_running":
            size = ""
            body = ("Ollama is installed but not running. Start it now (and "
                    "download the AI model if it's missing)?")
            self.go_text = "▶ Start the local AI"
        else:  # ready
            size = ""
            body = "✅ The local AI is installed and ready."
            self.go_text = ""
        self.info = QLabel(body)
        self.info.setWordWrap(True)
        lay.addWidget(self.info)

        if size and _free_gb() < 6:
            warn = QLabel(f"⚠ Only {_free_gb():.1f} GB free on this drive — "
                          "about 5 GB is needed.")
            warn.setStyleSheet("color: #e0a030;")
            lay.addWidget(warn)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setVisible(False)
        lay.addWidget(self.bar)
        self.state = QLabel("")
        self.state.setWordWrap(True)
        lay.addWidget(self.state)

        self.dont_ask = QCheckBox("Don't ask again when the app starts "
                                  "(you can do it later from ⚙ Settings)")
        self.dont_ask.setVisible(from_startup and status != "ready")
        lay.addWidget(self.dont_ask)

        row = QHBoxLayout()
        row.addStretch(1)
        self.go_btn = QPushButton(self.go_text or "OK")
        self.go_btn.setObjectName("Primary")
        self.go_btn.clicked.connect(self._go_or_cancel)
        self.go_btn.setVisible(bool(self.go_text))
        row.addWidget(self.go_btn)
        self.close_btn = QPushButton("Not now" if self.go_text else "Close")
        self.close_btn.clicked.connect(self.close)
        row.addWidget(self.close_btn)
        lay.addLayout(row)

    # ---- actions -------------------------------------------------------
    def _go_or_cancel(self) -> None:
        if self._worker is not None:
            if self._cancel is not None:
                self._cancel.set()
                self.state.setText("Cancelling…")
            return
        self._cancel = threading.Event()
        cancel, cfg = self._cancel, self.config

        def work(prog):
            return ai_setup.setup_local_ai(
                cfg, progress=lambda p, m: prog(f"{p}|{m}"), cancel=cancel)

        self._worker = FuncWorker(work)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished_ok.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self.bar.setVisible(True)
        self.bar.setValue(0)
        self.dont_ask.setVisible(False)
        self.go_btn.setText("✖ Cancel")
        self.close_btn.setEnabled(False)
        self.state.setText("Starting…")
        self._worker.start()

    def _on_progress(self, msg: str) -> None:
        if self._cancel is not None and self._cancel.is_set():
            return
        pct, _, text = msg.partition("|")
        if pct.isdigit():
            self.bar.setValue(int(pct))
        self.state.setText(text or msg)

    def _finish(self) -> None:
        self._worker = None
        self._cancel = None
        self.close_btn.setEnabled(True)
        self.close_btn.setText("Close")

    def _on_done(self, _result) -> None:
        self._finish()
        self.bar.setValue(100)
        self.go_btn.setVisible(False)
        self.state.setText("✅ The local AI is ready — AI summaries, the AI Prompt "
                           "and study guides now work. Ollama also starts "
                           "automatically with Windows.")

    def _on_failed(self, err: str) -> None:
        cancelled = self._cancel is not None and self._cancel.is_set()
        self._finish()
        self.go_btn.setText(self.go_text)
        if cancelled or not err:
            self.state.setText("Cancelled — nothing more was downloaded. You can "
                               "finish this later from ⚙ Settings.")
        else:
            self.state.setText(f"❌ {err}")

    def busy(self) -> bool:
        return self._worker is not None

    def closeEvent(self, event) -> None:
        if self.busy():
            event.ignore()  # use Cancel first (keeps the download/install sane)
            return
        if self.dont_ask.isVisible() and self.dont_ask.isChecked():
            self.config.raw.setdefault("app", {})["ai_setup_dismissed"] = True
            self.config.save()
        super().closeEvent(event)

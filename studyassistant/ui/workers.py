"""Background QThread workers.

Transcription and LLM calls are slow/blocking; running them on the GUI thread
would freeze the UI. These thin wrappers run a callable on a worker thread and
report progress/result back via Qt signals (which are delivered on the GUI
thread, making them safe to touch widgets from).
"""
from __future__ import annotations

from typing import Callable

from PyQt6.QtCore import QThread, pyqtSignal


class FuncWorker(QThread):
    """Runs ``fn(progress_cb)`` off-thread. ``progress_cb(str)`` is thread-safe."""
    progress = pyqtSignal(str)
    finished_ok = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn: Callable) -> None:
        super().__init__()
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn(self.progress.emit)
            self.finished_ok.emit(result)
        except Exception as exc:  # surface errors to the UI rather than crashing
            import traceback
            traceback.print_exc()
            self.failed.emit(str(exc))

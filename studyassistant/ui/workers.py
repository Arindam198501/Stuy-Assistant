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

    # Every started worker stays referenced here until its thread has REALLY
    # ended (QThread.finished). finished_ok/failed are delivered while run()
    # is still returning, so a caller that drops its reference in those slots
    # (or starts another job in the same slot) would otherwise get the
    # QThread garbage-collected mid-run — Qt then aborts the whole app with
    # "QThread: Destroyed while thread is still running".
    _alive: set = set()

    def __init__(self, fn: Callable) -> None:
        super().__init__()
        self._fn = fn
        self.finished.connect(self._release)

    def start(self, *args) -> None:
        FuncWorker._alive.add(self)
        super().start(*args)

    def _release(self) -> None:
        FuncWorker._alive.discard(self)

    def run(self) -> None:
        try:
            result = self._fn(self.progress.emit)
            self.finished_ok.emit(result)
        except Exception as exc:  # surface errors to the UI rather than crashing
            import traceback
            traceback.print_exc()
            self.failed.emit(str(exc))

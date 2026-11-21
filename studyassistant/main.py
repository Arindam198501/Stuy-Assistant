"""Application bootstrap: build the QApplication, apply theme, show the window."""
from __future__ import annotations

import sys

from PyQt6.QtWidgets import QApplication

from .config import load_config
from .ui.main_window import MainWindow
from .ui.theme import stylesheet


def _install_crash_logging() -> None:
    """Never vanish silently: log every error to logs/app.log, keep running
    after errors in button handlers, and dump all thread stacks on a hard
    crash (logs/crash.log) so the cause can be found afterwards."""
    import faulthandler
    import logging
    import threading
    import traceback
    from pathlib import Path

    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler

    base = (Path(sys.executable).parent if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent.parent)
    logs = base / "logs"
    logs.mkdir(exist_ok=True)
    logging.basicConfig(
        filename=logs / "app.log", level=logging.INFO, encoding="utf-8",
        format="%(asctime)s %(levelname)s %(threadName)s: %(message)s")
    log = logging.getLogger("studyassistant")
    log.info("---- app start ----")

    # Native crashes (segfault/abort, e.g. inside ffmpeg/Whisper libraries).
    crash_file = open(logs / "crash.log", "a", encoding="utf-8")
    faulthandler.enable(crash_file, all_threads=True)
    main._crash_file = crash_file  # keep the handle open for the app's life

    def excepthook(etype, value, tb):
        # PyQt6 ABORTS the app on an unhandled exception in a slot unless a
        # custom excepthook is installed — log it and keep running instead.
        text = "".join(traceback.format_exception(etype, value, tb))
        log.error("Unhandled error:\n%s", text)
        try:
            from PyQt6.QtWidgets import QApplication, QMessageBox
            if QApplication.instance() and threading.current_thread() is threading.main_thread():
                QMessageBox.warning(
                    None, "Something went wrong",
                    f"{etype.__name__}: {value}\n\nThe app kept running. "
                    f"Details were saved to:\n{logs / 'app.log'}")
        except Exception:
            pass
    sys.excepthook = excepthook
    threading.excepthook = lambda a: log.error(
        "Error in thread %s:\n%s", a.thread.name if a.thread else "?",
        "".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))

    def qt_messages(mode, _ctx, message):
        if mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg,
                    QtMsgType.QtFatalMsg):
            log.warning("Qt: %s", message)
    qInstallMessageHandler(qt_messages)


def main() -> int:
    _install_crash_logging()
    config = load_config()
    app = QApplication(sys.argv)
    app.setApplicationName("Study Assistant")
    app.setStyleSheet(stylesheet(config.theme))
    # Gentler mouse-wheel: 2 lines per notch instead of Qt's 3 — long
    # transcripts/summaries feel like scrolling, not jumping.
    app.setWheelScrollLines(2)

    window = MainWindow(config)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

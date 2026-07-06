"""Application bootstrap: build the QApplication, apply theme, show the window."""
from __future__ import annotations

import sys

from PyQt6.QtWidgets import QApplication

from .config import load_config
from .ui.main_window import MainWindow
from .ui.theme import stylesheet


def main() -> int:
    config = load_config()
    app = QApplication(sys.argv)
    app.setApplicationName("Study Assistant")
    app.setStyleSheet(stylesheet(config.theme))

    window = MainWindow(config)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

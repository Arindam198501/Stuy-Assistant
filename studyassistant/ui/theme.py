"""Qt stylesheet (QSS) for dark and light themes.

One stylesheet string per theme, applied globally on the QApplication. Colours
are intentionally muted with a single accent so the recording UI stays calm.
"""
from __future__ import annotations

DARK = """
* { font-family: 'Segoe UI', 'Helvetica Neue', Arial, sans-serif; font-size: 13px; }
QWidget { background: #1e1f26; color: #e6e6e6; }
QMainWindow, QDialog { background: #16171d; }
QLabel#H1 { font-size: 20px; font-weight: 600; color: #ffffff; }
QLabel#Muted { color: #9aa0aa; }
QPushButton {
    background: #2a2c36; border: 1px solid #3a3d4a; border-radius: 8px;
    padding: 8px 14px; color: #e6e6e6;
}
QPushButton:hover { background: #343745; }
QPushButton:disabled { color: #6b6f7a; border-color: #2a2c36; }
QPushButton#Primary { background: #4c6ef5; border: none; color: white; font-weight: 600; }
QPushButton#Primary:hover { background: #5c7cfa; }
QPushButton#Danger { background: #e03131; border: none; color: white; font-weight: 600; }
QPushButton#Danger:hover { background: #f03e3e; }
/* Greyed-out look when disabled, so colored buttons don't appear clickable
   (e.g. Stop while idle, Start while recording). */
QPushButton#Primary:disabled, QPushButton#Danger:disabled {
    background: #262833; color: #5b5f6a;
}
QTextEdit, QPlainTextEdit, QLineEdit, QListWidget, QComboBox, QSpinBox {
    background: #14151a; border: 1px solid #2f323d; border-radius: 8px; padding: 6px;
    selection-background-color: #4c6ef5;
}
QListWidget::item:selected { background: #2a2c36; }
QTabWidget::pane { border: 1px solid #2f323d; border-radius: 8px; }
QTabBar::tab {
    background: #1e1f26; padding: 8px 16px; border: 1px solid #2f323d;
    border-bottom: none; border-top-left-radius: 8px; border-top-right-radius: 8px;
}
QTabBar::tab:selected { background: #2a2c36; color: #ffffff; }
QScrollBar:vertical { background: #16171d; width: 10px; }
QScrollBar::handle:vertical { background: #3a3d4a; border-radius: 5px; }
"""

LIGHT = """
* { font-family: 'Segoe UI', 'Helvetica Neue', Arial, sans-serif; font-size: 13px; }
QWidget { background: #f5f6f8; color: #1d1f25; }
QMainWindow, QDialog { background: #ffffff; }
QLabel#H1 { font-size: 20px; font-weight: 600; color: #111; }
QLabel#Muted { color: #6b6f7a; }
QPushButton {
    background: #ffffff; border: 1px solid #d4d7de; border-radius: 8px;
    padding: 8px 14px; color: #1d1f25;
}
QPushButton:hover { background: #eef0f4; }
QPushButton#Primary { background: #4c6ef5; border: none; color: white; font-weight: 600; }
QPushButton#Danger { background: #e03131; border: none; color: white; font-weight: 600; }
QPushButton#Primary:disabled, QPushButton#Danger:disabled {
    background: #dfe1e6; color: #a0a4ad;
}
QTextEdit, QPlainTextEdit, QLineEdit, QListWidget, QComboBox, QSpinBox {
    background: #ffffff; border: 1px solid #d4d7de; border-radius: 8px; padding: 6px;
}
QTabBar::tab { background: #eef0f4; padding: 8px 16px; }
QTabBar::tab:selected { background: #ffffff; }
"""


def stylesheet(theme: str) -> str:
    return LIGHT if theme == "light" else DARK

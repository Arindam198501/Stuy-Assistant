"""Global hotkey listener built on pynput.

Hotkeys fire even when the call window (not our app) has focus, which is the
whole point — the user drops markers without leaving Zoom/Meet/Teams.
Callbacks are invoked on pynput's listener thread, so the UI layer must
marshal them onto the Qt thread (we use Qt signals for that).
"""
from __future__ import annotations

from typing import Callable

try:
    from pynput import keyboard
except Exception:  # pragma: no cover - pynput may be missing on headless CI
    keyboard = None


def _to_pynput(combo: str) -> str:
    """Convert "ctrl+m" -> pynput's "<ctrl>+m" GlobalHotKeys syntax."""
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    mods = {"ctrl", "alt", "shift", "cmd", "super"}
    out = []
    for p in parts:
        out.append(f"<{p}>" if p in mods else p)
    return "+".join(out)


class HotkeyManager:
    """Registers a small set of global hotkeys and dispatches to callbacks."""

    def __init__(self) -> None:
        self._bindings: dict[str, Callable[[], None]] = {}
        self._listener = None

    def register(self, combo: str, callback: Callable[[], None]) -> None:
        if combo:
            self._bindings[_to_pynput(combo)] = callback

    def start(self) -> None:
        if keyboard is None or not self._bindings:
            return
        # GlobalHotKeys runs its own background thread.
        self._listener = keyboard.GlobalHotKeys(self._bindings)
        self._listener.start()

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.stop()
            self._listener = None

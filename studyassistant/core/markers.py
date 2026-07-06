"""Timestamp markers — both user-driven (hotkey) and auto-detected.

A marker is just a labelled time offset from the recording start. The manager
keeps them sorted and de-duplicates near-identical auto markers so the timeline
panel doesn't get spammed (e.g. several slide-change hits in one transition).
"""
from __future__ import annotations

from typing import Callable, Optional

from .session import Marker


class MarkerManager:
    """Collects markers during a recording, keyed off a clock callable."""

    def __init__(self, clock: Callable[[], float]) -> None:
        # ``clock`` returns elapsed seconds since recording start.
        self._clock = clock
        self.markers: list[Marker] = []
        self._on_add: Optional[Callable[[Marker], None]] = None

    def set_listener(self, cb: Callable[[Marker], None]) -> None:
        """Register a UI callback fired whenever a marker is added."""
        self._on_add = cb

    def add(self, label: str = "Marker", kind: str = "manual", note: str = "") -> Marker:
        m = Marker(timestamp=round(self._clock(), 2), label=label, kind=kind, note=note)
        # Suppress duplicate auto markers within 2s of an existing same-kind one.
        if kind != "manual":
            for existing in self.markers:
                if existing.kind == kind and abs(existing.timestamp - m.timestamp) < 2.0:
                    return existing
        self.markers.append(m)
        self.markers.sort(key=lambda x: x.timestamp)
        if self._on_add:
            self._on_add(m)
        return m

    def clear(self) -> None:
        self.markers.clear()

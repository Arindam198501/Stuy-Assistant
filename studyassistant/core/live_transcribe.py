"""Live (streaming) transcription during recording.

ffmpeg writes the call audio into sequential WAV segments (live_00000.wav,
live_00001.wav, …). A segment is *complete* once the next one appears, so this
worker transcribes each finished segment as soon as its successor shows up and
streams the text to the UI. On stop, ffmpeg has exited and the final segment is
also complete, so any remaining segments are flushed.

It reuses the app's configured Transcriber, so live transcription works with
Whisper (CPU) or an API engine — though API engines mean one call per segment.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Optional

from .recorder import LIVE_PART_STRIDE
from .transcriber import Transcriber


def strip_echo(text: str, reference: str, threshold: float = 0.6) -> str:
    """Remove sentences of ``text`` that look like echoes of ``reference``.

    Used for voice notes taken while the speakers are playing: the mic picks
    up the playback, so anything too similar to what the system was playing
    (per the loopback transcript) is dropped, keeping only the user's speech.
    """
    import difflib
    import re

    ref_sents = [s.strip().lower()
                 for s in re.split(r"(?<=[.!?])\s+", reference) if s.strip()]
    if not ref_sents:
        return text
    kept: list[str] = []
    for sent in re.split(r"(?<=[.!?])\s+", text):
        s = sent.strip()
        if not s:
            continue
        low = s.lower()
        best = max((difflib.SequenceMatcher(None, low, r).ratio()
                    for r in ref_sents), default=0.0)
        if best < threshold:
            kept.append(s)
    return " ".join(kept)


class LiveTranscriber:
    def __init__(self, segment_dir: Path, transcriber: Transcriber, *,
                 segment_seconds: int = 10, language: str = "en",
                 on_text: Optional[Callable[[float, str], None]] = None,
                 on_note: Optional[Callable[[str], None]] = None) -> None:
        self.segment_dir = Path(segment_dir)
        self.segment_dir.mkdir(parents=True, exist_ok=True)
        self.transcriber = transcriber
        self.segment_seconds = segment_seconds
        self.language = language
        self.on_text = on_text
        # While PAUSED, mic speech becomes a voice note (on_note) instead of a
        # transcript line, and system-audio chunks are dropped entirely.
        self.on_note = on_note
        self._paused = False
        # [start, end|None] recording-elapsed intervals of pauses. Chunks are
        # routed by the time their AUDIO was captured, not by the flag at
        # processing time — otherwise pre-pause chunks still in the queue
        # (containing meeting playback) would wrongly become "notes".
        self._pause_intervals: list[list[Optional[float]]] = []
        # System-audio text captured DURING pauses, keyed by chunk index —
        # the echo-filter reference for voice notes (speaker bleed removal).
        self._sys_ref: dict[int, str] = {}
        # Recording part -> where that part starts on the recorded timeline
        # (recording pause/resume splits ffmpeg's output into parts whose
        # chunk numbers restart at part * LIVE_PART_STRIDE).
        self._part_offsets: dict[int, float] = {0: 0.0}
        self._processed: set[str] = set()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def set_paused(self, paused: bool, at_time: Optional[float] = None) -> None:
        self._paused = paused
        if at_time is None:
            return  # no timeline info — flag-only behaviour
        if paused:
            self._pause_intervals.append([at_time, None])
        elif self._pause_intervals and self._pause_intervals[-1][1] is None:
            self._pause_intervals[-1][1] = at_time

    def set_part_offset(self, part: int, offset: float) -> None:
        """Call before recording part ``part`` starts (on resume)."""
        self._part_offsets[part] = offset

    def _in_pause(self, t: float) -> bool:
        for a, b in self._pause_intervals:
            if t >= a and (b is None or t <= b):
                return True
        return False

    def reference_text(self, t0: float, t1: float) -> str:
        """System-audio text overlapping [t0, t1] (recording-elapsed secs)."""
        i0 = int(t0 // self.segment_seconds) - 1
        i1 = int(t1 // self.segment_seconds) + 1
        return " ".join(self._sys_ref.get(i, "") for i in range(i0, i1 + 1))

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        # Stop quickly. The live feed is only a during-recording convenience; the
        # authoritative transcript comes from post-processing the full recording,
        # so we do NOT block Stop transcribing the final partial segment.
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    # ---- internals ---------------------------------------------------
    @staticmethod
    def _chunk_no(p: Path) -> int:
        return int(p.stem.split("_")[-1])

    def _segments(self) -> list[Path]:
        # Numeric order: as text, part 10's chunks would sort before part 2's.
        return sorted(self.segment_dir.glob("live_*.wav"), key=self._chunk_no)

    def _sys_segments(self) -> list[Path]:
        # Written by LoopbackRecorder with an atomic rename, so every file
        # that exists is complete — no need to skip the newest one.
        return sorted(self.segment_dir.glob("sys_*.wav"), key=self._chunk_no)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._drain(final=False)
            self._stop.wait(2)
        # On stop we deliberately do NOT transcribe the final partial segment —
        # that could take many seconds and delay Stop. The full transcript is
        # produced by post-processing the whole recording afterwards.

    def _drain(self, *, final: bool) -> None:
        segs = self._segments()
        # System chunks FIRST: during a pause they build the echo-filter
        # reference that mic notes of the same moment are checked against.
        # While recording, the newest ffmpeg segment may still be growing ->
        # skip it. Loopback (sys_) segments are always complete.
        ready = self._sys_segments() + (segs if final else segs[:-1])
        for seg in ready:
            # Stop means stop: a backlog of thousands of chunks must not keep
            # the CPU busy (it starved the final transcription of a long class).
            if self._stop.is_set():
                return
            if seg.name in self._processed:
                continue
            self._processed.add(seg.name)
            self._transcribe_one(seg)

    def _transcribe_one(self, seg: Path) -> None:
        # Route by when this chunk's AUDIO was captured (its midpoint on the
        # recording timeline); fall back to the current flag if no timeline
        # info was provided.
        index = self._chunk_no(seg)
        part, n = divmod(index, LIVE_PART_STRIDE)
        base = self._part_offsets.get(part, 0.0) + n * self.segment_seconds
        if self._pause_intervals:
            paused = self._in_pause(base + self.segment_seconds / 2)
        else:
            paused = self._paused
        try:
            parts = self.transcriber.transcribe(str(seg), language=self.language)
        except Exception:
            return  # never let a bad chunk kill the live feed
        if not parts:
            return
        text = " ".join(p.text for p in parts).strip()
        if not text:
            return
        if paused and seg.name.startswith("sys_"):
            # Not shown anywhere — kept as the echo-filter reference so mic
            # notes can drop sentences that are really speaker bleed.
            self._sys_ref[index] = text
            return
        if paused:
            # Mic note: strip anything that matches what the speakers were
            # playing at the same moment (picked up as bleed).
            text = strip_echo(
                text, self.reference_text(base, base + self.segment_seconds))
            if text and self.on_note:
                self.on_note(text)
        elif self.on_text:
            self.on_text(base + parts[0].start, text)

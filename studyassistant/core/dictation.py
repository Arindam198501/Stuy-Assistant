"""Voice notes from the microphone, outside the main recording stream.

Two flavours:

* MicDictation      — one-shot: record until stopped, then transcribe. Used by
                      the review screen's "Dictate note" button.
* PauseNoteTaker    — chunked: transcribes 5-second chunks WHILE you speak, so
                      notes appear within seconds. Used during a transcription
                      pause when the recording itself doesn't include the mic.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional

from ..utils.platform_ffmpeg import NO_WINDOW, ffmpeg_path
from .transcriber import Transcriber


def _mic_input_args(mic_device: str) -> list[str]:
    if sys.platform.startswith("win"):
        return ["-f", "dshow", "-i", f"audio={mic_device}"]
    if sys.platform == "darwin":
        return ["-f", "avfoundation", "-i", f":{mic_device}"]
    return ["-f", "pulse", "-i", mic_device]


class MicDictation:
    def __init__(self, mic_device: str, transcriber: Transcriber,
                 language: str = "en") -> None:
        if not mic_device.strip():
            raise RuntimeError("No microphone configured — pick one in Settings.")
        self.mic_device = mic_device
        self.transcriber = transcriber
        self.language = language
        self.wav = Path(tempfile.gettempdir()) / "studyassistant_dictation.wav"
        self._proc: Optional[subprocess.Popen] = None

    def start(self) -> None:
        self._proc = subprocess.Popen(
            [ffmpeg_path(), "-y", *_mic_input_args(self.mic_device),
             "-ar", "16000", "-ac", "1", str(self.wav)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)

    def stop_and_transcribe(self) -> str:
        """Stop capture and return the recognised text ('' if nothing heard)."""
        if self._proc is None:
            return ""
        try:
            if self._proc.stdin:
                self._proc.stdin.write(b"q")
                self._proc.stdin.flush()
            self._proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            self._proc.terminate()
        self._proc = None
        if not self.wav.exists() or self.wav.stat().st_size < 1024:
            return ""
        parts = self.transcriber.transcribe(str(self.wav),
                                            language=self.language)
        return " ".join(p.text for p in parts).strip()


class PauseNoteTaker:
    """Chunked mic capture: notes appear WHILE the user is speaking.

    ffmpeg writes 5-second WAV chunks; a watcher thread transcribes each
    finished chunk and delivers it via ``on_note`` immediately. ``stop()``
    transcribes whatever remains (including the final partial chunk) and
    returns it synchronously.
    """

    def __init__(self, mic_device: str, transcriber: Transcriber,
                 language: str = "en",
                 on_note: Optional[Callable[[str], None]] = None,
                 segment_seconds: int = 3,
                 start_elapsed: float = 0.0,
                 get_reference: Optional[Callable[[float, float], str]] = None
                 ) -> None:
        if not mic_device.strip():
            raise RuntimeError("No microphone configured — pick one in Settings.")
        self.mic_device = mic_device
        self.transcriber = transcriber
        self.language = language
        self.on_note = on_note
        self.segment_seconds = segment_seconds
        # For the echo filter: where this capture sits on the recording
        # timeline, and a provider of the system-audio text for a window.
        self.start_elapsed = start_elapsed
        self.get_reference = get_reference
        self.dir = Path(tempfile.mkdtemp(prefix="sa_pausenotes_"))
        self._proc: Optional[subprocess.Popen] = None
        self._done: set[str] = set()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._proc = subprocess.Popen(
            [ffmpeg_path(), "-y", *_mic_input_args(self.mic_device),
             "-ar", "16000", "-ac", "1",
             "-f", "segment", "-segment_time", str(self.segment_seconds),
             "-reset_timestamps", "1", str(self.dir / "note_%05d.wav")],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        while not self._stop_evt.is_set():
            for text in self._drain(final=False):
                if self.on_note:
                    self.on_note(text)
            self._stop_evt.wait(1)  # tight poll: notes should feel live

    def _drain(self, *, final: bool) -> list[str]:
        segs = sorted(self.dir.glob("note_*.wav"))
        ready = segs if final else segs[:-1]  # newest may still be growing
        texts: list[str] = []
        for seg in ready:
            if seg.name in self._done:
                continue
            self._done.add(seg.name)
            try:
                parts = self.transcriber.transcribe(str(seg),
                                                    language=self.language)
            except Exception:
                continue
            text = " ".join(p.text for p in parts).strip()
            if text and self.get_reference is not None:
                # Drop sentences that match what the speakers were playing
                # (mic bleed), keeping only the user's own speech.
                from .live_transcribe import strip_echo
                k = int(seg.stem.split("_")[-1])
                t0 = self.start_elapsed + k * self.segment_seconds
                ref = self.get_reference(t0 - 3, t0 + self.segment_seconds + 3)
                text = strip_echo(text, ref)
            if text:
                texts.append(text)
        return texts

    def stop(self) -> str:
        """Stop capture; return any not-yet-delivered text (final chunks)."""
        self._stop_evt.set()
        if self._thread:
            self._thread.join(timeout=10)
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.write(b"q")
                    self._proc.stdin.flush()
                self._proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                self._proc.terminate()
            self._proc = None
        remaining = " ".join(self._drain(final=True))
        shutil.rmtree(self.dir, ignore_errors=True)
        return remaining
